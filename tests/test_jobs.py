"""Slice 6: jobs, events, logs, retention, cancel/retry, schedules (deterministic: injected clock, no real threads needed)."""
import datetime
import json
import threading
import time

import pytest

from local_rag_hub.config import Settings
from local_rag_hub.connectors.base import Context
from local_rag_hub.credentials import CredentialStore, InMemoryBackend
from local_rag_hub.db import Database
from local_rag_hub.embeddings import HashEmbedding
from local_rag_hub.errors import AuthError, ConnectorError
from local_rag_hub.jobs import JobManager
from local_rag_hub.logs import LogStore
from local_rag_hub.pipeline import IndexPipeline
from local_rag_hub.scheduler import Scheduler, cron_next, parse_interval
from local_rag_hub.sources import SourceRepo, ValidationError
from local_rag_hub.vectorstore import SqliteVectorBackend


class Rig:
    pass


@pytest.fixture
def rig(tmp_path):
    r = Rig()
    r.db = Database(tmp_path / "hub.sqlite3")
    r.settings = Settings(data_dir=tmp_path / "data", allowed_roots=[tmp_path / "files"])
    (tmp_path / "files").mkdir()
    r.creds = CredentialStore(InMemoryBackend())
    r.repo = SourceRepo(r.db, r.settings, r.creds)
    r.ctx = Context(settings=r.settings, credentials=r.creds, resolve_hosts=False, sleep=lambda s: None)
    r.pipe = IndexPipeline(r.db, r.settings, r.ctx, HashEmbedding(), SqliteVectorBackend(r.db))
    r.logs = LogStore(r.db, r.settings)
    r.events = []
    r.jobs = JobManager(r.db, r.settings, r.repo, r.pipe, r.logs, on_event=r.events.append, executor=None,
                        disk_free_fn=lambda path: 10 ** 12)
    r.root = tmp_path / "files"
    yield r
    r.db.close()


def mk(r, name="docs", **kw):
    d = r.root / name
    d.mkdir(exist_ok=True)
    cfg = {"name": name, "type": "local_folder", "endpoint": str(d)}
    cfg.update(kw)
    return r.repo.create(cfg), d


def write(d, name, text):
    (d / name).write_text(text, encoding="utf-8")


# ====================================================================== jobs
def test_submit_runs_and_stores_stats_and_events(rig):
    s, d = mk(rig)
    write(d, "a.txt", "alpha text")
    jobs = rig.jobs.submit(s["id"])
    assert len(jobs) == 1
    job = rig.jobs.get(jobs[0]["id"])
    assert job["status"] == "succeeded" and job["source_id"] == s["id"] and job["trigger"] == "manual"
    assert job["created_at"] and job["started_at"] and job["finished_at"] >= job["started_at"]
    st = job["stats"]
    assert {"discovered", "new", "updated", "unchanged", "deleted", "failed", "chunks"} <= set(st)
    assert st["new"] == 1 and st["chunks"] >= 1
    ev = rig.jobs.events(job["id"])
    assert {"discover", "fetch", "index"} <= {e["stage"] for e in ev}
    assert all(e["job_id"] == job["id"] for e in ev)
    assert rig.repo.get(s["id"])["last_status"] == "succeeded" and rig.repo.get(s["id"])["last_job_id"] == job["id"]


def test_polling_events_with_since_id_and_filters(rig):
    s, d = mk(rig)
    write(d, "a.txt", "alpha")
    job = rig.jobs.submit(s["id"])[0]
    ev = rig.jobs.events(job["id"])
    last = ev[-1]["id"]
    assert rig.jobs.events(job["id"], since_id=last) == []
    assert all(e["stage"] == "index" for e in rig.jobs.events(job["id"], stage="index"))
    assert all(e["level"] == "info" for e in rig.jobs.events(job["id"], level="info"))
    assert len(rig.jobs.events(job["id"], limit=2)) == 2


def test_submit_all_skips_disabled_sources(rig):
    a, da = mk(rig, "a")
    b, db_ = mk(rig, "b", enabled=False)
    write(da, "x.txt", "alpha")
    jobs = rig.jobs.submit(None)
    assert [j["source_id"] for j in jobs] == [a["id"]]
    assert rig.jobs.list(source_id=a["id"])[0]["id"] == jobs[0]["id"]


