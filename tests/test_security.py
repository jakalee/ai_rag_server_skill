"""Slice 1: settings, bind safety, redaction, credential store, API keys, security headers."""
import json
import os
import sys

import pytest

from local_rag_hub import security
from local_rag_hub.config import ConfigError, Settings, validate_bind
from local_rag_hub.credentials import (CredentialStore, DPAPIBackend, InMemoryBackend, CredentialError)


# ------------------------------------------------------------------ settings / bind safety
def test_defaults_are_loopback_8792_hybrid_utf8(tmp_path):
    s = Settings(data_dir=tmp_path)
    assert s.host == "127.0.0.1"
    assert s.port == 8792
    assert s.default_search_mode == "hybrid"
    assert s.sqlite_path == tmp_path / "hub.sqlite3"
    assert s.chroma_path == tmp_path / "chroma"
    assert {"txt", "md", "html", "json", "csv", "xml", "pdf", "docx", "pptx", "xlsx", "hwpx"} <= set(s.default_file_types)


def test_settings_from_env(tmp_path):
    env = {"LRH_HOST": "127.0.0.1", "LRH_PORT": "9001", "LRH_DATA_DIR": str(tmp_path / "d"),
           "LRH_DEFAULT_SEARCH_MODE": "keyword", "LRH_ALLOWED_ROOTS": os.pathsep.join([str(tmp_path / "a"), str(tmp_path / "b")])}
    s = Settings.from_env(env)
    assert s.port == 9001 and s.default_search_mode == "keyword"
    assert s.data_dir == tmp_path / "d"
    assert [str(p) for p in s.allowed_roots] == [str(tmp_path / "a"), str(tmp_path / "b")]


def test_invalid_search_mode_rejected(tmp_path):
    with pytest.raises(ConfigError):
        Settings(data_dir=tmp_path, default_search_mode="magic")


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "127.0.0.5"])
def test_loopback_hosts_start_without_keys(host, tmp_path):
    validate_bind(Settings(data_dir=tmp_path, host=host), has_admin_key=False)


@pytest.mark.parametrize("host", ["0.0.0.0", "10.1.2.20", "::", "myhost.example"])
def test_non_loopback_refuses_without_admin_key(host, tmp_path):
    with pytest.raises(ConfigError) as e:
        validate_bind(Settings(data_dir=tmp_path, host=host), has_admin_key=False)
    assert "admin" in str(e.value).lower()


def test_non_loopback_ok_with_admin_key_and_account(tmp_path):
    validate_bind(Settings(data_dir=tmp_path, host="0.0.0.0"), has_admin_key=True, has_admin_account=True)


# ------------------------------------------------------------------ redaction
def test_redact_dict_masks_secret_keys_recursively():
    data = {"name": "x", "password": "p1", "nested": {"api_token": "t1", "Authorization": "Bearer abc",
            "cookie": "sid=1", "connection_string": "Server=a;Password=zz", "dsn": "postgres://u:pw@h/db",
            "keep": "visible"}, "items": [{"secret": "s"}, {"ok": 1}]}
    out = security.redact(data)
    dumped = json.dumps(out)
    for leaked in ("p1", "t1", "abc", "sid=1", "zz", "pw@h", '"s"'):
        assert leaked not in dumped, leaked
    assert out["name"] == "x" and out["nested"]["keep"] == "visible" and out["items"][1] == {"ok": 1}
    assert security.MASK in dumped


@pytest.mark.parametrize("text,leak", [
    ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
    ("password=hunter2&user=bob", "hunter2"),
    ("connect postgres://bob:s3cret@db.local/app", "s3cret"),
    ("token: 123456:ABC-DEF_telegramlike", "123456:ABC-DEF_telegramlike"),
    ("Cookie: sessionid=abcdef; csrftoken=xyz", "abcdef"),
    ("Server=db;User Id=sa;Password=Sup3rSecret;", "Sup3rSecret"),
    ("https://api.telegram.org/bot123456:ABC-DEF_x/sendMessage", "123456:ABC-DEF_x"),
])
def test_redact_text_patterns(text, leak):
    assert leak not in security.redact_text(text)


def test_redact_text_keeps_normal_text():
    assert security.redact_text("indexed 12 documents in 3.2s") == "indexed 12 documents in 3.2s"


# ------------------------------------------------------------------ credential store
def test_store_never_returns_value_in_metadata():
    store = CredentialStore(InMemoryBackend())
    meta = store.create(label="mail", kind="password", value="sup3r-secret")
    assert meta["id"].startswith("cred_")
    assert "value" not in meta and "sup3r-secret" not in json.dumps(meta)
    assert store.get_secret(meta["id"]) == "sup3r-secret"
    listing = store.list()
    assert [m["id"] for m in listing] == [meta["id"]]
    assert "sup3r-secret" not in json.dumps(listing)


def test_store_rotate_and_delete():
    store = CredentialStore(InMemoryBackend())
    cid = store.create(label="k", kind="token", value="v1")["id"]
    store.rotate(cid, "v2")
    assert store.get_secret(cid) == "v2"
    store.delete(cid)
    with pytest.raises(CredentialError):
        store.get_secret(cid)


def test_store_rejects_empty_value():
    with pytest.raises(CredentialError):
        CredentialStore(InMemoryBackend()).create(label="x", kind="token", value="")


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows only")
def test_dpapi_backend_roundtrip_and_no_plaintext_on_disk(tmp_path):
    path = tmp_path / "creds.dpapi.json"
    backend = DPAPIBackend(path)
    store = CredentialStore(backend)
    cid = store.create(label="t", kind="token", value="PLAINTEXT-MARKER-12345")["id"]
    assert path.exists()
    assert b"PLAINTEXT-MARKER-12345" not in path.read_bytes()
    store2 = CredentialStore(DPAPIBackend(path))
    assert store2.get_secret(cid) == "PLAINTEXT-MARKER-12345"


# ------------------------------------------------------------------ api keys
def test_api_keys_hashed_and_scoped():
    keys = security.ApiKeyManager()
    admin_id, admin_key = keys.create("admin-key", "admin")
    read_id, read_key = keys.create("reader", "read")
    assert admin_key not in json.dumps(keys.export_hashes())
    p = keys.authenticate(admin_key)
    assert p.scope == "admin" and p.allows("admin") and p.allows("read")
    r = keys.authenticate(read_key)
    assert r.allows("read") and not r.allows("admin")
    assert keys.authenticate("wrong") is None
    assert keys.authenticate("") is None
    assert keys.has_admin()


def test_api_key_revoke():
    keys = security.ApiKeyManager()
    kid, key = keys.create("a", "admin")
    keys.revoke(kid)
    assert keys.authenticate(key) is None and not keys.has_admin()


def test_security_headers_include_csp():
    h = security.security_headers()
    assert "default-src 'self'" in h["Content-Security-Policy"]
    assert "script-src 'self'" in h["Content-Security-Policy"]
    assert "'unsafe-inline'" not in h["Content-Security-Policy"].split("style-src")[0]
    assert h["X-Content-Type-Options"] == "nosniff"
    assert h["X-Frame-Options"] == "DENY"
    assert h["Referrer-Policy"] == "no-referrer"
    assert h["Cache-Control"] == "no-store"


def test_redact_text_is_linear_on_long_input():
    """Regression: the URL userinfo pattern backtracked quadratically and froze on 100 kB log lines."""
    import time
    for text in ("x" * 60000, "a1" * 30000, ("word " * 12000), "http" * 15000):
        t = time.time()
        security.redact_text(text)
        assert time.time() - t < 2.0, "redact_text too slow for %d chars" % len(text)
