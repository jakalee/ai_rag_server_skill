"""Incremental discovery, persistent document checkpoints and atomic index publication."""
import hashlib
import math
import random
import time
import uuid
from contextlib import suppress

from . import parsers
from .chunker import chunk_sections
from .connectors import get_connector
from .db import jdump, jload
from .errors import AuthError, CapabilityError, HubError, ParseError, UnsupportedFormat
from .security import redact_text
from .verification import evaluate

PENDING = ("discovered", "queued", "fetching", "parsing", "chunking", "embedding", "committing", "deferred")
STATS = ("discovered", "new", "updated", "metadata_only", "unchanged", "deleted", "deleted_candidate", "queued",
         "processed", "failed", "deferred", "remaining", "chunks", "bytes", "duplicates", "excluded", "skipped",
         "verification_failed")


class NullHooks:
    options = {}
    job_id = None

    def emit(self, level, stage, message, location=None, data=None):
        pass

    def record_failure(self, location, error):
        pass

    def is_cancelled(self):
        return False

    def is_shutting_down(self):
        return False


class BudgetExceeded(Exception):
    pass


class IndexPipeline:
    def __init__(self, db, settings, ctx, embedding, vector, now=time.time):
        self.db, self.settings, self.ctx = db, settings, ctx
        self.embedding, self.vector, self.now = embedding, vector, now

    def _state(self, sid, loc, state, *, attempts=0, retry_at=0, error=None):
        self.db.execute("UPDATE document_queue SET state=?, attempts=?, retry_at=?, last_error=?, updated_at=? "
                        "WHERE source_id=? AND location=?", (state, attempts, retry_at, error, self.now(), sid, loc))

    def _stage(self, source, ref, hooks, state, stage, message):
        self.db.execute("UPDATE document_queue SET state=?, updated_at=? WHERE source_id=? AND location=?",
                        (state, self.now(), source["id"], ref.location))
        hooks.emit("info", stage, message, ref.location)

    def _remove_chunks(self, document_id):
        rows = self.db.query("SELECT id,vector_id FROM chunks WHERE document_id=?", (document_id,))
        self.db.execute("DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE document_id=?)", (document_id,))
        self.db.execute("DELETE FROM chunks WHERE document_id=?", (document_id,))
        return [r["vector_id"] or r["id"] for r in rows]

    def _delete_vectors(self, ids):
        if ids:
            # External vectors that survive cleanup are invisible without a committed corresponding chunk.
            with suppress(Exception):
                self.vector.delete(ids)

    def _store(self, sid, loc, info, existing):
        columns = tuple(info)
        if existing:
            self.db.execute("UPDATE documents SET location=?, " + ",".join(f"{key}=?" for key in columns) + " WHERE id=?",
                            (loc, *info.values(), existing["id"]))
            return existing["id"]
        marks = ",".join("?" for _ in range(len(columns) + 2))
        return self.db.execute(f"INSERT INTO documents(source_id,location,{','.join(columns)}) VALUES({marks})",
                               (sid, loc, *info.values())).lastrowid

    @staticmethod
    def _signature(source):
        keys = ("type", "endpoint", "config", "credential_id", "provenance", "collection")
        return hashlib.sha256(jdump({k: source.get(k) for k in keys}).encode()).hexdigest()

    def _finish(self, sid, loc):
        self._state(sid, loc, "succeeded")
        row = self.db.query_one("SELECT id FROM documents WHERE source_id=? AND location=?", (sid, loc))
        if row:
            self.db.execute("DELETE FROM deletion_candidates WHERE document_id=?", (row["id"],))
        self.db.execute("UPDATE failed_documents SET resolved=1 WHERE source_id=? AND location=?", (sid, loc))

    def _discover(self, connector, hooks, only, deadline, options):
        from .scheduler import in_window

        refs = {}
        complete = True
        for ref in connector.discover():
            if hooks.is_cancelled() or getattr(hooks, "is_shutting_down", lambda: False)():
                complete = False
                break
            if self.now() >= deadline or not in_window(options, self.now()):
                complete = False
                break
            if only is None or ref.location in only:
                refs[ref.location] = ref
        return refs, complete

    def index_source(self, source, hooks=None, only_locations=None):
        connector = get_connector(source, self.ctx)
        try:
            return self._index_source(connector, source, hooks, only_locations)
        finally:
            with suppress(Exception):
                connector.close()

    def _index_source(self, connector, source, hooks, only_locations):
        from .scheduler import in_window

        hooks = hooks or NullHooks()
        opts = getattr(hooks, "options", {})
        sid, sig = source["id"], self._signature(source)
        stats = dict.fromkeys(STATS, 0)
        stats.update(status="succeeded", error=None, auth_expired=False, budget_reached=False, checkpoint=None,
                     next_run=opts.get("next_run"), estimated_runs=None)
        start = self.now()
        deadline = min(start + opts.get("max_run_minutes", 60) * 60, opts.get("deadline", float("inf")))
        force_epoch = opts.get("full_epoch")
        retry = only_locations is not None
        hooks.emit("info", "discover", "discovering source inventory")
        try:
            refs, complete = self._discover(connector, hooks, only_locations, deadline, opts)
        except Exception as exc:
            return self._scan_failed(sid, stats, exc, hooks, start)
        stats["discovered"] = len(refs)
        hooks.emit("info", "discover", f"{len(refs)} document(s) discovered")
        existing = {r["location"]: r for r in self.db.query("SELECT * FROM documents WHERE source_id=?", (sid,))}
        pending = self._enqueue(sid, refs, existing, sig, force_epoch, retry, stats)
        seen = set(refs)
        can_delete = complete and connector.complete_inventory and not retry
        rate = source["config"].get("request_interval_seconds", 0)
        last_fetch = None
        for loc in pending:
            poll_shutdown = getattr(hooks, "is_shutting_down", lambda: False)
            if hooks.is_cancelled() or poll_shutdown():
                stats["status"] = "interrupted" if poll_shutdown() else "cancelled"
                break
            if self.now() >= deadline or not in_window(opts, self.now()) or (
                    opts.get("max_documents") and stats["processed"] >= opts["max_documents"]):
                stats["budget_reached"] = True
                break
            ref = refs[loc]
            byte_limit = opts.get("max_bytes")
            if byte_limit and ref.size is not None and stats["bytes"] + ref.size > byte_limit:
                stats["budget_reached"] = True
                continue
            if last_fetch is not None and rate:
                delay = max(0, rate - (self.ctx.monotonic() - last_fetch))
                if self.now() + delay >= deadline or not in_window(opts, self.now() + delay):
                    stats["budget_reached"] = True
                    break
                while delay > 0 and not hooks.is_cancelled() and not poll_shutdown():
                    step = min(delay, 0.2)
                    self.ctx.sleep(step)
                    delay -= step
                if hooks.is_cancelled() or poll_shutdown():
                    stats["status"] = "interrupted" if poll_shutdown() else "cancelled"
                    break
            last_fetch = self.ctx.monotonic()
            stats["processed"] += 1
            try:
                self._index_one(connector, source, ref, existing.get(loc), sig, force_epoch,
                                seen if can_delete else None, hooks, stats, opts)
                stats["checkpoint"] = loc
            except BudgetExceeded:
                self._state(sid, loc, "deferred")
                stats["budget_reached"] = True
            except Exception as exc:
                self._failure(sid, loc, exc, stats, hooks)
                if isinstance(exc, AuthError):
                    self._pause(source)
                    break
        if not complete and stats["status"] == "succeeded":
            shutdown = getattr(hooks, "is_shutting_down", lambda: False)()
            if shutdown or hooks.is_cancelled():
                stats["status"] = "interrupted" if shutdown else "cancelled"
            else:
                stats["budget_reached"] = True
        if can_delete and stats["status"] == "succeeded" and not stats["auth_expired"]:
            self._handle_deletions(source, seen, stats, hooks)
        if stats["status"] == "cancelled":
            self.db.execute("UPDATE document_queue SET state='cancelled' WHERE source_id=? AND state='queued'", (sid,))
        elif stats["budget_reached"]:
            self.db.execute("UPDATE document_queue SET state='deferred' WHERE source_id=? AND state='queued'", (sid,))
        if stats["failed"] and stats["status"] == "succeeded":
            progress = stats["new"] + stats["updated"] + stats["unchanged"] + stats["metadata_only"] + stats["duplicates"] + stats["excluded"]
            stats["status"] = "partial" if progress else "failed"
        return self._summarize(sid, stats, start, opts)

    def _enqueue(self, sid, refs, existing, sig, force_epoch, retry, stats):
        queued = {r["location"]: r for r in self.db.query("SELECT * FROM document_queue WHERE source_id=?", (sid,))}
        present_ids = {existing[loc]["id"] for loc in refs if loc in existing}
        work = []
        with self.db.transaction():
            for loc, ref in refs.items():
                current, old_queue = existing.get(loc), queued.get(loc)
                meta = jload(current["meta"], {}) if current else {}
                revision = hashlib.sha256(jdump((ref.fingerprint, sig, force_epoch)).encode()).hexdigest()
                revision_matches = old_queue and old_queue["revision"] == revision
                force = bool(force_epoch and meta.get("full_epoch") != force_epoch)
                if (not retry and not force and current and (ref.fingerprint or force_epoch) and
                        current["status"] in ("active", "excluded", "duplicate") and meta.get("fingerprint") == ref.fingerprint
                        and meta.get("policy_sig") == sig and (current["status"] != "duplicate" or
                        current["duplicate_of"] in present_ids) and
                        (not revision_matches or old_queue["state"] == "succeeded")):
                    stats["unchanged"] += 1
                    self._finish(sid, loc)
                    continue
                if revision_matches and not retry and old_queue["state"] == "failed" and old_queue["retry_at"] > self.now():
                    continue
                priority = 1 if retry or (revision_matches and old_queue["state"] == "failed") else (2 if current else 3)
                self.db.execute("INSERT INTO document_queue VALUES(?,?,?,'discovered',?,0,0,NULL,?) "
                                "ON CONFLICT(source_id,location) DO UPDATE SET revision=excluded.revision, state='discovered', "
                                "priority=excluded.priority, attempts=CASE WHEN revision=excluded.revision THEN attempts ELSE 0 END, "
                                "updated_at=excluded.updated_at",
                                (sid, loc, revision, priority, self.now()))
                self.db.execute("UPDATE document_queue SET state='queued' WHERE source_id=? AND location=?", (sid, loc))
                work.append((priority, loc))
        stats["queued"] = len(work)
        return [loc for _, loc in sorted(work)]

    def _index_one(self, connector, source, ref, existing, sig, epoch, seen, hooks, stats, opts):
        sid, loc = source["id"], ref.location
        prov = source["provenance"]
        old_meta = jload(existing["meta"], {}) if existing else {}
        force = bool(epoch and old_meta.get("full_epoch") != epoch)
        self._stage(source, ref, hooks, "fetching", "fetch", "fetching")
        raw = connector.fetch(ref)
        raw_size = len(raw.data)
        if opts.get("max_bytes") and stats["bytes"] + raw_size > opts["max_bytes"]:
            raise BudgetExceeded
        stats["bytes"] += raw_size
        raw_hash = hashlib.sha256(raw.data).hexdigest()
        modified = raw.modified_at if raw.modified_at is not None else ref.modified_at
        if (not force and existing and existing["status"] == "active" and old_meta.get("raw_hash") == raw_hash
                and old_meta.get("policy_sig") == sig):
            self._metadata_only(existing, ref, old_meta, modified, sig, raw_hash, stats)
            return

        self._stage(source, ref, hooks, "parsing", "parse", "extracting document text")
        parsed = parsers.parse(raw.name, raw.data, max_bytes=self.settings.max_file_size_mb * 1024 * 1024)
        hooks.emit("info", "normalize", f"{len(parsed.text)} normalized characters", loc)
        if not parsed.text:
            if existing and existing["status"] == "active":
                raise ParseError("replacement document has no extractable text")
            self._finish(sid, loc)
            stats["skipped"] += 1
            return
        content = hashlib.sha256(parsed.text.encode("utf-8")).hexdigest()
        hooks.emit("info", "hash", "content hash " + content[:12], loc)
        duplicate = self.db.query_one("SELECT * FROM documents WHERE source_id=? AND content_hash=? AND status='active' "
                                      "AND duplicate_of IS NULL AND location != ? ORDER BY id LIMIT 1", (sid, content, loc))
        moved = not force and duplicate and seen is not None and duplicate["location"] not in seen
        if moved and jload(duplicate["meta"], {}).get("policy_sig") != sig:
            moved = False
        corroborating = self.db.query_one("SELECT count(DISTINCT source_id) c FROM documents WHERE content_hash=? "
                                          "AND status='active' AND source_id != ?", (content, sid))["c"]
        verification = evaluate(prov, {
            "origin": raw.origin, "location": loc, "content_hash": content,
            "http_status": raw.meta.get("http_status"), "tls_verified": raw.meta.get("tls_verified"),
            "publisher": raw.publisher or prov.get("publisher", ""), "author": raw.author, "modified_at": modified,
            "duplicate": bool(duplicate and not moved) or corroborating > 0, "corroborating_sources": corroborating})
        hooks.emit("info", "provenance", "verification: " + verification["status"], loc,
                   {"reasons": verification["reasons"]})
        status = "excluded" if verification["excluded"] or prov.get("trust_level") == "blocked" else (
            "duplicate" if duplicate and not moved else "active")
        meta = {"fingerprint": ref.fingerprint, "policy_sig": sig, "verification": verification, "raw_hash": raw_hash,
                "name": raw.name, "origin": raw.origin, "publisher": raw.publisher, "author": raw.author,
                "full_epoch": epoch or old_meta.get("full_epoch")}
        info = {"title": raw.title or parsed.title or raw.name, "content_hash": content, "size": raw_size,
                "modified_at": modified, "collected_at": self.now(), "status": status,
                "verification_status": verification["status"], "trust_level": prov.get("trust_level"),
                "duplicate_of": duplicate["id"] if status == "duplicate" else None, "meta": jdump(meta)}
        same_text = existing and existing["status"] == "active" and existing["content_hash"] == content and not force
        prepared = []
        reused = False
        if status == "active":
            sections = chunk_sections(parsed.sections)
            self._stage(source, ref, hooks, "chunking", "chunk", f"{len(sections)} chunk(s)")
            reuse = duplicate if moved else (existing if same_text else None)
            if reuse:
                old = self.db.query("SELECT text,page_section FROM chunks WHERE document_id=? ORDER BY ord", (reuse["id"],))
                reused = [(r["text"], r["page_section"]) for r in old] == [(ch.text, ch.page_section) for ch in sections]
            if not reused:
                if opts.get("max_chunks") and stats["chunks"] + len(sections) > opts["max_chunks"]:
                    raise BudgetExceeded
                self._stage(source, ref, hooks, "embedding", "embedding", "preparing replacement vectors")
                prepared = [(ch, self.embedding.embed(ch.text)) for ch in sections]
        self._stage(source, ref, hooks, "committing", "index", "publishing document checkpoint")
        old_vectors, staged = [], []
        try:
            with self.db.transaction():
                row = self.db.query_one("SELECT updated_at FROM sources WHERE id=?", (sid,))
                if not row or row["updated_at"] != source["updated_at"]:
                    raise ValueError("source configuration changed during indexing")
                if moved and reused:
                    if existing:
                        old_vectors.extend(self._remove_chunks(existing["id"]))
                        self.db.execute("DELETE FROM deletion_candidates WHERE document_id=?", (existing["id"],))
                        self.db.execute("DELETE FROM documents WHERE id=?", (existing["id"],))
                    self.db.execute("DELETE FROM document_queue WHERE source_id=? AND location=?",
                                    (sid, duplicate["location"]))
                    existing = duplicate
                if existing and not reused:
                    old_vectors.extend(self._remove_chunks(existing["id"]))
                doc_id = self._store(sid, loc, info, existing)
                if reused:
                    self._update_chunks(doc_id, source, loc, info)
                staged = self._insert_chunks(doc_id, source, loc, info, prepared)
                if staged:
                    self.vector.upsert_many(staged)
                self._finish(sid, loc)
        except BaseException:
            if getattr(self.vector, "name", "") == "chroma":
                self._delete_vectors([m["vector_id"] for _, _, m in staged])
            raise
        self._delete_vectors(old_vectors)
        if status == "excluded":
            stats["excluded"] += 1
        elif status == "duplicate":
            stats["duplicates"] += 1
        elif reused:
            stats["metadata_only"] += 1
        else:
            stats["updated" if existing and existing["status"] == "active" else "new"] += 1
            stats["chunks"] += len(prepared)
        stats["verification_failed"] += verification["status"] == "failed"

    def _metadata_only(self, existing, ref, meta, modified, sig, raw_hash, stats):
        meta.update(fingerprint=ref.fingerprint, policy_sig=sig, raw_hash=raw_hash)
        with self.db.transaction():
            self.db.execute("UPDATE documents SET meta=?,modified_at=?,size=? WHERE id=?",
                            (jdump(meta), modified, ref.size or existing["size"], existing["id"]))
            self.db.execute("UPDATE chunks SET modified_at=? WHERE document_id=?", (modified, existing["id"]))
            self._finish(existing["source_id"], ref.location)
        stats["metadata_only"] += 1

    def _update_chunks(self, doc_id, source, loc, info):
        self.db.execute("UPDATE chunks SET collection=?,title=?,original_location=?,collected_at=?,modified_at=?,"
                        "trust_level=?,verification_status=? WHERE document_id=?",
                        (source["collection"], info["title"], loc, info["collected_at"], info["modified_at"],
                         info["trust_level"], info["verification_status"], doc_id))
        self.db.execute("UPDATE chunks_fts SET title=? WHERE rowid IN (SELECT id FROM chunks WHERE document_id=?)",
                        (info["title"], doc_id))

    def _insert_chunks(self, doc_id, source, loc, info, prepared):
        items = []
        for ch, vector in prepared:
            vid = uuid.uuid4().hex if getattr(self.vector, "name", "") == "chroma" else None
            row = self.db.execute(
                "INSERT INTO chunks(document_id,source_id,collection,ord,text,title,page_section,original_location,"
                "collected_at,modified_at,content_hash,trust_level,verification_status,vector_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (doc_id, source["id"], source["collection"], ch.ord, ch.text, info["title"], ch.page_section, loc,
                 info["collected_at"], info["modified_at"], info["content_hash"], info["trust_level"],
                 info["verification_status"], vid))
            self.db.execute("INSERT INTO chunks_fts(rowid,text,title) VALUES(?,?,?)", (row.lastrowid, ch.text, info["title"]))
            items.append((row.lastrowid, vector, {"vector_id": vid, "collection": source["collection"],
                                                 "source_id": source["id"], "trust_level": info["trust_level"],
                                                 "verification_status": info["verification_status"]}))
        return items

    def _pause(self, source):
        self.db.execute("INSERT OR REPLACE INTO source_pauses VALUES(?,?)", (source["id"], source["updated_at"]))

    def _scan_failed(self, sid, stats, exc, hooks, start):
        stats.update(status="failed", error=self._message(exc), auth_expired=isinstance(exc, AuthError))
        if stats["auth_expired"]:
            self.db.execute("INSERT OR REPLACE INTO source_pauses SELECT id,updated_at FROM sources WHERE id=?", (sid,))
        hooks.emit("error", "discover", stats["error"])
        return self._summarize(sid, stats, start, {})

    @staticmethod
    def _message(exc):
        return redact_text(str(exc) if isinstance(exc, HubError) else type(exc).__name__)[:1000]

    def _failure(self, sid, loc, exc, stats, hooks):
        stats["failed"] += 1
        stats["auth_expired"] = isinstance(exc, AuthError)
        message = self._message(exc)
        row = self.db.query_one("SELECT attempts FROM document_queue WHERE source_id=? AND location=?", (sid, loc))
        attempts = int(row["attempts"]) + 1
        permanent = isinstance(exc, (AuthError, CapabilityError, ParseError, UnsupportedFormat))
        retry_at = 1e20 if permanent or attempts >= 5 else self.now() + 10 * 2 ** attempts + random.uniform(0, 10)
        self._state(sid, loc, "failed", attempts=attempts, retry_at=retry_at, error=message)
        hooks.record_failure(loc, message)
        hooks.emit("error", "index", "failed: " + message, loc)

    def _summarize(self, sid, stats, start, opts):
        marks = ",".join("?" for _ in PENDING)
        stats["remaining"] = self.db.query_one(
            f"SELECT count(*) c FROM document_queue WHERE source_id=? AND state IN ({marks})", (sid, *PENDING))["c"]
        stats["deferred"] = self.db.query_one(
            "SELECT count(*) c FROM document_queue WHERE source_id=? AND state='deferred'", (sid,))["c"]
        stats["elapsed_seconds"] = round(self.now() - start, 3)
        if opts.get("max_documents"):
            stats["estimated_runs"] = math.ceil(stats["remaining"] / opts["max_documents"])
        return stats

    def _handle_deletions(self, source, seen, stats, hooks):
        sid = source["id"]
        policy = source["provenance"].get("deletion_policy", "tombstone")
        if policy == "keep":
            return
        if not seen:
            hooks.emit("warning", "index", "empty inventory: deletion skipped to protect the index")
            return
        for queued in self.db.query("SELECT location FROM document_queue WHERE source_id=?", (sid,)):
            if queued["location"] not in seen:
                self._state(sid, queued["location"], "cancelled")
        for row in self.db.query("SELECT d.id,d.location,c.missing_since,c.retained FROM documents d "
                                 "LEFT JOIN deletion_candidates c ON c.document_id=d.id WHERE d.source_id=? AND d.status!='deleted'", (sid,)):
            if row["location"] in seen:
                self.db.execute("DELETE FROM deletion_candidates WHERE document_id=?", (row["id"],))
                continue
            if row["missing_since"] is None:
                self.db.execute("INSERT OR IGNORE INTO deletion_candidates(document_id,source_id,missing_since) VALUES(?,?,?)",
                                (row["id"], sid, self.now()))
            stats["deleted_candidate"] += 1
            expired = row["missing_since"] is not None and (
                self.now() - row["missing_since"] >= source["provenance"].get("grace_days", 7) * 86400)
            if not row["retained"] and (policy == "remove" or (policy == "remove-after-grace-days" and expired)):
                with self.db.transaction():
                    old = self._remove_chunks(row["id"])
                    self.db.execute("UPDATE documents SET status='deleted' WHERE id=?", (row["id"],))
                    self.db.execute("DELETE FROM deletion_candidates WHERE document_id=?", (row["id"],))
                self._delete_vectors(old)
                stats["deleted"] += 1
