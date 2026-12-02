"""Background jobs: queue, per-source serialization, step events, cancel flag, failed-document retry, trigger events."""
import json
import shutil
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable, Dict, List, Optional

from .db import Database, jdump, jload
from .logs import LogStore
from .security import redact, redact_text

FINISHED = ("succeeded", "partial", "failed", "cancelled")


class JobHooks:
    """Pipeline observer that persists events/failures and exposes the cancel flag."""

    def __init__(self, db: Database, job_id: str, source_id: str, logs: LogStore, now=time.time,
                 options=None, stopping=None):
        self.db, self.job_id, self.source_id, self.logs, self.now = db, job_id, source_id, logs, now
        self.failed_locations = set()
        self.options = options or {}
        self.stopping = stopping

    def is_shutting_down(self):
        return bool(self.stopping and self.stopping.is_set())

    def emit(self, level, stage, message, location=None, data=None):
        msg = redact_text(str(message))
        self.db.execute("INSERT INTO job_events(job_id, ts, level, stage, message, location, data) VALUES(?,?,?,?,?,?,?)",
                        (self.job_id, self.now(), level, stage, msg, location, jdump(redact(data)) if data else None))
        if level in ("warning", "error"):
            self.logs.log(level, "job", msg, self.job_id)

    def record_failure(self, location, error):
        self.failed_locations.add(location)
        self.db.execute("INSERT INTO failed_documents(job_id, source_id, location, error, created_at) VALUES(?,?,?,?,?)",
                        (self.job_id, self.source_id, location, redact_text(str(error))[:2000], self.now()))

    def is_cancelled(self) -> bool:
        row = self.db.query_one("SELECT cancel_requested FROM jobs WHERE id=?", (self.job_id,))
        return bool(row and row["cancel_requested"])


def _default_disk_free(path) -> int:
    return shutil.disk_usage(path).free


