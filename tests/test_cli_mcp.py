"""Slice 9: command line (init / gen-key / serve --check) and the MCP server (search, list_sources, run_index, get_job,
verify_source; execution tools need an admin key)."""
import json
import re
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from local_rag_hub import cli, mcp_server
from local_rag_hub.app import create_app
from local_rag_hub.config import Settings
from local_rag_hub.credentials import InMemoryBackend
from local_rag_hub.services import build_hub

ROOT = Path(__file__).resolve().parent.parent


# ====================================================================== CLI
def run_cli(args, env=None):
    return cli.main([str(a) for a in args], env=env or {})


def keys_in_db(data_dir):
    c = sqlite3.connect(str(Path(data_dir) / "hub.sqlite3"))
    rows = c.execute("SELECT id, scope, hash FROM api_keys").fetchall()
    c.close()
    return rows


def test_init_creates_keys_files_and_stores_only_hashes(tmp_path, capsys):
    data = tmp_path / "data"
    assert run_cli(["init", "--data-dir", data, "--credential-backend", "memory"]) == 0
    out = capsys.readouterr().out
    admin = (data / "secrets" / "admin_api_key.txt").read_text(encoding="utf-8").strip()
    read = (data / "secrets" / "read_api_key.txt").read_text(encoding="utf-8").strip()
    assert admin.startswith("lrh_admin_") and read.startswith("lrh_read_")
    assert admin not in out and read not in out and "admin_api_key.txt" in out        # paths are printed, keys are not
    rows = keys_in_db(data)
    assert sorted(r[1] for r in rows) == ["admin", "read"]
    assert admin not in json.dumps(rows) and read not in json.dumps(rows)


def test_init_is_idempotent_and_rotate_replaces_keys(tmp_path):
    data = tmp_path / "data"
    run_cli(["init", "--data-dir", data, "--credential-backend", "memory"])
    first = (data / "secrets" / "admin_api_key.txt").read_text(encoding="utf-8")
    run_cli(["init", "--data-dir", data, "--credential-backend", "memory"])
    assert (data / "secrets" / "admin_api_key.txt").read_text(encoding="utf-8") == first
    assert len(keys_in_db(data)) == 2
    assert run_cli(["init", "--data-dir", data, "--rotate", "--credential-backend", "memory"]) == 0
    second = (data / "secrets" / "admin_api_key.txt").read_text(encoding="utf-8")
    assert second != first and len(keys_in_db(data)) == 2


def test_gen_key_prints_once_and_registers(tmp_path, capsys):
    data = tmp_path / "data"
    assert run_cli(["gen-key", "--data-dir", data, "--scope", "read", "--name", "ci", "--credential-backend", "memory"]) == 0
    key = capsys.readouterr().out.strip().splitlines()[-1]
    assert key.startswith("lrh_read_")
    assert [r[1] for r in keys_in_db(data)] == ["read"]
    assert run_cli(["gen-key", "--data-dir", data, "--scope", "root", "--credential-backend", "memory"]) == 2


def test_serve_check_refuses_non_loopback_without_admin_key(tmp_path, capsys):
    data = tmp_path / "data"
    assert run_cli(["serve", "--check", "--data-dir", data, "--host", "0.0.0.0", "--credential-backend", "memory"]) == 2
    assert "admin" in capsys.readouterr().err.lower()
    run_cli(["init", "--data-dir", data, "--credential-backend", "memory"])
    check = ["serve", "--check", "--data-dir", data, "--host", "0.0.0.0", "--credential-backend", "memory"]
    assert run_cli(check) == 2
    from test_review_regressions import auth_backend
    settings = Settings(data_dir=data, password_backend=auth_backend())
    hub = build_hub(settings, credential_backend=InMemoryBackend(), executor=None)
    try:
        import secrets
        hub.admin.create("fixture.admin", secrets.token_urlsafe(24))
    finally:
        hub.close()
    assert run_cli(check, {"LRH_PASSWORD_BACKEND": settings.password_backend}) == 0


def test_serve_check_loopback_without_keys_warns(tmp_path, capsys):
    assert run_cli(["serve", "--check", "--data-dir", tmp_path / "d", "--credential-backend", "memory"]) == 0
    assert "init" in capsys.readouterr().out.lower()


def test_serve_uses_port_8792_by_default_and_env_overrides(tmp_path, capsys):
    run_cli(["serve", "--check", "--data-dir", tmp_path / "d", "--credential-backend", "memory"])
    assert "8792" in capsys.readouterr().out
    run_cli(["serve", "--check", "--data-dir", tmp_path / "d2", "--credential-backend", "memory"], env={"LRH_PORT": "9123"})
    assert "9123" in capsys.readouterr().out


def test_never_uses_ports_of_other_local_services(tmp_path):
    s = Settings(data_dir=tmp_path)
    assert s.port not in (8791, 8887)
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        assert "8791" not in line and "8887" not in line


def test_env_example_has_only_placeholders():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if re.search(r"KEY|TOKEN|SECRET|PASSWORD", key, re.I):
            assert value.strip() == "" or re.search(r"changeme|example|<.*>|placeholder", value, re.I), line


def test_env_file_is_loaded_without_overriding_real_env(tmp_path):
    (tmp_path / ".env").write_text("LRH_PORT=9555\nLRH_DEFAULT_SEARCH_MODE=keyword\n", encoding="utf-8")
    env = {"LRH_PORT": "9777"}
    from local_rag_hub.config import Settings, load_env_file
    load_env_file(tmp_path / ".env", env)
    s = Settings.from_env(env)
    assert s.port == 9777 and s.default_search_mode == "keyword"