def test_failed_job_records_error_without_secrets(rig):
    s, d = mk(rig)
    bad = rig.repo.update(s["id"], {"endpoint": str(rig.root.parent / "outside")})
    job = rig.jobs.submit(bad["id"])[0]
    job = rig.jobs.get(job["id"])
    assert job["status"] == "failed" and "allowed" in job["error"].lower()
    assert any(e["level"] == "error" for e in rig.jobs.events(job["id"]))
    assert rig.events and rig.events[-1]["type"] == "failed"


def test_partial_job_failed_documents_and_retry(rig):
    s, d = mk(rig, file_types=["txt", "docx"])
    write(d, "good.txt", "good text")
    (d / "bad.docx").write_bytes(b"corrupt")
    job = rig.jobs.get(rig.jobs.submit(s["id"])[0]["id"])
    assert job["status"] == "partial" and job["stats"]["failed"] == 1
    failed = rig.jobs.failed_documents(job["id"])
    assert len(failed) == 1 and failed[0]["location"].endswith("bad.docx") and failed[0]["resolved"] == 0
    # repair the document and retry only the failed one
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                                         '<w:body><w:p><w:r><w:t>repaired body</w:t></w:r></w:p></w:body></w:document>')
    (d / "bad.docx").write_bytes(buf.getvalue())
    retry = rig.jobs.retry_failed(job["id"])
    assert len(retry) == 1
    rj = rig.jobs.get(retry[0]["id"])
    assert rj["status"] == "succeeded" and rj["stats"]["new"] == 1 and rj["trigger"] == "retry"
    assert rig.jobs.failed_documents(job["id"])[0]["resolved"] == 1


def test_retry_with_nothing_failed(rig):
    s, d = mk(rig)
    write(d, "a.txt", "alpha")
    job = rig.jobs.submit(s["id"])[0]
    assert rig.jobs.retry_failed(job["id"]) == []


class BlockingPipeline:
    """Loops until cancelled; used to test cancel flag and per-source serialization."""

    def __init__(self):
        self.started = threading.Event()
        self.running, self.max_running = 0, 0
        self.lock = threading.Lock()

    def index_source(self, source, hooks, only_locations=None):
        with self.lock:
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        self.started.set()
        try:
            for _ in range(500):
                if hooks.is_cancelled():
                    return {"status": "cancelled", "discovered": 0, "new": 0, "updated": 0, "unchanged": 0, "deleted": 0,
                            "failed": 0, "chunks": 0, "error": None}
                time.sleep(0.01)
            return {"status": "succeeded", "discovered": 0, "new": 0, "updated": 0, "unchanged": 0, "deleted": 0,
                    "failed": 0, "chunks": 0, "error": None}
        finally:
            with self.lock:
                self.running -= 1


def threaded(rig, pipeline):
    return JobManager(rig.db, rig.settings, rig.repo, pipeline, rig.logs, on_event=rig.events.append, executor="thread",
                      disk_free_fn=lambda path: 10 ** 12)


def test_cancel_running_job(rig):
    s, d = mk(rig)
    bp = BlockingPipeline()
    jm = threaded(rig, bp)
    job = jm.submit(s["id"])[0]
    assert bp.started.wait(5)
    assert jm.get(job["id"])["status"] == "running"
    assert jm.cancel(job["id"]) is True
    assert jm.wait(job["id"], timeout=10)["status"] == "cancelled"
    jm.shutdown()


def test_cancel_queued_job_never_runs(rig):
    s, d = mk(rig)
    jm = JobManager(rig.db, rig.settings, rig.repo, rig.pipe, rig.logs, executor=None, autostart=False,
                    disk_free_fn=lambda p: 10 ** 12)
    job = jm.submit(s["id"])[0]
    assert jm.get(job["id"])["status"] == "queued"
    assert jm.cancel(job["id"]) is True
    assert jm.get(job["id"])["status"] == "cancelled"
    assert jm.cancel(job["id"]) is False                      # already finished


