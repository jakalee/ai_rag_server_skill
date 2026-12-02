"""Regression coverage for the administrator, queue and Windows operations review."""
import datetime as dt
import importlib.util
import secrets
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

from local_rag_hub.admin import ABSOLUTE, IDLE, OTP_TTL
from local_rag_hub.app import create_app
from local_rag_hub.config import Settings
from local_rag_hub.credentials import InMemoryBackend
from local_rag_hub.pipeline import NullHooks
from local_rag_hub.scheduler import in_window
from local_rag_hub.services import build_hub
from local_rag_hub.watchdog import COOLDOWN, tick


def auth_backend():
    return "argon2-cffi" if importlib.util.find_spec("argon2") else "cryptography-argon2id"


def fixture_settings(tmp_path):
    return Settings(data_dir=tmp_path / "index", allowed_roots=[tmp_path], scheduler_enabled=False,
                    password_backend=auth_backend())


@pytest.fixture
def hub(tmp_path):
    instance = build_hub(fixture_settings(tmp_path), credential_backend=InMemoryBackend(), executor=None)
    yield instance
    instance.close()


def login(client, name, pw):
    csrf = client.get("/auth/form").json()["csrf"]
    return client.post("/auth/login", headers={"Origin": str(client.base_url).rstrip("/"), "X-CSRF-Token": csrf},
                       json={"username": name, "password": pw})


def session_headers(client):
    return {"Origin": str(client.base_url).rstrip("/"), "X-CSRF-Token": client.get("/auth/session").json()["csrf"]}


