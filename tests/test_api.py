"""Slice 8: REST API, auth scopes, security headers, secret handling, static UI hygiene."""
import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from local_rag_hub.app import create_app
from local_rag_hub.config import Settings
from local_rag_hub.credentials import InMemoryBackend
from local_rag_hub.services import build_hub

UI_DIR = Path(__file__).resolve().parent.parent / "src" / "local_rag_hub" / "ui"


class Env:
    pass


@pytest.fixture
def env(tmp_path):
    files = tmp_path / "files"
    files.mkdir()
    settings = Settings(data_dir=tmp_path / "data", allowed_roots=[files], scheduler_enabled=False)
    sent = []

    def handler(request: httpx.Request):
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    hub = build_hub(settings, credential_backend=InMemoryBackend(), executor=None, disk_free_fn=lambda p: 10 ** 12,
                    http_factory=lambda verify=True, timeout=30: httpx.Client(transport=httpx.MockTransport(handler)))
    e = Env()
    e.hub, e.files, e.sent, e.settings = hub, files, sent, settings
    _, e.admin_key = hub.keys.create("test-admin", "admin")
    _, e.read_key = hub.keys.create("test-reader", "read")
    e.client = TestClient(create_app(hub), base_url="http://127.0.0.1:8792")
    e.admin = {"Authorization": "Bearer " + e.admin_key}
    e.read = {"Authorization": "Bearer " + e.read_key}
    with e.client:
        yield e
    hub.close()


def make_source(env, name="docs", **kw):
    d = env.files / name
    d.mkdir(exist_ok=True)
    body = {"name": name, "type": "local_folder", "endpoint": str(d)}
    body.update(kw)
    r = env.client.post("/api/v1/sources", json=body, headers=env.admin)
    assert r.status_code == 201, r.text
    return r.json(), d


# ====================================================================== health / auth
def test_health_and_ready_need_no_auth(env):
    h = env.client.get("/health")
    assert h.status_code == 200 and h.json()["status"] == "ok" and "version" in h.json()
    r = env.client.get("/ready")
    assert r.status_code == 200 and r.json()["ready"] is True