# ====================================================================== MCP
@pytest.fixture
def stack(tmp_path):
    files = tmp_path / "files"
    files.mkdir()
    settings = Settings(data_dir=tmp_path / "data", allowed_roots=[files], scheduler_enabled=False)
    hub = build_hub(settings, credential_backend=InMemoryBackend(), executor=None, disk_free_fn=lambda p: 10 ** 12)
    _, admin_key = hub.keys.create("a", "admin")
    _, read_key = hub.keys.create("r", "read")
    app = create_app(hub)

    class S:
        pass
    s = S()
    s.hub, s.files, s.admin_key, s.read_key = hub, files, admin_key, read_key
    s.http = lambda key: TestClient(app, base_url="http://127.0.0.1:8792", headers={"Authorization": "Bearer " + key})
    s.admin_client = mcp_server.HubClient("http://127.0.0.1:8792", admin_key, client=s.http(admin_key))
    s.read_client = mcp_server.HubClient("http://127.0.0.1:8792", read_key, client=s.http(read_key))
    d = files / "docs"
    d.mkdir()
    (d / "winding.md").write_text("# Winding\nThe winding factor is 0.866 for twelve slots and eight poles.\n", encoding="utf-8")
    r = s.http(admin_key).post("/api/v1/sources", json={"name": "docs", "type": "local_folder", "endpoint": str(d),
                                                          "provenance": {"trust_level": "approved", "verification_policy": "internal"}})
    s.source = r.json()
    yield s
    hub.close()


def call(server, name, args=None):
    return mcp_server.call_tool(server, name, args or {})


def test_server_exposes_index_and_cancel_tools(stack):
    server = mcp_server.build_server(stack.admin_client)
    assert sorted(mcp_server.list_tool_names(server)) == ["cancel_job", "get_job", "list_sources", "run_index", "search", "verify_source"]


def test_admin_flow_list_index_job_search_verify(stack):
    server = mcp_server.build_server(stack.admin_client)
    sources = call(server, "list_sources")
    assert [s["name"] for s in sources["sources"]] == ["docs"] and "credential_id" not in json.dumps(sources)
    run = call(server, "run_index", {"source_id": stack.source["id"]})
    job = run["jobs"][0]
    assert job["status"] == "succeeded"
    detail = call(server, "get_job", {"job_id": job["id"], "include_events": True, "events_limit": 10})
    assert detail["job"]["stats"]["new"] == 1 and 0 < len(detail["events"]) <= 10
    found = call(server, "search", {"query": "winding factor", "mode": "hybrid", "top_k": 3})
    top = found["results"][0]
    assert top["citation"]["location"].endswith("winding.md") and top["citation"]["verification_status"] == "verified"
    assert len(top["text"]) <= 1200
    verify = call(server, "verify_source", {"source_id": stack.source["id"], "limit": 3})
    assert verify["statuses"] == {"verified": 1} and "fact" in verify["scope"].lower()


def test_read_key_can_search_but_not_execute(stack):
    admin = mcp_server.build_server(stack.admin_client)
    call(admin, "run_index", {"source_id": stack.source["id"]})
    before = stack.hub.db.query_one("SELECT count(*) c FROM jobs")["c"]
    server = mcp_server.build_server(stack.read_client)
    assert call(server, "search", {"query": "winding"})["count"] >= 1
    assert call(server, "list_sources")["sources"]
    for name, args in (("run_index", {"source_id": stack.source["id"]}), ("verify_source", {"source_id": stack.source["id"]})):
        with pytest.raises(mcp_server.McpToolError) as e:
            call(server, name, args)
        assert "admin" in str(e.value).lower()
    assert stack.hub.db.query_one("SELECT count(*) c FROM jobs")["c"] == before


def test_tool_errors_are_clear_and_secret_free(stack):
    server = mcp_server.build_server(stack.admin_client)
    with pytest.raises(mcp_server.McpToolError) as e:
        call(server, "get_job", {"job_id": "job_missing"})
    assert "not found" in str(e.value).lower()
    with pytest.raises(mcp_server.McpToolError) as e2:
        call(server, "search", {"query": "x", "mode": "magic"})
    assert "mode" in str(e2.value).lower()
    bad = mcp_server.build_server(mcp_server.HubClient("http://127.0.0.1:8792", "lrh_admin_wrong", client=stack.http("lrh_admin_wrong")))
    with pytest.raises(mcp_server.McpToolError) as e3:
        call(bad, "list_sources")
    assert "api key" in str(e3.value).lower() and "lrh_admin_wrong" not in str(e3.value)


def test_main_requires_api_key_and_check_mode(stack, capsys):
    assert mcp_server.main(["--check"], env={}) == 2
    assert "LRH_API_KEY" in capsys.readouterr().err
    assert mcp_server.main(["--check"], env={"LRH_API_KEY": "lrh_read_x", "LRH_URL": "http://127.0.0.1:8792"}) == 0
    out = capsys.readouterr().out
    assert "lrh_read_x" not in out and "http://127.0.0.1:8792" in out


def test_mcp_client_never_logs_or_returns_the_key(stack):
    c = stack.admin_client
    assert stack.admin_key not in repr(c) and stack.admin_key not in str(c.__dict__.get("base_url", ""))