def test_browser_session_csrf_and_key_separation(hub):
    pw = secrets.token_urlsafe(24)
    hub.admin.create("Example.Admin", pw)
    assert hub.db.query_one("SELECT phc FROM admins")["phc"].startswith("$argon2id$")
    assert pw.encode() not in b"".join(p.read_bytes() for p in hub.settings.data_dir.glob("hub.sqlite3*"))
    _, key = hub.keys.create("integration", "admin")
    with TestClient(create_app(hub), base_url="https://localhost", client=("127.0.0.1", 10101)) as client:
        assert client.get("/admin", follow_redirects=False).headers["location"] == "/login"
        assert client.get("/admin", headers={"Authorization": "Bearer " + key}, follow_redirects=False).status_code == 303
        assert client.post("/api/v1/collections", json={"name": "protected"}).status_code == 401
        assert login(client, "unknown", "invalid").json() == login(client, "example.admin", "invalid").json()
        response = login(client, "Ｅxample.Admin", pw)
        assert response.status_code == 200
        cookie = next(value for value in response.headers.get_list("set-cookie") if value.startswith("lrh_session="))
        assert all(attr in cookie for attr in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"))
        token = client.cookies["lrh_session"]
        assert token not in str([dict(r) for r in hub.db.query("SELECT * FROM admin_sessions")])
        assert client.get("/admin").status_code == 200
        assert client.post("/api/v1/collections", json={"name": "protected"}).status_code == 403
        headers = session_headers(client)
        assert client.post("/api/v1/collections", headers={**headers, "Origin": "https://other.example"},
                           json={"name": "protected"}).status_code == 403
        assert client.post("/api/v1/collections", headers=headers, json={"name": "protected"}).status_code == 201
        assert client.post("/mcp", headers=headers, json={}).status_code == 401
        other = hub.admin.login("example.admin", pw, "127.0.0.1")[0]
        assert client.post("/auth/password", headers=headers,
                           json={"current": pw, "new_password": secrets.token_urlsafe(24)}).status_code == 204
        assert hub.admin.session(token) is None and hub.admin.session(other) is None


def test_local_bootstrap_admin_admin_forces_password_change_without_storing_default(hub):
    origin = "http://127.0.0.1"
    with TestClient(create_app(hub), base_url=origin, client=("127.0.0.1", 10104)) as client:
        response = login(client, "admin", "admin")
        assert response.status_code == 200
        assert response.json()["bootstrap_required"] is True
        assert hub.db.query_one("SELECT 1 FROM admins") is None
        assert "lrh_session" not in client.cookies

        csrf = response.json()["csrf"]
        headers = {"Origin": origin, "X-CSRF-Token": csrf}
        assert client.post("/auth/bootstrap", headers=headers, json={
            "username": "admin", "password": "wrong", "new_password": "A-secure-bootstrap-password-2026"
        }).status_code == 401
        assert client.post("/auth/bootstrap", headers=headers, json={
            "username": "admin", "password": "admin", "new_password": "short"
        }).status_code == 422
        changed = client.post("/auth/bootstrap", headers=headers, json={
            "username": "admin", "password": "admin", "new_password": "A-secure-bootstrap-password-2026"
        })
        assert changed.status_code == 200
        assert "lrh_session" in client.cookies
        phc = hub.db.query_one("SELECT phc FROM admins WHERE name='admin'")["phc"]
        assert phc.startswith("$argon2id$") and "admin" not in phc

        client.post("/auth/logout", headers={"Origin": origin, "X-CSRF-Token": changed.json()["csrf"]})
        assert login(client, "admin", "admin").status_code == 401
        assert login(client, "admin", "A-secure-bootstrap-password-2026").status_code == 200

    other = build_hub(fixture_settings(hub.settings.data_dir.parent / "remote"), credential_backend=InMemoryBackend(), executor=None)
    try:
        with TestClient(create_app(other), base_url="http://localhost", client=("203.0.113.4", 10105)) as remote:
            assert login(remote, "admin", "admin").status_code == 401
            assert other.db.query_one("SELECT 1 FROM admins") is None
    finally:
        other.close()


def test_bootstrap_ui_has_forced_password_change_form():
    from local_rag_hub.app import ui_dir

    html = (ui_dir() / "index.html").read_text(encoding="utf-8")
    js = (ui_dir() / "app.js").read_text(encoding="utf-8")
    assert all(marker in html for marker in ("bootstrap-form", "bootstrap-password", "bootstrap-confirm"))
    assert "bootstrap_required" in js and "/auth/bootstrap" in js


def test_sources_ui_has_beginner_help_examples_and_allowed_root_guidance():
    from local_rag_hub.app import ui_dir

    html = (ui_dir() / "index.html").read_text(encoding="utf-8")
    js = (ui_dir() / "app.js").read_text(encoding="utf-8")
    css = (ui_dir() / "style.css").read_text(encoding="utf-8")
    assert "source-help" in js
    assert all(marker in js for marker in (
        "SOURCE_EXAMPLES", "예시 채우기", "허용된 폴더", "LRH_ALLOWED_ROOTS", "D:\\\\RAG_DATA",
        "입력항목 도움말", "연결 테스트 실패"
    ))
    assert ".help-grid" in css and ".help-code" in css


def test_local_folder_picker_requires_browser_session_csrf_and_loopback_and_persists(hub, tmp_path, monkeypatch):
    import local_rag_hub.app as app_module

    selected = tmp_path / "사용자 선택 폴더"
    selected.mkdir()
    hub.env_path = tmp_path / ".env"
    hub.env_path.write_text("LRH_PORT=8792\n# keep this comment\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(app_module, "pick_windows_folder", lambda initial=None: calls.append(initial) or str(selected))

    password = secrets.token_urlsafe(24)
    hub.admin.create("picker.admin", password)
    _, api_key = hub.keys.create("picker-api", "admin")
    origin = "http://127.0.0.1"
    with TestClient(create_app(hub), base_url=origin, client=("127.0.0.1", 10106)) as client:
        assert client.post("/api/v1/local-folders/pick", headers={"Authorization": "Bearer " + api_key}, json={}).status_code == 401
        assert login(client, "picker.admin", password).status_code == 200
        assert client.post("/api/v1/local-folders/pick", json={}).status_code == 403
        response = client.post("/api/v1/local-folders/pick", headers=session_headers(client), json={})
        assert response.status_code == 200, response.text
        assert response.json()["path"] == str(selected)
        assert response.json()["added_to_allowed_roots"] is True

    assert calls == [None]
    assert selected in hub.settings.allowed_roots
    saved = hub.env_path.read_text(encoding="utf-8")
    assert "# keep this comment" in saved and "LRH_ALLOWED_ROOTS=" in saved and str(selected) in saved

    calls.clear()
    with TestClient(create_app(hub), base_url="http://localhost", client=("203.0.113.4", 10107)) as remote:
        assert login(remote, "picker.admin", password).status_code == 200
        assert remote.post("/api/v1/local-folders/pick", headers=session_headers(remote), json={}).status_code == 404
    assert calls == []


def test_sources_ui_has_windows_picker_and_korean_manual():
    from local_rag_hub.app import ui_dir

    html = (ui_dir() / "index.html").read_text(encoding="utf-8")
    js = (ui_dir() / "app.js").read_text(encoding="utf-8")
    assert "data-tab=\"help\"" in html
    assert all(marker in js for marker in (
        "/local-folders/pick", "윈도우 탐색기에서 폴더 선택", "폴더 선택 및 읽기 허용",
        "엄격 모드", "허용 게시자", "삭제 정책", "자료 묶음 (Collection)", "VIEWS.help"
    ))


def test_settings_ui_shows_mcp_address_transport_and_api_key_usage():
    from local_rag_hub.app import ui_dir

    html = (ui_dir() / "index.html").read_text(encoding="utf-8")
    js = (ui_dir() / "app.js").read_text(encoding="utf-8")
    assert "/ui/app.js?v=20261202-mcp1" in html
    assert all(marker in js for marker in (
        "MCP 서버 주소", "location.origin + '/mcp'", "Streamable HTTP",
        "Authorization: Bearer", "주소 복사", "read 키", "admin 키"
    ))


def test_login_rate_limit_idle_absolute_and_logout_all(hub):
    user, pw = "review.admin", secrets.token_urlsafe(24)
    hub.admin.create(user, pw)
    now = [100_000.0]
    hub.admin.clock = lambda: now[0]
    for _ in range(5):
        assert hub.admin.login(user, "incorrect", "127.0.0.1") is None
    assert hub.admin.login(user, pw, "127.0.0.2") is None  # account lock crosses peer addresses
    now[0] += 61
    token = hub.admin.login(user, pw, "127.0.0.2")[0]
    now[0] += IDLE
    assert hub.admin.session(token) is None
    token = hub.admin.login(user, pw, "127.0.0.2")[0]
    for _ in range(ABSOLUTE // (IDLE - 60)):
        now[0] += IDLE - 60
        assert hub.admin.session(token)
    now[0] += ABSOLUTE % (IDLE - 60)
    assert hub.admin.session(token) is None
    t1 = hub.admin.login(user, pw, "127.0.0.2")[0]
    t2 = hub.admin.login(user, pw, "127.0.0.2")[0]
    hub.admin.revoke_all(user)
    assert hub.admin.session(t1) is None and hub.admin.session(t2) is None


def test_local_recovery_checks_socket_peer_and_forwarding(hub):
    with TestClient(create_app(hub), base_url="http://localhost", client=("203.0.113.4", 10102)) as client:
        for headers in ({}, {"X-Forwarded-For": "127.0.0.1"}, {"Forwarded": "for=127.0.0.1"}):
            assert client.get("/recover", headers=headers).status_code == 404
            assert client.post("/auth/recovery/request", headers=headers, json={"username": "fixture"}).status_code == 404
    with TestClient(create_app(hub), base_url="http://127.0.0.1", client=("127.0.0.1", 10103)) as client:
        assert client.get("/recover").status_code == 200
        assert client.get("/recover", headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 404
        assert client.post("/auth/recovery/request", json={"username": "fixture"}).status_code == 403


def test_recovery_code_only_after_verification_expires_and_is_single_use(hub):
    user, pw, new = "mail.admin", secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    hub.admin.create(user, pw)
    channel = hub.channels.create({"name": "local SMTP", "type": "email", "config": {
        "host": "127.0.0.1", "security": "none", "from": "hub@example.test", "to": ["ops@example.test"]}})
    now = [100_000.0]
    hub.admin.clock = lambda: now[0]
    addr = "private@example.test"
    mail = hub.admin.configure_recovery(user, addr, channel["id"], pw, "peer")
    verify = mail[-1].split()[4].rstrip(".")
    assert len(verify) == 8 and verify.isdigit()
    assert hub.admin.issue(user, "reset", "peer") is None
    assert hub.admin.issue(user, "verify", "peer") is None
    assert hub.admin.confirm(user, "verify", verify)[0]
    assert not hub.admin.confirm(user, "verify", verify)[0]
    assert addr not in str(hub.admin.recovery_status(user))
    now[0] += 60
    reset = hub.admin.issue(user, "reset", "peer")[-1].split()[4].rstrip(".")
    digest = hub.db.query_one("SELECT digest FROM admin_otp")["digest"]
    assert digest != reset and len(digest) == 64
    bad = ("0" if reset[0] != "0" else "1") + reset[1:]
    for _ in range(5):
        assert not hub.admin.confirm(user, "reset", bad, new)[0]
    assert not hub.admin.confirm(user, "reset", reset, new)[0]
    now[0] += 60
    expired = hub.admin.issue(user, "reset", "peer")[-1].split()[4].rstrip(".")
    now[0] += OTP_TTL
    assert not hub.admin.confirm(user, "reset", expired, new)[0]
    token = hub.admin.login(user, pw, "peer")[0]
    reset = hub.admin.issue(user, "reset", "peer")[-1].split()[4].rstrip(".")
    ok, notice = hub.admin.confirm(user, "reset", reset, new)
    assert ok and reset not in notice[-1] and new not in notice[-1]
    assert hub.admin.session(token) is None and not hub.admin.confirm(user, "reset", reset, new)[0]
    now[0] += 60
    assert hub.admin.issue(user, "reset", "peer")
    now[0] += 60
    assert hub.admin.issue(user, "reset", "peer") is None


def make_source(hub, root, **policy):
    return hub.sources.create({"name": "fixtures", "endpoint": str(root), "type": "local_folder", "provenance": policy})


def test_embedding_skip_rename_grace_and_atomic_swap(hub, tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    source = make_source(hub, root, deletion_policy="remove-after-grace-days")
    a, b = root / "alpha.txt", root / "bravo.txt"
    a.write_text("original apricot", encoding="utf-8")
    b.write_text("persistent berry", encoding="utf-8")
    calls = []
    embed = hub.embedding.embed

    def count(text):
        calls.append(text)
        return embed(text)

    hub.embedding.embed = count
    assert hub.pipeline.index_source(source)["new"] == 2 and len(calls) == 2
    calls.clear()
    assert hub.pipeline.index_source(source)["unchanged"] == 2 and not calls
    moved = a.with_name("renamed.txt")
    a.rename(moved)
    assert hub.pipeline.index_source(source)["metadata_only"] == 1 and not calls
    assert hub.search.search("apricot", mode="keyword")["results"][0]["citation"]["location"].endswith("renamed.txt")

    a = moved
    a.write_text("replacement cherry", encoding="utf-8")
    upsert = hub.vector.upsert_many

    def faulty(items):
        upsert(items)
        raise RuntimeError("injected after vector write")

    hub.vector.upsert_many = faulty
    assert hub.pipeline.index_source(source)["failed"] == 1
    for mode in ("keyword", "hybrid", "similarity"):
        assert any("apricot" in hit["text"] for hit in hub.search.search("apricot", mode=mode)["results"])
    assert hub.search.search("cherry", mode="keyword")["count"] == 0
    hub.vector.upsert_many = upsert
    assert hub.pipeline.index_source(source, only_locations={str(a)})["updated"] == 1
    b.unlink()
    assert hub.pipeline.index_source(source)["deleted_candidate"] == 1
    assert hub.search.search("berry", mode="keyword")["count"] == 1
    root.rename(tmp_path / "temporarily-unreachable")
    assert hub.pipeline.index_source(source)["status"] == "failed"
    assert hub.db.query_one("SELECT count(*) c FROM deletion_candidates")["c"] == 1


def test_budgets_preserve_work_and_run_once_per_schedule(hub, tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    source = make_source(hub, root)
    for i in range(3):
        (root / f"{i}.txt").write_text(f"document fixture number {i}", encoding="utf-8")
    schedule = hub.scheduler.create({"name": "checkpoint", "kind": "manual", "source_id": source["id"],
                                     "max_documents": 1, "max_run_minutes": 60})
    runs = [hub.jobs.get(hub.scheduler.run_now(schedule["id"])["job_ids"][0])["stats"] for _ in range(3)]
    assert [r["new"] for r in runs] == [1, 1, 1]
    assert [r["remaining"] for r in runs] == [2, 1, 0]
    assert [r["budget_reached"] for r in runs] == [True, True, False]
    hub.jobs.autostart = False
    assert not hub.scheduler.run_now(schedule["id"])["skipped"]
    assert hub.scheduler.run_now(schedule["id"])["skipped"]


def test_process_interruption_recovers_committed_documents(tmp_path):
    settings = fixture_settings(tmp_path)
    root = tmp_path / "files"
    root.mkdir()
    for i in range(3):
        (root / f"{i}.txt").write_text(f"checkpoint content {i}", encoding="utf-8")
    hub = build_hub(settings, credential_backend=InMemoryBackend(), executor=None)
    source = make_source(hub, root)
    hub.jobs.autostart = False
    job = hub.jobs.submit(source["id"])[0]["id"]
    hub.close()
    script = """
import os
import sys
from pathlib import Path
from local_rag_hub.config import Settings
from local_rag_hub.credentials import InMemoryBackend
from local_rag_hub.jobs import JobHooks
from local_rag_hub.services import build_hub
root = Path(sys.argv[1])
s = Settings(data_dir=root / 'index', allowed_roots=[root], scheduler_enabled=False)
h = build_hub(s, credential_backend=InMemoryBackend(), executor=None)
original = JobHooks.emit
def crash_on_next_fetch(self, level, stage, message, location=None, data=None):
    if stage == 'fetch' and h.db.query_one("SELECT count(*) c FROM documents")['c'] == 1:
        os._exit(49)
    return original(self, level, stage, message, location, data)
JobHooks.emit = crash_on_next_fetch
h.jobs.run_job(sys.argv[2])
"""
    process = subprocess.run([sys.executable, "-I", "-c", script, str(tmp_path), job], timeout=30)
    assert process.returncode == 49
    hub = build_hub(settings, credential_backend=InMemoryBackend(), executor="thread")
    try:
        done = hub.db.query_one("SELECT id FROM documents")["id"]
        hub.jobs.recover()
        result = hub.jobs.wait(job, 10)
        assert result["status"] == "succeeded" and result["stats"]["unchanged"] == 1 and result["stats"]["new"] == 2
        assert hub.db.query_one("SELECT min(id) first,count(*) total FROM documents")[:] == (done, 3)
    finally:
        hub.close()


def test_window_and_dst(hub):
    spring = dt.datetime(2026, 3, 8, 5, tzinfo=dt.timezone.utc).timestamp()
    next_run = hub.scheduler._compute_next("daily", "30 2 * * *", spring, {"timezone": "America/New_York"})
    assert dt.datetime.fromtimestamp(next_run, dt.timezone.utc) == dt.datetime(2026, 3, 9, 6, 30, tzinfo=dt.timezone.utc)
    fall_first = dt.datetime(2026, 11, 1, 5, 30, tzinfo=dt.timezone.utc).timestamp()
    following = hub.scheduler._compute_next("daily", "30 1 * * *", fall_first, {"timezone": "America/New_York"})
    assert dt.datetime.fromtimestamp(following, dt.timezone.utc).day == 2
    ts = dt.datetime(2026, 9, 3, 2, tzinfo=dt.timezone.utc).timestamp()
    assert in_window({"timezone": "UTC", "allowed_window": "23:00-05:00"}, ts)
    assert not in_window({"timezone": "UTC", "allowed_window": "23:00-05:00", "quiet_hours": "01:00-03:00"}, ts)


def test_watchdog_cooldown_and_recovery_notification():
    state, calls = {}, []
    down, healthy = lambda: False, lambda: True

    def recover():
        calls.append("start")
        return True

    assert tick(state, down, recover, 100) == "watchdog_failed"
    assert tick(state, down, recover, 100 + COOLDOWN - 1) is None
    assert calls == ["start"]
    assert tick(state, healthy, recover, 100 + COOLDOWN) == "recovered"
    assert state["last_recovery"] == 100 + COOLDOWN and not state["unhealthy"] and calls == ["start"]