def test_api_requires_key(env):
    assert env.client.get("/api/v1/sources").status_code == 401
    assert env.client.get("/api/v1/sources", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert env.client.get("/api/v1/sources", headers=env.read).status_code == 200
    assert env.client.get("/api/v1/sources", headers={"X-API-Key": env.admin_key}).status_code == 200


def test_read_scope_cannot_mutate_or_run(env):
    for method, path, body in (("post", "/api/v1/sources", {"name": "x", "type": "local_folder", "endpoint": "C:/x"}),
                               ("post", "/api/v1/credentials", {"label": "a", "kind": "token", "value": "v"}),
                               ("post", "/api/v1/index", {}), ("post", "/api/v1/keys", {"name": "n", "scope": "read"}),
                               ("post", "/api/v1/collections", {"name": "c"}), ("get", "/api/v1/credentials", None),
                               ("get", "/api/v1/logs", None), ("get", "/api/v1/keys", None)):
        r = getattr(env.client, method)(path, headers=env.read, **({"json": body} if body is not None else {}))
        assert r.status_code == 403, (method, path, r.status_code)


def test_whoami_and_scope(env):
    assert env.client.get("/api/v1/whoami", headers=env.read).json()["scope"] == "read"
    assert env.client.get("/api/v1/whoami", headers=env.admin).json()["scope"] == "admin"


def test_failed_auth_is_throttled(env):
    codes = [env.client.get("/api/v1/sources", headers={"Authorization": "Bearer bad%d" % i}).status_code for i in range(30)]
    assert 429 in codes
    assert env.client.get("/health").status_code == 200                      # health is never throttled


def test_security_headers_everywhere(env):
    for path, hdr in (("/health", {}), ("/api/v1/sources", env.admin), ("/ui/", {}), ("/api/v1/nope", env.admin)):
        r = env.client.get(path, headers=hdr)
        assert "default-src 'self'" in r.headers["content-security-policy"], path
        assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"
        assert r.headers["cache-control"] == "no-store"


def test_foreign_host_header_is_rejected_on_loopback(env):
    r = env.client.get("/health", headers={"Host": "evil.example.com"})
    assert r.status_code == 400


def test_openapi_is_authenticated_and_docs_are_disabled(env):
    assert env.client.get("/api/v1/openapi.json").status_code == 401
    spec = env.client.get("/api/v1/openapi.json", headers=env.read).json()
    assert "/api/v1/sources" in spec["paths"] and "/api/v1/search" in spec["paths"]
    assert env.client.get("/docs").status_code in (404, 405)


def test_unknown_route_and_unexpected_errors_do_not_leak(env):
    assert env.client.get("/api/v1/sources/src_missing", headers=env.admin).status_code == 404

    def boom():
        raise RuntimeError("secret-internal-detail password=hunter2")
    env.hub.search.search = lambda *a, **k: boom()
    r = env.client.get("/api/v1/search", params={"q": "x"}, headers=env.admin)
    assert r.status_code == 500 and "hunter2" not in r.text and "secret-internal" not in r.text


# ====================================================================== credentials
def test_credentials_are_write_only(env):
    r = env.client.post("/api/v1/credentials", json={"label": "mail", "kind": "password", "value": "PLAIN-SECRET-42"}, headers=env.admin)
    assert r.status_code == 201
    meta = r.json()
    assert "PLAIN-SECRET-42" not in r.text and meta["has_value"] is True and meta["id"].startswith("cred_")
    lst = env.client.get("/api/v1/credentials", headers=env.admin)
    assert "PLAIN-SECRET-42" not in lst.text and lst.json()[0]["id"] == meta["id"]
    assert env.client.get("/api/v1/credentials/" + meta["id"], headers=env.admin).status_code in (404, 405)
    rot = env.client.put("/api/v1/credentials/" + meta["id"], json={"value": "ROTATED-SECRET-43"}, headers=env.admin)
    assert rot.status_code == 200 and "ROTATED-SECRET-43" not in rot.text
    assert env.hub.credentials.get_secret(meta["id"]) == "ROTATED-SECRET-43"
    assert env.client.post("/api/v1/credentials", json={"label": "x", "kind": "t", "value": ""}, headers=env.admin).status_code == 422
    assert env.client.delete("/api/v1/credentials/" + meta["id"], headers=env.admin).status_code == 204


def test_credential_in_use_cannot_be_deleted(env):
    cid = env.client.post("/api/v1/credentials", json={"label": "k", "kind": "token", "value": "v1234"}, headers=env.admin).json()["id"]
    make_source(env, "withcred", credential_id=cid)
    r = env.client.delete("/api/v1/credentials/" + cid, headers=env.admin)
    assert r.status_code == 409 and "withcred" in r.text


def test_secret_in_source_config_is_rejected_with_422(env):
    r = env.client.post("/api/v1/sources", json={"name": "bad", "type": "local_folder", "endpoint": str(env.files),
                                                  "config": {"password": "inline-secret-9"}}, headers=env.admin)
    assert r.status_code == 422 and "credential" in r.text.lower() and "inline-secret-9" not in r.text


def test_api_responses_never_contain_planted_secrets(env):
    env.client.post("/api/v1/credentials", json={"label": "m", "kind": "password", "value": "SENTINEL-SECRET-XYZ"}, headers=env.admin)
    blob = ""
    for path in ("/api/v1/credentials", "/api/v1/sources", "/api/v1/status", "/api/v1/capabilities", "/api/v1/logs",
                 "/api/v1/settings", "/api/v1/channels", "/api/v1/jobs"):
        blob += env.client.get(path, headers=env.admin).text
    assert "SENTINEL-SECRET-XYZ" not in blob


# ====================================================================== sources / collections
def test_source_crud_over_api(env):
    src, d = make_source(env, provenance={"trust_level": "approved"})
    assert env.client.get("/api/v1/sources/" + src["id"], headers=env.read).json()["provenance"]["trust_level"] == "approved"
    up = env.client.patch("/api/v1/sources/" + src["id"], json={"enabled": False}, headers=env.admin)
    assert up.status_code == 200 and up.json()["enabled"] is False
    assert env.client.post("/api/v1/sources", json={"name": "docs", "type": "local_folder", "endpoint": str(d)},
                           headers=env.admin).status_code == 422
    assert env.client.delete("/api/v1/sources/" + src["id"], headers=env.admin).status_code == 204
    assert env.client.get("/api/v1/sources", headers=env.admin).json() == []


def test_collections_over_api(env):
    assert env.client.post("/api/v1/collections", json={"name": "manuals", "description": "d"}, headers=env.admin).status_code == 201
    names = [c["name"] for c in env.client.get("/api/v1/collections", headers=env.read).json()]
    assert {"default", "manuals"} <= set(names)
    assert env.client.delete("/api/v1/collections/default", headers=env.admin).status_code == 422
    assert env.client.delete("/api/v1/collections/manuals", headers=env.admin).status_code == 204


# ====================================================================== end to end: test / preview / index / search
def test_local_folder_end_to_end(env):
    src, d = make_source(env, provenance={"trust_level": "approved", "verification_policy": "internal"})
    (d / "winding.md").write_text("# Winding\nThe winding factor of the machine is 0.866.\n", encoding="utf-8")
    (d / "notes.txt").write_text("Cooling water jacket removes heat.", encoding="utf-8")
    t = env.client.post("/api/v1/sources/%s/test" % src["id"], headers=env.admin).json()
    assert t["ok"] is True and t["details"]["files"] == 2
    pv = env.client.post("/api/v1/sources/%s/preview" % src["id"], json={"limit": 5}, headers=env.admin).json()
    assert len(pv["items"]) == 2 and all("data" not in i for i in pv["items"])
    jobs = env.client.post("/api/v1/sources/%s/index" % src["id"], headers=env.admin)
    assert jobs.status_code == 202
    job = jobs.json()["jobs"][0]
    assert job["status"] == "succeeded" and job["stats"]["new"] == 2
    ev = env.client.get("/api/v1/jobs/%s/events" % job["id"], headers=env.read).json()
    assert {"discover", "fetch", "parse", "index"} <= {e["stage"] for e in ev["events"]}
    again = env.client.get("/api/v1/jobs/%s/events" % job["id"], params={"since_id": ev["events"][-1]["id"]}, headers=env.read).json()
    assert again["events"] == []

    for mode in ("keyword", "similarity", "hybrid"):
        r = env.client.get("/api/v1/search", params={"q": "winding factor", "mode": mode}, headers=env.read)
        assert r.status_code == 200, r.text
        res = r.json()["results"]
        assert res and res[0]["citation"]["location"].endswith("winding.md")
        assert res[0]["citation"]["verification_status"] == "verified" and res[0]["citation"]["source_name"] == "docs"
    post = env.client.post("/api/v1/search", json={"query": "cooling water", "top_k": 1}, headers=env.read).json()
    assert post["mode"] == "hybrid" and post["results"][0]["citation"]["location"].endswith("notes.txt")
    filt = env.client.get("/api/v1/search", params={"q": "winding", "source_id": src["id"], "min_trust": "official",
                                                    "mode": "keyword"}, headers=env.read).json()
    assert filt["results"] == []                                              # approved < official
    colls = env.client.get("/api/v1/collections", headers=env.read).json()
    assert next(c for c in colls if c["name"] == "default")["chunks"] >= 2

    second = env.client.post("/api/v1/sources/%s/index" % src["id"], headers=env.admin).json()["jobs"][0]
    assert second["stats"]["unchanged"] == 2 and second["stats"]["new"] == 0
    status = env.client.get("/api/v1/status", headers=env.read).json()
    assert status["sources"] == 1 and status["documents"] == 2 and status["chunks"] >= 2
    assert status["jobs"]["succeeded"] == 2 and "disk_free_mb" in status


def test_search_validation_errors(env):
    assert env.client.get("/api/v1/search", params={"q": "  "}, headers=env.read).status_code == 422
    assert env.client.get("/api/v1/search", params={"q": "x", "mode": "magic"}, headers=env.read).status_code == 422
    assert env.client.get("/api/v1/search", params={"q": "x", "top_k": 0}, headers=env.read).status_code == 422
    assert env.client.get("/api/v1/search", headers=env.read).status_code == 422


def test_index_all_and_job_control(env):
    a, da = make_source(env, "a")
    b, db_ = make_source(env, "b")
    (da / "x.txt").write_text("alpha", encoding="utf-8")
    (db_ / "y.txt").write_text("beta", encoding="utf-8")
    r = env.client.post("/api/v1/index", json={}, headers=env.admin)
    assert r.status_code == 202 and len(r.json()["jobs"]) == 2
    jobs = env.client.get("/api/v1/jobs", params={"status": "succeeded"}, headers=env.read).json()
    assert len(jobs) == 2
    jid = jobs[0]["id"]
    assert env.client.get("/api/v1/jobs/" + jid, headers=env.read).json()["id"] == jid
    assert env.client.post("/api/v1/jobs/%s/cancel" % jid, headers=env.admin).json()["cancelled"] is False
    assert env.client.get("/api/v1/jobs/%s/failed" % jid, headers=env.read).json() == []
    assert env.client.post("/api/v1/jobs/%s/retry" % jid, headers=env.admin).json()["jobs"] == []
    assert env.client.get("/api/v1/jobs/job_missing", headers=env.read).status_code == 404


def test_failed_documents_and_retry_over_api(env):
    src, d = make_source(env, file_types=["txt", "docx"])
    (d / "ok.txt").write_text("fine", encoding="utf-8")
    (d / "bad.docx").write_bytes(b"junk")
    job = env.client.post("/api/v1/sources/%s/index" % src["id"], headers=env.admin).json()["jobs"][0]
    assert job["status"] == "partial"
    failed = env.client.get("/api/v1/jobs/%s/failed" % job["id"], headers=env.read).json()
    assert len(failed) == 1 and failed[0]["location"].endswith("bad.docx")


def test_verify_source_endpoint_is_dry(env):
    src, d = make_source(env, provenance={"verification_policy": "internal", "trust_level": "official"})
    (d / "a.txt").write_text("alpha content", encoding="utf-8")
    r = env.client.post("/api/v1/sources/%s/verify" % src["id"], json={"limit": 5}, headers=env.admin)
    assert r.status_code == 200
    body = r.json()
    assert body["checked"] == 1 and body["statuses"] == {"verified": 1} and body["items"][0]["reasons"]
    assert "provenance" in body["scope"].lower() and "fact" in body["scope"].lower()
    assert env.hub.db.query_one("SELECT count(*) c FROM chunks")["c"] == 0           # nothing was indexed


def test_authenticated_web_login_endpoints(env):
    src = env.client.post("/api/v1/sources", json={"name": "portal", "type": "authenticated_web",
                                                    "endpoint": "https://portal.example.com/"}, headers=env.admin).json()
    st = env.client.get("/api/v1/sources/%s/login-status" % src["id"], headers=env.read).json()
    assert st["logged_in"] is False and "playwright" in st
    started = []
    env.hub.ctx.login_runner = lambda profile_dir, url: started.append(url) or {}
    r = env.client.post("/api/v1/sources/%s/login/start" % src["id"], headers=env.admin)
    assert r.status_code == 200 and started == ["https://portal.example.com/"]
    assert env.client.post("/api/v1/sources/%s/login/complete" % src["id"], headers=env.admin).json()["logged_in"] is True
    local, _ = make_source(env, "loc")
    assert env.client.get("/api/v1/sources/%s/login-status" % local["id"], headers=env.read).status_code == 422


def test_capability_error_maps_to_501(env):
    src = env.client.post("/api/v1/sources", json={"name": "portal", "type": "authenticated_web",
                                                    "endpoint": "https://portal.example.com/"}, headers=env.admin).json()
    from local_rag_hub.connectors import authenticated_web
    original = authenticated_web._have
    authenticated_web._have = lambda name: False
    try:
        r = env.client.post("/api/v1/sources/%s/login/start" % src["id"], headers=env.admin)
    finally:
        authenticated_web._have = original
    assert r.status_code == 501 and "playwright" in r.text


# ====================================================================== capabilities / settings / logs / keys
def test_capabilities_report(env):
    c = env.client.get("/api/v1/capabilities", headers=env.read).json()
    assert set(c) >= {"connectors", "parsers", "embedding", "vector", "credentials", "search_modes"}
    assert c["parsers"]["txt"]["available"] is True and c["parsers"]["pdf"]["requires"] in ([], ["pypdf"])
    assert c["embedding"]["active"] == "hash" and c["vector"]["active"] == "sqlite"
    assert c["credentials"]["backend"] in ("memory", "dpapi") and c["search_modes"] == ["keyword", "similarity", "hybrid"]
    assert "sentence-transformers" in c["embedding"]["available"] and "chroma" in c["vector"]["available"]


def test_settings_view_hides_nothing_secret(env):
    s = env.client.get("/api/v1/settings", headers=env.read).json()
    assert s["host"] == "127.0.0.1" and s["port"] == 8792 and s["default_search_mode"] == "hybrid"
    assert "allowed_roots" in s and "sqlite_path" in s


def test_logs_endpoint_and_export(env):
    env.hub.logs.log("info", "test", "hello password=hunter2")
    rows = env.client.get("/api/v1/logs", params={"level": "info"}, headers=env.admin).json()
    assert rows and "hunter2" not in json.dumps(rows)
    assert env.client.get("/api/v1/logs/export", params={"fmt": "txt"}, headers=env.admin).text.count("test") >= 1
    assert isinstance(env.client.get("/api/v1/logs/export", params={"fmt": "json"}, headers=env.admin).json(), list)
    assert env.client.get("/api/v1/logs/export", params={"fmt": "xml"}, headers=env.admin).status_code == 422
    assert env.client.post("/api/v1/logs/retention", headers=env.admin).status_code == 200


def test_api_key_management(env):
    r = env.client.post("/api/v1/keys", json={"name": "ci", "scope": "read"}, headers=env.admin)
    assert r.status_code == 201 and r.json()["key"].startswith("lrh_read_")
    key, kid = r.json()["key"], r.json()["id"]
    assert env.client.get("/api/v1/sources", headers={"Authorization": "Bearer " + key}).status_code == 200
    listing = env.client.get("/api/v1/keys", headers=env.admin)
    assert key not in listing.text and any(k["id"] == kid for k in listing.json())
    assert env.client.delete("/api/v1/keys/" + kid, headers=env.admin).status_code == 204
    assert env.client.get("/api/v1/sources", headers={"Authorization": "Bearer " + key}).status_code == 401
    assert env.client.post("/api/v1/keys", json={"name": "x", "scope": "root"}, headers=env.admin).status_code == 422


def test_keys_persist_as_hashes_only(env):
    rows = env.hub.db.query("SELECT * FROM api_keys")
    dump = json.dumps([dict(r) for r in rows])
    assert env.admin_key not in dump and env.read_key not in dump and len(rows) == 2


# ====================================================================== schedules / notifications
def test_schedules_over_api(env):
    src, _ = make_source(env)
    r = env.client.post("/api/v1/schedules", json={"name": "nightly", "kind": "cron", "expr": "0 2 * * *", "source_id": src["id"]},
                        headers=env.admin)
    assert r.status_code == 201 and r.json()["next_run"]
    sid = r.json()["id"]
    assert env.client.post("/api/v1/schedules", json={"name": "bad", "kind": "cron", "expr": "nope"}, headers=env.admin).status_code == 422
    assert env.client.patch("/api/v1/schedules/" + sid, json={"enabled": False}, headers=env.admin).json()["enabled"] is False
    assert [s["name"] for s in env.client.get("/api/v1/schedules", headers=env.read).json()] == ["nightly"]
    assert env.client.delete("/api/v1/schedules/" + sid, headers=env.admin).status_code == 204


def test_notification_channels_and_dry_run_over_api(env):
    cid = env.client.post("/api/v1/credentials", json={"label": "b", "kind": "token", "value": "bearer-xyz-777"}, headers=env.admin).json()["id"]
    r = env.client.post("/api/v1/channels", json={"name": "hook", "type": "webhook",
                                                  "config": {"url": "https://hooks.example.com/x", "bearer_credential_id": cid}},
                        headers=env.admin)
    assert r.status_code == 201
    ch = r.json()
    assert "bearer-xyz-777" not in r.text
    dry = env.client.post("/api/v1/channels/%s/test" % ch["id"], json={"dry_run": True}, headers=env.admin)
    assert dry.status_code == 200 and dry.json()["dry_run"] is True and "bearer-xyz-777" not in dry.text and env.sent == []
    real = env.client.post("/api/v1/channels/%s/test" % ch["id"], json={"dry_run": False}, headers=env.admin).json()
    assert real["status"] == "sent" and len(env.sent) == 1
    log = env.client.get("/api/v1/notifications/log", headers=env.admin).json()
    assert {"dry_run", "test_sent"} <= {row["status"] for row in log}
    assert env.client.post("/api/v1/channels", json={"name": "bad", "type": "sms", "config": {}}, headers=env.admin).status_code == 422
    assert env.client.post("/api/v1/channels/ch_missing/test", json={}, headers=env.admin).status_code == 404


def test_job_failure_triggers_configured_webhook(env):
    env.client.post("/api/v1/channels", json={"name": "hook", "type": "webhook", "triggers": ["failed"],
                                              "config": {"url": "https://hooks.example.com/x"}}, headers=env.admin)
    src, d = make_source(env)
    env.client.patch("/api/v1/sources/" + src["id"], json={"endpoint": str(env.files.parent / "elsewhere")}, headers=env.admin)
    job = env.client.post("/api/v1/sources/%s/index" % src["id"], headers=env.admin).json()["jobs"][0]
    assert job["status"] == "failed" and len(env.sent) == 1
    assert json.loads(env.sent[0].content)["type"] == "failed"


# ====================================================================== static UI hygiene
def test_ui_is_served_in_korean_with_all_tabs(env):
    r = env.client.get("/ui/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    html = r.text
    for label in ("대시보드", "Sources", "Collections", "Jobs", "Search Lab", "Schedules", "Notifications", "Credentials",
                  "Settings"):
        assert label in html, label
    assert env.client.get("/").status_code in (200, 307)
    assert env.client.get("/ui/app.js").status_code == 200 and env.client.get("/ui/style.css").status_code == 200
    assert env.client.get("/ui/../pyproject.toml").status_code in (400, 404)


def test_ui_source_has_no_unsafe_patterns():
    js = (UI_DIR / "app.js").read_text(encoding="utf-8")
    html = (UI_DIR / "index.html").read_text(encoding="utf-8")
    css = (UI_DIR / "style.css").read_text(encoding="utf-8")
    for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "localStorage"):
        assert bad not in js, bad
    assert not re.search(r"\son\w+\s*=", html), "inline event handler"
    assert not re.search(r"<style|style\s*=", html), "inline style"
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "inline script"
    assert "http://" not in html and "https://" not in html                   # no external resources
    assert "@import" not in css
    assert 'type="password"' in js or "type: 'password'" in js or 'type: "password"' in js
    assert "textContent" in js and "sessionStorage" not in js


def test_ui_credential_field_is_write_only():
    js = (UI_DIR / "app.js").read_text(encoding="utf-8")
    assert "autocomplete" in js and "new-password" in js
    assert re.search(r"value\s*=\s*['\"]{2}", js), "secret input must be cleared after submit"


# ====================================================================== Dify External Knowledge adapter
def test_dify_retrieval_adapter_shape_scope_and_threshold(env):
    src, d = make_source(env, provenance={"trust_level": "official", "verification_policy": "internal"})
    (d / "motor.md").write_text("# Motor\nThe winding factor of the machine is 0.866.\n", encoding="utf-8")
    (d / "sales.txt").write_text("Quarterly revenue grew in the northern region.", encoding="utf-8")
    env.client.post("/api/v1/sources/%s/index" % src["id"], headers=env.admin)
    body = {"knowledge_id": "default", "query": "winding factor", "retrieval_setting": {"top_k": 3, "score_threshold": 0.0}}
    r = env.client.post("/api/v1/dify/retrieval", json=body, headers=env.read)
    assert r.status_code == 200
    recs = r.json()["records"]
    assert recs and recs[0]["score"] == 1.0 and recs[0]["title"] == "Motor" and "0.866" in recs[0]["content"]
    meta = recs[0]["metadata"]
    assert meta["path"].endswith("motor.md") and meta["verification_status"] == "verified" and meta["trust_level"] == "official"
    assert all(0.0 <= x["score"] <= 1.0 for x in recs)
    body["retrieval_setting"]["score_threshold"] = 1.5
    assert env.client.post("/api/v1/dify/retrieval", json=body, headers=env.read).json()["records"] == []
    body["retrieval_setting"]["score_threshold"] = 0.0
    body["knowledge_id"] = "no-such-collection"
    assert env.client.post("/api/v1/dify/retrieval", json=body, headers=env.read).json()["records"] == []
    body["knowledge_id"] = "*"
    assert env.client.post("/api/v1/dify/retrieval", json=body, headers=env.read).json()["records"]
    assert env.client.post("/api/v1/dify/retrieval", json=body).status_code == 401
    assert env.client.post("/api/v1/dify/retrieval", json={"knowledge_id": "default"}, headers=env.read).status_code == 422
