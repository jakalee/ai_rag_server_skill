"""SQLite access: one shared connection guarded by a lock (WAL), plus the schema."""
import contextlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence

SCHEMA_VERSION = "1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS collections (name TEXT PRIMARY KEY, description TEXT DEFAULT '', created_at REAL);
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, type TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    collection TEXT NOT NULL, endpoint TEXT DEFAULT '', credential_id TEXT, include TEXT DEFAULT '[]',
    exclude TEXT DEFAULT '[]', file_types TEXT DEFAULT '[]', schedule TEXT, provenance TEXT DEFAULT '{}',
    config TEXT DEFAULT '{}', created_at REAL, updated_at REAL, last_job_id TEXT, last_status TEXT);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, location TEXT NOT NULL, title TEXT,
    content_hash TEXT, size INTEGER, modified_at REAL, collected_at REAL, status TEXT NOT NULL DEFAULT 'active',
    verification_status TEXT, trust_level TEXT, duplicate_of INTEGER, meta TEXT DEFAULT '{}',
    UNIQUE(source_id, location));
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, document_id INTEGER NOT NULL, source_id TEXT NOT NULL,
    collection TEXT NOT NULL, ord INTEGER, text TEXT NOT NULL, title TEXT, page_section TEXT,
    original_location TEXT, collected_at REAL, modified_at REAL, content_hash TEXT, trust_level TEXT,
    verification_status TEXT, embedding BLOB);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, title, tokenize='trigram');
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, source_id TEXT, kind TEXT, status TEXT, trigger TEXT, created_at REAL, started_at REAL,
    finished_at REAL, stats TEXT DEFAULT '{}', error TEXT, cancel_requested INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, ts REAL, level TEXT, stage TEXT, message TEXT,
    location TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS failed_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, source_id TEXT, location TEXT, error TEXT,
    retry_count INTEGER DEFAULT 0, resolved INTEGER DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY, name TEXT, source_id TEXT, kind TEXT, expr TEXT, enabled INTEGER DEFAULT 1,
    last_run REAL, next_run REAL, managed_by TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS channels (
    id TEXT PRIMARY KEY, name TEXT UNIQUE, type TEXT, enabled INTEGER DEFAULT 1, config TEXT DEFAULT '{}',
    credential_id TEXT, triggers TEXT DEFAULT '[]', min_severity TEXT DEFAULT 'info', cooldown_sec INTEGER DEFAULT 900,
    rate_limit_per_hour INTEGER DEFAULT 30, retries INTEGER DEFAULT 2, created_at REAL);
CREATE TABLE IF NOT EXISTS notification_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id TEXT, ts REAL, event TEXT, severity TEXT, dedupe_key TEXT,
    status TEXT, attempts INTEGER DEFAULT 0, suppressed INTEGER DEFAULT 0, detail TEXT);
CREATE TABLE IF NOT EXISTS notification_state (source_id TEXT PRIMARY KEY, last_status TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, level TEXT, component TEXT, job_id TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS credentials_ref (id TEXT PRIMARY KEY, label TEXT, kind TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS api_keys (id TEXT PRIMARY KEY, name TEXT, scope TEXT, hash TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS document_queue (
    source_id TEXT NOT NULL, location TEXT NOT NULL, revision TEXT NOT NULL, state TEXT NOT NULL,
    priority INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
    last_error TEXT, updated_at REAL NOT NULL, PRIMARY KEY(source_id, location));
CREATE TABLE IF NOT EXISTS deletion_candidates (
    document_id INTEGER PRIMARY KEY, source_id TEXT NOT NULL, missing_since REAL NOT NULL,
    retained INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS source_pauses (source_id TEXT PRIMARY KEY, revision REAL NOT NULL);
CREATE TABLE IF NOT EXISTS connector_inventory (
    source_id TEXT NOT NULL, kind TEXT NOT NULL, item TEXT NOT NULL, metadata TEXT NOT NULL,
    PRIMARY KEY(source_id,kind,item));
CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source_id);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(document_id);
CREATE INDEX IF NOT EXISTS idx_docs_source ON documents(source_id);
CREATE INDEX IF NOT EXISTS idx_events_job ON job_events(job_id);
CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs(ts);
CREATE INDEX IF NOT EXISTS idx_failed_job ON failed_documents(job_id);
"""


class Database:
    def __init__(self, path):
        self.path = Path(path) if str(path) != ":memory:" else path
        if isinstance(self.path, Path):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._lock:
            self._conn.executescript(SCHEMA)
            for table, column, definition in (("chunks", "vector_id", "TEXT"),
                                               ("schedules", "options", "TEXT NOT NULL DEFAULT '{}'")):
                if column not in {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")}:
                    try:
                        self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column name" not in str(exc):
                            raise
            self._conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('schema_version', ?)", (SCHEMA_VERSION,))
            self._conn.execute("INSERT OR IGNORE INTO collections(name, description, created_at) VALUES('default', '', ?)",
                               (time.time(),))

    def close(self):
        with self._lock:
            self._conn.close()

    def executescript(self, sql):
        with self._lock:
            self._conn.executescript(sql)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        with self._lock:
            self._conn.executemany(sql, rows)

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> Optional[sqlite3.Row]:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    @contextlib.contextmanager
    def read_lock(self):
        with self._lock:
            yield

    @contextlib.contextmanager
    def transaction(self):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise


def jdump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def jload(text, default=None):
    if text in (None, ""):
        return default
    try:
        return json.loads(text)
    except ValueError:
        return default
