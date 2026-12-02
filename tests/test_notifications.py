"""Slice 7: notification channels (webhook / email / Telegram), triggers, dedupe, cooldown, rate limit, retry, dry-run.
Everything is delivered to local fakes (httpx MockTransport, fake SMTP); nothing leaves the machine."""
import hashlib
import hmac
import json

import httpx
import pytest

from local_rag_hub.config import Settings
from local_rag_hub.credentials import CredentialStore, InMemoryBackend
from local_rag_hub.db import Database
from local_rag_hub.notifications import ChannelRepo, NotificationService, build_payload
from local_rag_hub.sources import ValidationError


class Rig:
    pass


@pytest.fixture
def rig(tmp_path):
    r = Rig()
    r.db = Database(tmp_path / "hub.sqlite3")
    r.settings = Settings(data_dir=tmp_path / "data")
    r.creds = CredentialStore(InMemoryBackend())
    r.channels = ChannelRepo(r.db, r.creds)
    r.requests = []
    r.fail_times = 0
    r.clock = {"now": 1_800_000_000.0}
    r.sleeps = []
    r.smtp_sent = []

    def handler(request: httpx.Request):
        r.requests.append(request)
        if r.fail_times > 0:
            r.fail_times -= 1
            return httpx.Response(503, text="try later token=zzz-secret")
        return httpx.Response(200, json={"ok": True})

    def http_factory(verify=True, timeout=10.0):
        r.verify = verify
        return httpx.Client(transport=httpx.MockTransport(handler))

    class FakeSMTP:
        def __init__(self, host, port, security):
            self.host, self.port, self.security, self.login_args = host, port, security, None
            r.smtp_sent.append(self)
            self.messages = []

        def login(self, user, pw):
            self.login_args = (user, pw)

        def send_message(self, msg):
            self.messages.append(msg)

        def quit(self):
            pass

    r.service = NotificationService(r.db, r.channels, r.creds, http_factory=http_factory,
                                    smtp_factory=lambda h, p, s: FakeSMTP(h, p, s), sleep=r.sleeps.append,
                                    now=lambda: r.clock["now"])
    yield r
    r.db.close()


def event(type_="failed", severity="error", source="docs", error="boom", **kw):
    e = {"type": type_, "severity": severity, "source_id": "src_1", "source_name": source, "job_id": "job_1",
         "summary": "job failed: 0 new", "stats": {"new": 0, "failed": 2}, "error": error}
    e.update(kw)
    return e


def webhook(rig, **kw):
    cfg = {"name": "hook", "type": "webhook", "config": {"url": "https://hooks.example.com/lrh"}}
    cfg.update(kw)
    return rig.channels.create(cfg)


# ====================================================================== channel CRUD
def test_channel_crud_and_defaults(rig):
    ch = webhook(rig)
    assert ch["enabled"] is True and ch["min_severity"] == "info"
    assert set(ch["triggers"]) >= {"failed", "partial", "auth_expired", "recovered"}
    assert ch["cooldown_sec"] > 0 and ch["rate_limit_per_hour"] > 0
    up = rig.channels.update(ch["id"], {"enabled": False, "triggers": ["failed"], "min_severity": "error"})
    assert up["enabled"] is False and up["triggers"] == ["failed"]
    assert [c["name"] for c in rig.channels.list()] == ["hook"]
    rig.channels.delete(ch["id"])
    assert rig.channels.list() == []


@pytest.mark.parametrize("bad", [
    {"type": "sms"}, {"name": ""}, {"triggers": ["exploded"]}, {"min_severity": "fatal"},
    {"config": {"url": "ftp://x"}}, {"config": {}}, {"cooldown_sec": -1}, {"rate_limit_per_hour": 0},
    {"config": {"url": "https://x.example.com", "token": "inline-secret"}},
    {"config": {"url": "https://x.example.com", "headers": {"Authorization": "Bearer inline"}}},
    {"credential_id": "cred_missing"},
])
def test_invalid_channels_rejected(rig, bad):
    with pytest.raises(ValidationError):
        webhook(rig, **bad)


def test_http_webhook_gets_https_warning_and_public_view_has_no_secrets(rig):
    cid = rig.creds.create("hmac", "secret", "super-hmac-secret")["id"]
    ch = webhook(rig, config={"url": "http://hooks.example.com/x", "hmac_credential_id": cid})
    assert any("https" in w.lower() for w in ch["warnings"])
    assert "super-hmac-secret" not in json.dumps(ch)