class JobManager:
    def __init__(self, db: Database, settings, source_repo, pipeline, logs: LogStore, on_event: Optional[Callable] = None,
                 executor="thread", autostart: bool = True, disk_free_fn: Callable = _default_disk_free,
                 min_free_mb: Optional[int] = None, now=time.time):
        self.db, self.settings, self.repo, self.pipeline, self.logs = db, settings, source_repo, pipeline, logs
        self.on_event, self.autostart, self.disk_free_fn, self.now = on_event, autostart, disk_free_fn, now
        self.min_free_mb = settings.min_free_mb if min_free_mb is None else min_free_mb
        self._pool = ThreadPoolExecutor(max_workers=max(1, settings.job_workers)) if executor == "thread" else None
        self._futures: Dict[str, Future] = {}
        self._dispatch_lock = threading.RLock()
        self._dispatched_sources = {}
        self._stopping = threading.Event()
        self._locks: Dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # ------------------------------------------------------------------ submit / control
    def _lock_for(self, source_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(source_id, threading.Lock())

    def _create(self, source: dict, trigger: str, kind: str = "index", init: Optional[dict] = None) -> str:
        jid = "job_" + uuid.uuid4().hex[:12]
        self.db.execute("INSERT INTO jobs(id, source_id, kind, status, trigger, created_at, stats) VALUES(?,?,?,?,?,?,?)",
                        (jid, source["id"], kind, "queued", trigger, self.now(), jdump(init or {})))
        return jid

    def submit(self, source_id: Optional[str] = None, trigger: str = "manual", only_locations=None,
               kind: str = "index", retry_of: Optional[str] = None, options=None) -> List[dict]:
        if self._stopping.is_set():
            return []
        if source_id is None:
            sources = [s for s in self.repo.list() if s["enabled"]]
        else:
            s = self.repo.get(source_id)
            if s is None:
                raise KeyError(source_id)
            sources = [s]
        ids = []
        for s in sources:
            pause = self.db.query_one("SELECT revision FROM source_pauses WHERE source_id=?", (s["id"],))
            if pause and s["updated_at"] <= pause["revision"]:
                continue
            if pause:
                self.resume_source(s["id"])
            init = dict(options or {})
            if only_locations is not None:
                init["only_locations"] = sorted(only_locations)
            if retry_of:
                init["retry_of"] = retry_of
            with self._dispatch_lock:
                if trigger.startswith("schedule:") and (not s["enabled"] or self.db.query_one(
                        "SELECT 1 FROM jobs WHERE source_id=? AND status IN ('queued','running')", (s["id"],))):
                    continue
                if init.pop("full_reindex", False):
                    init["full_epoch"] = "full_" + uuid.uuid4().hex
                jid = self._create(s, trigger, kind, init)
            ids.append(jid)
            if self._pool is None and self.autostart:
                self.run_job(jid)
        self._dispatch()
        return [self.get(j) for j in ids]

    def resume_source(self, source_id):
        with self.db.transaction():
            self.db.execute("DELETE FROM source_pauses WHERE source_id=?", (source_id,))
            self.db.execute("UPDATE document_queue SET retry_at=0 WHERE source_id=? AND state='failed'", (source_id,))

    def recover(self):
        """Called only by the owner of the server instance lock."""
        with self.db.transaction():
            self.db.execute("UPDATE jobs SET status='cancelled',finished_at=? WHERE status='running' AND cancel_requested=1",
                            (self.now(),))
            self.db.execute("UPDATE jobs SET status='queued',started_at=NULL WHERE status='running'")
        self._dispatch()

    def _dispatch(self):
        if self._pool is None:
            return
        with self._dispatch_lock:
            if self._stopping.is_set() or not self.autostart:
                return
            available = self.settings.job_workers - len(self._futures)
            if not available:
                return
            active = set(self._dispatched_sources.values())
            rows = self.db.query("SELECT id,source_id FROM jobs WHERE status='queued' ORDER BY "
                                 "CASE trigger WHEN 'manual' THEN 0 WHEN 'retry' THEN 1 ELSE 2 END, created_at,rowid")
            for row in rows:
                sid, job_id = row["source_id"], row["id"]
                if sid in active:
                    continue
                future = self._pool.submit(self.run_job, job_id)
                self._futures[job_id] = future
                self._dispatched_sources[job_id] = sid
                active.add(sid)
                future.add_done_callback(lambda _, jid=job_id: self._finished(jid))
                available -= 1
                if not available:
                    break

    def _finished(self, job_id):
        with self._dispatch_lock:
            self._futures.pop(job_id, None)
            self._dispatched_sources.pop(job_id, None)
            self._dispatch()

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job["status"] in FINISHED:
            return False
        if job["status"] == "queued":
            self.db.execute("UPDATE jobs SET status='cancelled', finished_at=?, cancel_requested=1 WHERE id=? AND status='queued'",
                            (self.now(), job_id))
            return self.get(job_id)["status"] == "cancelled"
        self.db.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
        return True

    def wait(self, job_id: str, timeout: float = 60.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            job = self.get(job_id)
            if self._pool is None or not job or job["status"] in FINISHED:
                return job
            if time.monotonic() >= deadline:
                raise TimeoutError("job has not reached a terminal state")
            time.sleep(0.05)

    def begin_shutdown(self):
        with self._dispatch_lock:
            self._stopping.set()

    def shutdown(self) -> None:
        self.begin_shutdown()
        if self._pool is not None:
            self._pool.shutdown(wait=True)

    # ------------------------------------------------------------------ queries
    @staticmethod
    def _job(row) -> dict:
        return {"id": row["id"], "source_id": row["source_id"], "kind": row["kind"], "status": row["status"],
                "trigger": row["trigger"], "created_at": row["created_at"], "started_at": row["started_at"],
                "finished_at": row["finished_at"], "stats": jload(row["stats"], {}), "error": row["error"],
                "cancel_requested": bool(row["cancel_requested"])}

    def get(self, job_id: str) -> Optional[dict]:
        row = self.db.query_one("SELECT * FROM jobs WHERE id=?", (job_id,))
        return self._job(row) if row else None

    def list(self, status: Optional[str] = None, source_id: Optional[str] = None, limit: int = 100) -> List[dict]:
        where, params = ["1=1"], []
        if status:
            where.append("status=?")
            params.append(status)
        if source_id:
            where.append("source_id=?")
            params.append(source_id)
        rows = self.db.query("SELECT * FROM jobs WHERE %s ORDER BY created_at DESC, rowid DESC LIMIT ?" % " AND ".join(where),
                             params + [max(1, min(limit, 1000))])
        return [self._job(r) for r in rows]

    def events(self, job_id: str, since_id: int = 0, level: Optional[str] = None, stage: Optional[str] = None,
               limit: int = 500) -> List[dict]:
        where, params = ["job_id=?", "id>?"], [job_id, since_id]
        if level:
            where.append("level=?")
            params.append(level)
        if stage:
            where.append("stage=?")
            params.append(stage)
        rows = self.db.query("SELECT * FROM job_events WHERE %s ORDER BY id LIMIT ?" % " AND ".join(where),
                             params + [max(1, min(limit, 5000))])
        return [{"id": r["id"], "job_id": r["job_id"], "ts": r["ts"], "level": r["level"], "stage": r["stage"],
                 "message": r["message"], "location": r["location"], "data": jload(r["data"], None)} for r in rows]

    def failed_documents(self, job_id: str) -> List[dict]:
        return [dict(r) for r in self.db.query("SELECT * FROM failed_documents WHERE job_id=? ORDER BY id", (job_id,))]

    def retry_failed(self, job_id: str) -> List[dict]:
        job = self.get(job_id)
        if job is None:
            raise KeyError(job_id)
        rows = self.db.query("SELECT location FROM failed_documents WHERE job_id=? AND resolved=0", (job_id,))
        locations = sorted({r["location"] for r in rows})
        if not locations:
            return []
        return self.submit(job["source_id"], trigger="retry", only_locations=set(locations), retry_of=job_id)

    # ------------------------------------------------------------------ execution
    def _emit_event(self, etype: str, severity: str, source: dict, job_id: str, summary: str, stats=None, error=None):
        if not self.on_event:
            return
        event = {"type": etype, "severity": severity, "source_id": source["id"], "source_name": source["name"],
                 "source_type": source.get("type"), "job_id": job_id, "summary": summary,
                 "stats": {k: v for k, v in (stats or {}).items() if isinstance(v, (int, float)) and not isinstance(v, bool)},
                 "error": redact_text(error)[:300] if error else None}
        try:
            self.on_event(event)
        except Exception as e:                                   # a broken notifier must never break indexing
            self.logs.log("error", "notify", "event handler failed: %s" % type(e).__name__, job_id)

    def run_job(self, job_id: str) -> None:
        job = self.get(job_id)
        if self._stopping.is_set() or job is None or job["status"] != "queued":
            return
        source = self.repo.get(job["source_id"])
        if source is None:
            self.db.execute("UPDATE jobs SET status='failed', finished_at=?, error='source no longer exists' WHERE id=?",
                            (self.now(), job_id))
            return
        with self._lock_for(source["id"]):
            job = self.get(job_id)
            if job["status"] != "queued":                         # cancelled while waiting for the source lock
                return
            if self.db.query_one("SELECT 1 FROM source_pauses WHERE source_id=? AND revision>=?",
                                 (source["id"], source["updated_at"])):
                self.db.execute("UPDATE jobs SET status='cancelled', finished_at=?, error='source authentication paused' WHERE id=?",
                                (self.now(), job_id))
                return
            if not self.db.execute("UPDATE jobs SET status='running', started_at=? WHERE id=? AND status='queued'",
                                   (self.now(), job_id)).rowcount:
                return
            init = job["stats"]
            hooks = JobHooks(self.db, job_id, source["id"], self.logs, self.now, init, self._stopping)
            only = set(init["only_locations"]) if init.get("only_locations") is not None else None
            previous_status = source.get("last_status")

            try:
                free = self.disk_free_fn(self.settings.data_dir)
                if free < self.min_free_mb * 1024 * 1024:
                    hooks.emit("warning", "disk", "free disk space is low: %d MB" % (free // 1048576))
                    self._emit_event("disk_low", "warning", source, job_id,
                                     "free disk space %d MB is below %d MB" % (free // 1048576, self.min_free_mb))
            except OSError:
                pass

            try:
                stats = self.pipeline.index_source(source, hooks, only_locations=only)
            except Exception as e:
                stats = {"status": "failed", "error": type(e).__name__, "discovered": 0, "new": 0,
                         "updated": 0, "unchanged": 0, "deleted": 0, "failed": 0, "chunks": 0}
                hooks.emit("error", "index", redact_text(stats["error"]))
            status = stats.get("status", "failed")
            error = redact_text(stats["error"]) if stats.get("error") else None
            if status == "interrupted":
                self.db.execute("UPDATE jobs SET status='queued',started_at=NULL WHERE id=?", (job_id,))
                return
            merged = dict(init)
            merged.update({k: v for k, v in stats.items() if k not in ("status", "error")})
            self.db.execute("UPDATE jobs SET status=?, finished_at=?, stats=?, error=? WHERE id=?",
                            (status, self.now(), jdump(merged), error, job_id))
            self.db.execute("UPDATE sources SET last_job_id=?, last_status=? WHERE id=?", (job_id, status, source["id"]))
            self._resolve_failures(job, init, hooks, status)

            if status == "cancelled":
                return
            if stats.get("verification_failed"):
                self._emit_event("verification_failed", "warning", source, job_id,
                                 "%d document(s) failed source verification" % stats["verification_failed"], stats)
            if stats.get("auth_expired"):
                self._emit_event("auth_expired", "error", source, job_id, "credentials or login expired", stats, error)
            if status in ("succeeded", "partial") and (stats.get("new", 0) + stats.get("updated", 0) + stats.get("deleted", 0)) > 0:
                self._emit_event("source_changed", "info", source, job_id,
                                 "%d new, %d updated, %d deleted" % (stats.get("new", 0), stats.get("updated", 0),
                                                                     stats.get("deleted", 0)), stats)
            if status == "succeeded" and previous_status == "failed":
                self._emit_event("recovered", "info", source, job_id, "source works again after a failed run", stats)
            severity = {"succeeded": "info", "partial": "warning", "failed": "error"}[status]
            self._emit_event(status, severity, source, job_id,
                             "job %s: %d new, %d updated, %d failed" % (status, stats.get("new", 0), stats.get("updated", 0),
                                                                        stats.get("failed", 0)), stats, error)

    def _resolve_failures(self, job: dict, init: dict, hooks: JobHooks, status: str) -> None:
        """Mark failed documents resolved when a retry (or a fully clean run) processed them without failure."""
        if status == "cancelled":
            return
        if init.get("retry_of"):
            for loc in init.get("only_locations", []):
                if loc not in hooks.failed_locations:
                    self.db.execute("UPDATE failed_documents SET resolved=1 WHERE job_id=? AND location=?",
                                    (init["retry_of"], loc))