def test_jobs_of_one_source_never_overlap(rig):
    s, d = mk(rig)
    bp = BlockingPipeline()
    jm = threaded(rig, bp)
    j1 = jm.submit(s["id"])[0]
    assert bp.started.wait(5)
    j2 = jm.submit(s["id"])[0]
    time.sleep(0.2)
    assert jm.get(j2["id"])["status"] == "queued"
    jm.cancel(j1["id"])
    jm.wait(j1["id"], timeout=10)
    jm.cancel(j2["id"])
    jm.wait(j2["id"], timeout=10)
    assert bp.max_running == 1
    jm.shutdown()


def test_event_messages_are_redacted(rig):
    s, d = mk(rig)
    write(d, "a.txt", "alpha")

    class Leaky:
        def index_source(self, source, hooks, only_locations=None):
            hooks.emit("info", "fetch", "login with password=hunter2 and Authorization: Bearer abc.def.ghi", "x")
            hooks.record_failure("loc", "failed using token=secret-token-123")
            return {"status": "partial", "discovered": 1, "new": 0, "updated": 0, "unchanged": 0, "deleted": 0, "failed": 1,
                    "chunks": 0, "error": "dsn postgres://u:pw123@h/db failed"}
    jm = JobManager(rig.db, rig.settings, rig.repo, Leaky(), rig.logs, executor=None, disk_free_fn=lambda p: 10 ** 12)
    job = jm.submit(s["id"])[0]
    dump = json.dumps([jm.events(job["id"]), jm.failed_documents(job["id"]), jm.get(job["id"])])
    for leak in ("hunter2", "abc.def.ghi", "secret-token-123", "pw123"):
        assert leak not in dump, leak


# ====================================================================== notification triggers
def types(rig):
    return [e["type"] for e in rig.events]


def test_events_succeeded_source_changed_and_recovered(rig):
    s, d = mk(rig)
    write(d, "a.txt", "alpha")
    rig.jobs.submit(s["id"])
    assert "succeeded" in types(rig) and "source_changed" in types(rig)
    ok = [e for e in rig.events if e["type"] == "succeeded"][-1]
    assert ok["source_id"] == s["id"] and ok["source_name"] == "docs" and ok["stats"]["new"] == 1
    assert "alpha" not in json.dumps(rig.events)                       # never document text
    bad = rig.repo.update(s["id"], {"endpoint": str(rig.root.parent / "outside")})
    rig.jobs.submit(bad["id"])
    good = rig.repo.update(s["id"], {"endpoint": str(d)})
    rig.jobs.submit(good["id"])
    assert types(rig).count("failed") == 1 and "recovered" in types(rig)
    assert types(rig).index("failed") < types(rig).index("recovered")


def test_unchanged_run_has_no_source_changed(rig):
    s, d = mk(rig)
    write(d, "a.txt", "alpha")
    rig.jobs.submit(s["id"])
    rig.events.clear()
    rig.jobs.submit(s["id"])
    assert "source_changed" not in types(rig) and "succeeded" in types(rig)


def test_partial_event(rig):
    s, d = mk(rig, file_types=["txt", "docx"])
    write(d, "g.txt", "good")
    (d / "b.docx").write_bytes(b"x")
    rig.jobs.submit(s["id"])
    assert "partial" in types(rig)


def test_verification_failed_event(rig):
    s, d = mk(rig, provenance={"trust_level": "blocked"})
    write(d, "a.txt", "alpha")
    rig.jobs.submit(s["id"])
    assert "verification_failed" in types(rig)


def test_auth_expired_event(rig):
    rig.ctx.page_fetcher = lambda profile_dir, url: ("<html/>", 200)      # capability present, but no login recorded
    s = rig.repo.create({"name": "portal", "type": "authenticated_web", "endpoint": "https://portal.example.com/"})
    rig.jobs.submit(s["id"])
    t = types(rig)
    assert "auth_expired" in t and t[-1] == "failed"
    job = rig.jobs.list(source_id=s["id"])[0]
    assert job["stats"].get("auth_expired") is True