def test_email_and_telegram_validation(rig):
    with pytest.raises(ValidationError):
        rig.channels.create({"name": "m", "type": "email", "config": {"host": "smtp.example.com"}})            # no from/to
    with pytest.raises(ValidationError):
        rig.channels.create({"name": "t", "type": "telegram", "config": {"chat_id": "123"}})                  # no token credential
    cid = rig.creds.create("bot", "token", "123456:ABCDEF-token-value-XYZ0123456789")["id"]
    ok = rig.channels.create({"name": "t", "type": "telegram", "config": {"chat_id": "123"}, "credential_id": cid})
    assert ok["type"] == "telegram"
    mc = rig.creds.create("smtp", "basic", json.dumps({"username": "u", "password": "p"}))["id"]
    ok2 = rig.channels.create({"name": "m", "type": "email", "credential_id": mc,
                               "config": {"host": "smtp.example.com", "port": 587, "security": "starttls",
                                          "from": "hub@example.com", "to": ["ops@example.com"]}})
    assert ok2["type"] == "email"
    with pytest.raises(ValidationError):
        rig.channels.create({"name": "m3", "type": "email", "credential_id": mc,
                             "config": {"host": "h", "from": "bad", "to": ["a@b.c"]}})


# ====================================================================== payload
def test_payload_is_whitelisted_and_has_no_content(rig):
    p = build_payload(event(summary="done", error="failed with password=hunter2 for user", extra_secret="x",
                            document_text="CONFIDENTIAL BODY"), now=1_800_000_000.0)
    assert set(p) == {"app", "type", "severity", "source", "job_id", "summary", "stats", "error", "timestamp"}
    dump = json.dumps(p)
    assert "hunter2" not in dump and "CONFIDENTIAL" not in dump and "extra_secret" not in dump
    assert p["source"] == {"id": "src_1", "name": "docs"} and p["app"] == "local-rag-hub"


def test_payload_withholds_error_for_sensitive_source_types(rig):
    p = build_payload(event(error="IMAP subject 'Salary review' failed", source_type="email"), now=1.0)
    assert "Salary" not in json.dumps(p) and "withheld" in p["error"].lower()
    p2 = build_payload(event(error="query SELECT * FROM payroll failed", source_type="sql"), now=1.0)
    assert "payroll" not in json.dumps(p2)


# ====================================================================== webhook delivery
def test_webhook_delivery_with_hmac_bearer_and_custom_header(rig):
    hm = rig.creds.create("hmac", "secret", "hmac-secret-123")["id"]
    br = rig.creds.create("bearer", "token", "bearer-token-456")["id"]
    webhook(rig, config={"url": "https://hooks.example.com/lrh", "headers": {"X-Team": "ops"},
                         "hmac_credential_id": hm, "bearer_credential_id": br})
    out = rig.service.notify(event())
    assert [o["status"] for o in out] == ["sent"] and out[0]["attempts"] == 1
    req = rig.requests[0]
    assert req.method == "POST" and req.headers["content-type"].startswith("application/json")
    assert req.headers["authorization"] == "Bearer bearer-token-456" and req.headers["x-team"] == "ops"
    ts = req.headers["x-lrh-timestamp"]
    expected = hmac.new(b"hmac-secret-123", ("%s." % ts).encode() + req.content, hashlib.sha256).hexdigest()
    assert req.headers["x-lrh-signature"] == "sha256=" + expected
    body = json.loads(req.content)
    assert body["type"] == "failed" and body["source"]["name"] == "docs"
    assert "hmac-secret-123" not in req.content.decode() and rig.verify is True


# ====================================================================== email delivery
def test_email_delivery(rig):
    mc = rig.creds.create("smtp", "basic", json.dumps({"username": "mailer", "password": "mail-pw-789"}))["id"]
    rig.channels.create({"name": "m", "type": "email", "credential_id": mc,
                         "config": {"host": "smtp.example.com", "port": 587, "security": "starttls",
                                    "from": "hub@example.com", "to": ["ops@example.com", "lead@example.com"]}})
    out = rig.service.notify(event())
    assert out[0]["status"] == "sent"
    smtp = rig.smtp_sent[0]
    assert (smtp.host, smtp.port, smtp.security) == ("smtp.example.com", 587, "starttls")
    assert smtp.login_args == ("mailer", "mail-pw-789")
    msg = smtp.messages[0]
    assert msg["To"] == "ops@example.com, lead@example.com" and msg["From"] == "hub@example.com"
    assert "failed" in msg["Subject"] and "docs" in msg["Subject"]
    body = msg.get_content()
    assert "mail-pw-789" not in body and "job failed" in body


