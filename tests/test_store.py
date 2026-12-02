"""Slice 2: SQLite schema, Source and Collection CRUD with validation."""
import json
import sqlite3

import pytest

from local_rag_hub.config import Settings
from local_rag_hub.credentials import CredentialStore, InMemoryBackend
from local_rag_hub.db import Database
from local_rag_hub.sources import (CollectionRepo, SourceRepo, ValidationError, validate_sql_query)


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "hub.sqlite3")
    yield d
    d.close()


@pytest.fixture
def creds():
    return CredentialStore(InMemoryBackend())


@pytest.fixture
def repo(db, creds, tmp_path):
    return SourceRepo(db, Settings(data_dir=tmp_path), creds)


def local(name="docs", **kw):
    base = {"name": name, "type": "local_folder", "endpoint": "C:/data/docs"}
    base.update(kw)
    return base


# ------------------------------------------------------------------ database
def test_schema_created_with_fts5_and_wal(db):
    tables = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    for t in ("sources", "collections", "documents", "chunks", "chunks_fts", "jobs", "job_events", "failed_documents",
              "schedules", "channels", "notification_log", "logs", "credentials_ref", "api_keys", "settings"):
        assert t in tables, t
    assert db.query("PRAGMA journal_mode")[0][0].lower() == "wal"
    assert db.query("SELECT value FROM settings WHERE key='schema_version'")[0]["value"] == "1"


def test_reopen_is_idempotent(tmp_path):
    p = tmp_path / "x.sqlite3"
    Database(p).close()
    d = Database(p)
    assert d.query("SELECT count(*) AS n FROM sources")[0]["n"] == 0
    d.close()


# ------------------------------------------------------------------ sources
def test_create_source_applies_defaults(repo):
    s = repo.create(local())
    assert s["id"].startswith("src_")
    assert s["enabled"] is True and s["collection"] == "default"
    assert s["provenance"]["trust_level"] == "general"
    assert s["provenance"]["verification_policy"] == "basic"
    assert "md" in s["file_types"] and "pdf" in s["file_types"]
    assert s["include"] == [] and s["exclude"] == []
    assert repo.get(s["id"])["name"] == "docs"
    assert [x["name"] for x in repo.list()] == ["docs"]


def test_update_and_delete(repo):
    s = repo.create(local())
    u = repo.update(s["id"], {"enabled": False, "include": ["**/*.md"], "provenance": {"trust_level": "official"}})
    assert u["enabled"] is False and u["include"] == ["**/*.md"]
    assert u["provenance"]["trust_level"] == "official"
    assert u["provenance"]["verification_policy"] == "basic"          # merge, not replace
    repo.delete(s["id"])
    assert repo.list() == []


def test_unique_name(repo):
    repo.create(local("a"))
    with pytest.raises(ValidationError):
        repo.create(local("a", endpoint="C:/other"))


@pytest.mark.parametrize("bad", [
    {"type": "ftp2"}, {"name": ""}, {"endpoint": ""}, {"collection": "bad name!"},
    {"provenance": {"trust_level": "super"}}, {"provenance": {"verification_policy": "maybe"}},
    {"include": "notalist"}, {"file_types": ["exe;rm"]},
])
def test_invalid_sources_rejected(repo, bad):
    with pytest.raises(ValidationError):
        repo.create(local(**bad))


@pytest.mark.parametrize("key", ["password", "token", "api_key", "dsn", "connection_string", "cookie",
                                 "Authorization", "client_secret"])
def test_secrets_in_config_are_rejected(repo, key):
    with pytest.raises(ValidationError) as e:
        repo.create(local(config={key: "should-not-be-stored"}))
    assert "credential" in str(e.value).lower()


def test_secret_never_reaches_database(repo, db):
    with pytest.raises(ValidationError):
        repo.create(local(config={"password": "PLANT-SECRET-77"}))
    rows = db.query("SELECT config FROM sources")
    assert "PLANT-SECRET-77" not in json.dumps([dict(r) for r in rows])


def test_credential_reference_must_exist(repo, creds):
    with pytest.raises(ValidationError):
        repo.create(local(credential_id="cred_missing"))
    cid = creds.create("k", "token", "SECRET-VALUE-XYZ")["id"]
    s = repo.create(local(credential_id=cid))
    assert s["credential_id"] == cid
    assert "SECRET-VALUE-XYZ" not in json.dumps(s)


