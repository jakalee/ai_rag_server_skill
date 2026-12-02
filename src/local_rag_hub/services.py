"""Wiring: builds every service of the hub from Settings. Tests and the server use the same factory."""
import importlib.util
import shutil
import sys
import time
from collections import Counter
from typing import Callable, List, Optional

from . import parsers
from .admin import AdminAuth
from .config import Settings
from .connectors import get_connector
from .connectors.base import Context
from .credentials import CredentialError, CredentialStore, DPAPIBackend, InMemoryBackend
from .db import Database
from .embeddings import get_embedding
from .jobs import JobManager
from .logs import LogStore
from .notifications import ChannelRepo, NotificationService
from .pipeline import IndexPipeline
from .scheduler import Scheduler
from .search import SearchService
from .security import ApiKeyManager
from .sources import CollectionRepo, SourceRepo
from .vectorstore import get_vector_backend
from .verification import SCOPE, evaluate


def _have(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


class PersistentApiKeys(ApiKeyManager):
    """ApiKeyManager whose hashes live in the api_keys table (plain keys are never stored)."""

    def __init__(self, db: Database):
        self.db = db
        super().__init__([dict(r) for r in db.query("SELECT id, name, scope, hash, created_at FROM api_keys")])

    def create(self, name: str, scope: str):
        key_id, key = super().create(name, scope)
        rec = self._records[key_id]
        self.db.execute("INSERT INTO api_keys(id, name, scope, hash, created_at) VALUES(?,?,?,?,?)",
                        (key_id, rec["name"], rec["scope"], rec["hash"], rec["created_at"]))
        return key_id, key

    def revoke(self, key_id: str) -> bool:
        ok = super().revoke(key_id)
        self.db.execute("DELETE FROM api_keys WHERE id=?", (key_id,))
        return ok


def make_credential_backend(settings: Settings, name: Optional[str] = None):
    name = name or ("dpapi" if sys.platform == "win32" else "memory")
    if name == "dpapi":
        return DPAPIBackend(settings.credentials_path)
    if name == "memory":
        return InMemoryBackend()
    raise ValueError("unknown credential backend %r" % name)


class Hub:
    """Plain container so API, CLI, MCP and tests share one object graph."""

    def close(self) -> None:
        try:
            self.scheduler.stop()
            self.jobs.shutdown()
        finally:
            self.db.close()

    # ---- credentials (metadata mirrored in credentials_ref; values only in the store)
    def create_credential(self, label: str, kind: str, value: str) -> dict:
        meta = self.credentials.create(label=label, kind=kind, value=value)
        self.db.execute("INSERT OR REPLACE INTO credentials_ref(id, label, kind, created_at) VALUES(?,?,?,?)",
                        (meta["id"], meta["label"], meta["kind"], meta["created_at"]))
        return meta

    def delete_credential(self, cid: str) -> None:
        self.credentials.delete(cid)
        self.db.execute("DELETE FROM credentials_ref WHERE id=?", (cid,))

    def credential_usage(self, cid: str) -> List[str]:
        users = [s["name"] for s in self.sources.list() if s.get("credential_id") == cid]
        for ch in self.channels.list():
            cfg = ch["config"]
            if ch.get("credential_id") == cid or cid in (cfg.get("bearer_credential_id"), cfg.get("hmac_credential_id")):
                users.append("channel:" + ch["name"])
        return users

    # ---- dry verification of a source (no indexing)
    def verify_source(self, source_id: str, limit: int = 5) -> dict:
        source = self.sources.get(source_id)
        if source is None:
            raise KeyError(source_id)
        import hashlib
        connector = get_connector(source, self.ctx)
        items, statuses = [], Counter()
        for ref in connector.discover():
            if len(items) >= limit:
                break
            raw = connector.fetch(ref)
            try:
                parsed = parsers.parse(raw.name, raw.data, max_bytes=self.settings.max_file_size_mb * 1024 * 1024)
                chash = hashlib.sha256(parsed.text.encode("utf-8")).hexdigest()
            except Exception as e:
                statuses["error"] += 1
                items.append({"location": raw.location, "status": "error", "reasons": [type(e).__name__ + ": " + str(e)[:200]],
                              "checks": {}})
                continue
            corroborating = self.db.query_one("SELECT count(DISTINCT source_id) c FROM documents WHERE content_hash=? "
                                              "AND status='active' AND source_id != ?", (chash, source["id"]))["c"]
            v = evaluate(source["provenance"], {
                "origin": raw.origin, "location": raw.location, "content_hash": chash,
                "http_status": raw.meta.get("http_status"), "tls_verified": raw.meta.get("tls_verified"),
                "publisher": raw.publisher or source["provenance"].get("publisher", ""), "author": raw.author,
                "modified_at": raw.modified_at or ref.modified_at, "duplicate": corroborating > 0,
                "corroborating_sources": corroborating})
            statuses[v["status"]] += 1
            items.append({"location": raw.location, "status": v["status"], "reasons": v["reasons"], "checks": v["checks"]})
        return {"source_id": source_id, "checked": len(items), "statuses": dict(statuses), "items": items, "scope": SCOPE}

    def disk_free_mb(self) -> int:
        try:
            return int(self.disk_free_fn(self.settings.data_dir) // 1048576)
        except OSError:
            return -1


def build_hub(settings: Settings, *, credential_backend=None, http_factory: Optional[Callable] = None, embedding=None,
              vector=None, executor="thread", disk_free_fn: Optional[Callable] = None, smtp_factory=None,
              ctx_overrides: Optional[dict] = None) -> Hub:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    hub = Hub()
    hub.settings = settings
    hub.db = Database(settings.sqlite_path)
    hub.credentials = CredentialStore(credential_backend or make_credential_backend(settings))
    hub.keys = PersistentApiKeys(hub.db)
    hub.admin = AdminAuth(hub.db, settings.password_backend)
    hub.sources = SourceRepo(hub.db, settings, hub.credentials)
    hub.collections = CollectionRepo(hub.db)
    hub.logs = LogStore(hub.db, settings)
    ctx_kwargs = dict(settings=settings, credentials=hub.credentials, inventory_db=hub.db)
    if http_factory:
        ctx_kwargs["http_factory"] = http_factory
    ctx_kwargs.update(ctx_overrides or {})
    hub.ctx = Context(**ctx_kwargs)
    hub.embedding = embedding or get_embedding(settings.embedding_backend)
    hub.vector = vector or get_vector_backend(settings.vector_backend, hub.db, settings.chroma_path)
    hub.pipeline = IndexPipeline(hub.db, settings, hub.ctx, hub.embedding, hub.vector)
    hub.search = SearchService(hub.db, settings, hub.embedding, hub.vector)
    hub.channels = ChannelRepo(hub.db, hub.credentials)
    notifier_kwargs = {}
    if http_factory:
        notifier_kwargs["http_factory"] = http_factory
    if smtp_factory:
        notifier_kwargs["smtp_factory"] = smtp_factory
    hub.notifier = NotificationService(hub.db, hub.channels, hub.credentials, **notifier_kwargs)
    hub.admin.mail = hub.notifier
    hub.disk_free_fn = disk_free_fn or (lambda p: shutil.disk_usage(p).free)
    hub.jobs = JobManager(hub.db, settings, hub.sources, hub.pipeline, hub.logs, on_event=hub.notifier.notify,
                          executor=executor, disk_free_fn=hub.disk_free_fn)
    hub.scheduler = Scheduler(hub.db, hub.jobs, hub.sources)
    return hub