# ====================================================================== telegram delivery
TOKEN = "123456:ABCDEF-token-value-XYZ0123456789"


def telegram(rig):
    cid = rig.creds.create("bot", "token", TOKEN)["id"]
    return rig.channels.create({"name": "tg", "type": "telegram", "credential_id": cid, "config": {"chat_id": "42"}})


def test_telegram_plain_text_and_token_only_in_request_url(rig):
    telegram(rig)
    rig.service.notify(event(summary="*bold* _it_ [link](http://x) `code` <b>x</b>\x07\x1b[31m red"))
    req = rig.requests[0]
    assert str(req.url) == "https://api.telegram.org/bot%s/sendMessage" % TOKEN
    body = json.loads(req.content)
    assert body["chat_id"] == "42" and "parse_mode" not in body
    assert "\x07" not in body["text"] and "\x1b" not in body["text"]
    assert "*bold*" in body["text"]                                         # sent literally, never interpreted
    assert len(body["text"]) <= 4096
    rows = json.dumps([dict(r) for r in rig.db.query("SELECT * FROM notification_log")])
    assert TOKEN not in rows and "ABCDEF-token" not in rows


def test_telegram_message_is_truncated(rig):
    telegram(rig)
    rig.service.notify(event(summary="s" * 9000))
    assert len(json.loads(rig.requests[0].content)["text"]) <= 4096


# ====================================================================== routing
def test_trigger_and_severity_filters(rig):
    webhook(rig, triggers=["failed"], min_severity="error")
    assert rig.service.notify(event("succeeded", "info")) == []
    assert rig.service.notify(event("partial", "warning")) == []
    assert rig.service.notify(event("failed", "warning")) == []             # below min severity
    assert rig.service.notify(event("failed", "error"))[0]["status"] == "sent"
    webhook_off = rig.channels.create({"name": "off", "type": "webhook", "enabled": False,
                                       "config": {"url": "https://off.example.com/"}})
    assert all(o["channel_id"] != webhook_off["id"] for o in rig.service.notify(event("failed", "error", error="other")))


# ====================================================================== dedupe / cooldown / recovery / rate limit
def test_cooldown_groups_identical_errors_and_reports_count(rig):
    webhook(rig, cooldown_sec=900)
    assert rig.service.notify(event())[0]["status"] == "sent"
    for _ in range(2):
        rig.clock["now"] += 60
        assert rig.service.notify(event())[0]["status"] == "suppressed"
    assert len(rig.requests) == 1
    rig.clock["now"] += 1000
    again = rig.service.notify(event())[0]
    assert again["status"] == "sent"
    assert json.loads(rig.requests[1].content)["grouped_count"] == 3


def test_different_error_is_not_deduplicated(rig):
    webhook(rig, cooldown_sec=900)
    rig.service.notify(event(error="timeout while reading"))
    assert rig.service.notify(event(error="login rejected"))[0]["status"] == "sent"


def test_numbers_in_errors_do_not_defeat_dedupe(rig):
    webhook(rig, cooldown_sec=900)
    rig.service.notify(event(error="HTTP 503 after 12 retries at 10:01:22"))
    assert rig.service.notify(event(error="HTTP 503 after 14 retries at 10:05:49"))[0]["status"] == "suppressed"


def test_recovery_resets_failure_cooldown(rig):
    webhook(rig, cooldown_sec=900)
    assert rig.service.notify(event())[0]["status"] == "sent"
    assert rig.service.notify(event("recovered", "info", error=None))[0]["status"] == "sent"
    rig.clock["now"] += 30
    assert rig.service.notify(event())[0]["status"] == "sent"               # new failure after recovery is announced