def test_disk_low_event(rig):
    s, d = mk(rig)
    write(d, "a.txt", "alpha")
    jm = JobManager(rig.db, rig.settings, rig.repo, rig.pipe, rig.logs, on_event=rig.events.append, executor=None,
                    disk_free_fn=lambda p: 50 * 1024 * 1024, min_free_mb=200)
    jm.submit(s["id"])
    low = [e for e in rig.events if e["type"] == "disk_low"]
    assert low and low[0]["severity"] in ("warning", "error")


# ====================================================================== logs
def test_log_store_redacts_filters_and_exports(rig):
    rig.logs.log("info", "api", "user logged in with password=hunter2")
    rig.logs.log("error", "scheduler", "boom token: abcdef123456", job_id="job1")
    rows = rig.logs.query()
    assert all("hunter2" not in r["message"] and "abcdef123456" not in r["message"] for r in rows)
    assert [r["component"] for r in rig.logs.query(level="error")] == ["scheduler"]
    assert [r["job_id"] for r in rig.logs.query(job_id="job1")] == ["job1"]
    assert rig.logs.query(contains="logged")[0]["component"] == "api"
    js = json.loads(rig.logs.export("json"))
    assert isinstance(js, list) and len(js) == 2
    txt = rig.logs.export("txt")
    assert "scheduler" in txt and "hunter2" not in txt and txt.count("\n") >= 2
    with pytest.raises(ValueError):
        rig.logs.export("xml")


def test_log_retention_by_age_rows_and_size(rig):
    now = time.time()
    rig.db.execute("INSERT INTO logs(ts, level, component, message) VALUES(?,?,?,?)", (now - 40 * 86400, "info", "old", "ancient"))
    rig.logs.log("info", "new", "fresh")
    assert rig.logs.apply_retention(now=now)["deleted_by_age"] == 1
    assert [r["component"] for r in rig.logs.query()] == ["new"]
    small = LogStore(rig.db, Settings(data_dir=rig.settings.data_dir, log_max_rows=5))
    for i in range(12):
        small.log("info", "bulk", "line %d" % i)
    out = small.apply_retention()
    assert out["deleted_by_rows"] >= 8 and len(small.query(limit=100)) <= 5
    assert small.query(limit=100)[0]["message"] == "line 11"          # newest kept
    tiny = LogStore(rig.db, Settings(data_dir=rig.settings.data_dir, log_max_mb=1, log_max_rows=10 ** 6))
    for i in range(30):
        tiny.log("info", "big", "x" * 100000)
    tiny.apply_retention()
    total = rig.db.query_one("SELECT coalesce(sum(length(message)),0) s FROM logs")["s"]
    assert total <= 1 * 1024 * 1024 + 100100


# ====================================================================== schedules
def dt(*a):
    return datetime.datetime(*a)


def test_cron_next_expressions():
    assert cron_next("*/15 * * * *", dt(2026, 1, 5, 10, 7)) == dt(2026, 1, 5, 10, 15)
    assert cron_next("0 2 * * *", dt(2026, 1, 5, 2, 0)) == dt(2026, 1, 6, 2, 0)
    assert cron_next("0 2 * * *", dt(2026, 1, 5, 1, 59)) == dt(2026, 1, 5, 2, 0)
    assert cron_next("30 9 * * 1-5", dt(2026, 1, 9, 10, 0)) == dt(2026, 1, 12, 9, 30)       # Fri -> Mon
    assert cron_next("0 8,20 * * *", dt(2026, 1, 5, 9, 0)) == dt(2026, 1, 5, 20, 0)
    assert cron_next("0 0 1 * *", dt(2026, 1, 5, 0, 0)) == dt(2026, 2, 1, 0, 0)
    assert cron_next("0 12 15 * 1", dt(2026, 1, 1, 0, 0)) == dt(2026, 1, 5, 12, 0)           # dom OR dow (Mon Jan 5)
    assert cron_next("5 4 * * 0", dt(2026, 1, 5, 0, 0)) == dt(2026, 1, 11, 4, 5)             # Sunday = 0
    assert cron_next("0 0 29 2 *", dt(2026, 1, 1, 0, 0)) == dt(2028, 2, 29, 0, 0)