def test_type_specific_required_fields(repo):
    with pytest.raises(ValidationError):
        repo.create({"name": "w", "type": "public_web", "endpoint": "ftp://nope"})
    with pytest.raises(ValidationError):
        repo.create({"name": "f", "type": "ftp", "endpoint": "http://wrong"})
    repo.create({"name": "w", "type": "public_web", "endpoint": "https://example.com/docs"})
    repo.create({"name": "f", "type": "ftp", "endpoint": "sftp://files.example.com/pub"})
    repo.create({"name": "d", "type": "webdav", "endpoint": "https://dav.example.com/remote.php/dav/files/u"})
    repo.create({"name": "g", "type": "google_drive", "config": {"folder_id": "abc"}})


def test_sql_source_requires_credential_and_readonly_query(repo, creds):
    cid = creds.create("dsn", "dsn", "sqlite:///x.db")["id"]
    with pytest.raises(ValidationError):
        repo.create({"name": "s", "type": "sql", "config": {"query": "SELECT 1"}})            # no credential
    with pytest.raises(ValidationError):
        repo.create({"name": "s", "type": "sql", "credential_id": cid, "config": {"query": "DELETE FROM t"}})
    with pytest.raises(ValidationError):
        repo.create({"name": "s", "type": "sql", "credential_id": cid, "config": {}})          # no query/table
    ok = repo.create({"name": "s", "type": "sql", "credential_id": cid,
                      "config": {"query": "SELECT id, title, body FROM articles", "id_column": "id",
                                 "text_columns": ["title", "body"]}})
    assert ok["type"] == "sql"
    ok2 = repo.create({"name": "s2", "type": "sql", "credential_id": cid, "config": {"table": "articles"}})
    assert ok2["config"]["table"] == "articles"


@pytest.mark.parametrize("q", ["SELECT * FROM t", "  select a from b where c = 'x;y'", "WITH x AS (SELECT 1) SELECT * FROM x"])
def test_sql_validator_accepts_selects(q):
    validate_sql_query(q)


@pytest.mark.parametrize("q", ["DELETE FROM t", "SELECT 1; DROP TABLE t", "UPDATE t SET a=1", "INSERT INTO t VALUES (1)",
                               "PRAGMA writable_schema=1", "ATTACH DATABASE 'x' AS y", "SELECT 1 -- x\n; DELETE FROM t",
                               "CREATE TABLE t(a)", "EXEC xp_cmdshell 'dir'", "SELECT * INTO newt FROM t", "",
                               "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x"])
def test_sql_validator_rejects_destructive(q):
    with pytest.raises(ValidationError):
        validate_sql_query(q)


def test_email_source_without_filters_is_flagged(repo):
    s = repo.create({"name": "m", "type": "email", "endpoint": "imap.example.com", "config": {"folder": "INBOX"}})
    assert any("filter" in w.lower() for w in s["warnings"])
    s2 = repo.create({"name": "m2", "type": "email", "endpoint": "imap.example.com",
                      "config": {"filters": {"subject": ["report"]}}})
    assert s2["warnings"] == []


def test_plain_ftp_warns(repo):
    s = repo.create({"name": "f", "type": "ftp", "endpoint": "ftp://old.example.com/pub"})
    assert any("plain" in w.lower() or "unencrypted" in w.lower() for w in s["warnings"])


# ------------------------------------------------------------------ collections
def test_default_collection_and_auto_create(repo, db):
    colls = CollectionRepo(db)
    assert "default" in [c["name"] for c in colls.list()]
    repo.create(local(collection="manuals"))
    assert "manuals" in [c["name"] for c in colls.list()]


def test_collection_crud_and_delete_guard(repo, db):
    colls = CollectionRepo(db)
    c = colls.create("notes", "personal notes")
    assert c["description"] == "personal notes"
    with pytest.raises(ValidationError):
        colls.create("notes", "dup")
    repo.create(local(collection="notes"))
    with pytest.raises(ValidationError):
        colls.delete("notes")                                   # still referenced
    s = repo.list()[0]
    repo.delete(s["id"])
    colls.delete("notes")
    assert "notes" not in [c["name"] for c in colls.list()]
    with pytest.raises(ValidationError):
        colls.delete("default")


def test_collection_stats(repo, db):
    colls = CollectionRepo(db)
    repo.create(local(collection="default"))
    st = colls.list()[0]
    assert {"sources", "documents", "chunks"} <= set(st)