def test_rate_limit_per_hour(rig):
    webhook(rig, rate_limit_per_hour=2, cooldown_sec=1)
    results = [rig.service.notify(event(error=msg))[0]["status"]
               for msg in ("alpha index failure", "beta login failure", "gamma disk failure")]
    assert results == ["sent", "sent", "rate_limited"]
    rig.clock["now"] += 3700
    assert rig.service.notify(event(error="delta network failure"))[0]["status"] == "sent"


def test_retry_with_backoff_then_success(rig):
    webhook(rig, retries=3)
    rig.fail_times = 2
    out = rig.service.notify(event())[0]
    assert out["status"] == "sent" and out["attempts"] == 3
    assert len(rig.sleeps) == 2 and rig.sleeps[1] > rig.sleeps[0]


def test_retry_exhausted_marks_failed_without_leaking_secrets(rig):
    webhook(rig, retries=1)
    rig.fail_times = 10
    out = rig.service.notify(event())[0]
    assert out["status"] == "failed" and out["attempts"] == 2
    row = dict(rig.db.query("SELECT * FROM notification_log ORDER BY id DESC LIMIT 1")[0])
    assert "zzz-secret" not in json.dumps(row) and "503" in row["detail"]
    # a failed delivery does not start a cooldown: the next attempt may try again
    rig.fail_times = 0
    assert rig.service.notify(event())[0]["status"] == "sent"


# ====================================================================== dry run / test API
def test_dry_run_builds_request_without_sending_and_masks_secrets(rig):
    br = rig.creds.create("bearer", "token", "bearer-token-456")["id"]
    ch = webhook(rig, config={"url": "https://hooks.example.com/lrh", "bearer_credential_id": br})
    res = rig.service.send_test(ch["id"], dry_run=True)
    assert res["dry_run"] is True and res["status"] == "dry_run" and rig.requests == []
    dump = json.dumps(res)
    assert "bearer-token-456" not in dump
    assert res["request"]["method"] == "POST" and res["request"]["body"]["type"] == "test"
    row = dict(rig.db.query("SELECT * FROM notification_log ORDER BY id DESC LIMIT 1")[0])
    assert row["status"] == "dry_run"


def test_dry_run_telegram_masks_token_in_url(rig):
    ch = telegram(rig)
    res = rig.service.send_test(ch["id"], dry_run=True)
    assert TOKEN not in json.dumps(res) and "bot" in res["request"]["url"] and rig.requests == []


def test_real_test_send_goes_to_receiver_and_ignores_cooldown(rig):
    ch = webhook(rig)
    assert rig.service.send_test(ch["id"], dry_run=False)["status"] == "sent"
    assert rig.service.send_test(ch["id"], dry_run=False)["status"] == "sent"
    assert len(rig.requests) == 2
    with pytest.raises(KeyError):
        rig.service.send_test("ch_missing")


# ====================================================================== integration with jobs
def test_job_failure_reaches_webhook(tmp_path, rig):
    from local_rag_hub.connectors.base import Context
    from local_rag_hub.embeddings import HashEmbedding
    from local_rag_hub.jobs import JobManager
    from local_rag_hub.logs import LogStore
    from local_rag_hub.pipeline import IndexPipeline
    from local_rag_hub.sources import SourceRepo
    from local_rag_hub.vectorstore import SqliteVectorBackend
    settings = Settings(data_dir=tmp_path / "data", allowed_roots=[tmp_path / "files"])
    repo = SourceRepo(rig.db, settings, rig.creds)
    ctx = Context(settings=settings, credentials=rig.creds, resolve_hosts=False)
    pipe = IndexPipeline(rig.db, settings, ctx, HashEmbedding(), SqliteVectorBackend(rig.db))
    jobs = JobManager(rig.db, settings, repo, pipe, LogStore(rig.db, settings), on_event=rig.service.notify, executor=None,
                      disk_free_fn=lambda p: 10 ** 12)
    (tmp_path / "files").mkdir()
    s = repo.create({"name": "s", "type": "local_folder", "endpoint": str(tmp_path / "files")})
    webhook(rig, triggers=["failed"])
    bad = repo.update(s["id"], {"endpoint": str(tmp_path / "elsewhere")})
    jobs.submit(bad["id"])
    assert len(rig.requests) == 1
    body = json.loads(rig.requests[0].content)
    assert body["type"] == "failed" and body["source"]["name"] == "s" and body["job_id"].startswith("job_")