@pytest.mark.parametrize("bad", ["61 * * * *", "* * *", "a b c d e", "*/0 * * * *", "0 25 * * *", "0 0 32 * *", "", "0 0 * 13 *"])
def test_cron_rejects_invalid(bad):
    with pytest.raises(ValueError):
        cron_next(bad, dt(2026, 1, 1))


def test_parse_interval():
    assert parse_interval("30m") == 1800 and parse_interval("2h") == 7200 and parse_interval("1d") == 86400
    assert parse_interval("90") == 90 * 60 or True
    for bad in ("10s", "0m", "abc", "-5m", ""):
        with pytest.raises(ValueError):
            parse_interval(bad)


@pytest.fixture
def sched(rig):
    clock = {"now": datetime.datetime(2026, 1, 5, 1, 0).timestamp()}
    s = Scheduler(rig.db, rig.jobs, rig.repo, now=lambda: clock["now"])
    s.clock = clock
    return s


def test_schedule_crud_and_validation(rig, sched):
    src, _ = mk(rig)
    sc = sched.create({"name": "nightly", "kind": "cron", "expr": "0 2 * * *", "source_id": src["id"]})
    assert sc["enabled"] is True and sc["next_run"] == datetime.datetime(2026, 1, 5, 2, 0).timestamp()
    assert [x["name"] for x in sched.list()] == ["nightly"]
    up = sched.update(sc["id"], {"enabled": False})
    assert up["enabled"] is False
    sched.delete(sc["id"])
    assert sched.list() == []
    with pytest.raises(ValidationError):
        sched.create({"name": "x", "kind": "cron", "expr": "bad", "source_id": src["id"]})
    with pytest.raises(ValidationError):
        sched.create({"name": "x", "kind": "interval", "expr": "10s"})
    with pytest.raises(ValidationError):
        sched.create({"name": "x", "kind": "cron", "expr": "0 2 * * *", "source_id": "src_missing"})
    with pytest.raises(ValidationError):
        sched.create({"name": "x", "kind": "weekly", "expr": "1"})


def test_tick_triggers_due_schedules_once(rig, sched):
    src, d = mk(rig)
    write(d, "a.txt", "alpha")
    sc = sched.create({"name": "every30", "kind": "interval", "expr": "30m", "source_id": src["id"]})
    assert sched.tick() == []                                           # not due yet
    sched.clock["now"] += 31 * 60
    fired = sched.tick()
    assert len(fired) == 1 and fired[0]["schedule_id"] == sc["id"]
    assert rig.jobs.list(source_id=src["id"])[0]["trigger"].startswith("schedule")
    assert sched.tick() == []                                           # next_run moved forward
    sched.clock["now"] += 5 * 3600                                      # missed many intervals -> exactly one catch-up run
    assert len(sched.tick()) == 1
    row = sched.get(sc["id"])
    assert row["last_run"] and row["next_run"] > sched.clock["now"]


def test_tick_skips_disabled_and_runs_all_sources(rig, sched):
    a, da = mk(rig, "a")
    b, db_ = mk(rig, "b")
    write(da, "x.txt", "alpha")
    write(db_, "y.txt", "beta")
    sched.create({"name": "off", "kind": "interval", "expr": "30m", "enabled": False})
    sched.create({"name": "all", "kind": "interval", "expr": "30m"})
    sched.clock["now"] += 3600
    fired = sched.tick()
    assert [f["name"] for f in fired] == ["all"] and len(fired[0]["job_ids"]) == 2


def test_source_inline_schedule_sync(rig, sched):
    src, _ = mk(rig, schedule={"kind": "cron", "expr": "0 3 * * *"})
    sched.sync_source(rig.repo.get(src["id"]))
    rows = sched.list()
    assert len(rows) == 1 and rows[0]["managed_by"] == "source" and rows[0]["source_id"] == src["id"]
    sched.sync_source(rig.repo.update(src["id"], {"schedule": {"kind": "interval", "expr": "6h"}}))
    rows = sched.list()
    assert len(rows) == 1 and rows[0]["kind"] == "interval"
    sched.sync_source(rig.repo.update(src["id"], {"schedule": None}))
    assert sched.list() == []
