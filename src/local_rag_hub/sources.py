"""Source and Collection repositories with validation (secrets never go into config)."""
import re
import secrets
import time
from typing import Any, Dict, List, Optional

from .config import Settings
from .db import Database, jdump, jload
from .security import _is_sensitive_key

SOURCE_TYPES = ("local_folder", "public_web", "authenticated_web", "webdav", "ftp", "google_drive", "email", "sql")
TRUST_LEVELS = ("official", "approved", "general", "reference", "blocked")
VERIFICATION_POLICIES = ("off", "basic", "strict", "internal", "corroborated")
DEFAULT_PROVENANCE = {"trust_level": "general", "verification_policy": "basic", "publisher": "",
                      "allowed_publishers": [], "exclude_failed": False, "deletion_policy": "tombstone",
                      "grace_days": 7}

_NAME_RE = re.compile(r"^[\w.\-]{1,64}$")
_FTYPE_RE = re.compile(r"^[a-z0-9]{1,8}$")


class ValidationError(ValueError):
    pass


# ------------------------------------------------------------------ SQL safety
_FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|detach|pragma|truncate|exec|execute|merge|grant|revoke|"
    r"vacuum|reindex|into|call|load_extension)\b|\breplace\s+into\b", re.IGNORECASE)


def _strip_sql(q: str) -> str:
    q = re.sub(r"/\*.*?\*/", " ", q, flags=re.S)
    q = re.sub(r"--[^\n]*", " ", q)
    return q


def validate_sql_query(query: str) -> str:
    """Accept exactly one read-only SELECT (optionally WITH ... SELECT). Returns the cleaned query."""
    if not query or not query.strip():
        raise ValidationError("SQL query is empty")
    cleaned = _strip_sql(query).strip()
    no_strings = re.sub(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"", "''", cleaned)
    body = no_strings.rstrip().rstrip(";").strip()
    if ";" in body:
        raise ValidationError("only a single SQL statement is allowed")
    first = re.match(r"\s*([A-Za-z]+)", body)
    if not first or first.group(1).lower() not in ("select", "with"):
        raise ValidationError("only read-only SELECT queries are allowed")
    bad = _FORBIDDEN_SQL.search(body)
    if bad:
        raise ValidationError("forbidden SQL keyword in read-only query: %s" % bad.group(0).strip().upper())
    return cleaned.rstrip().rstrip(";").strip()


def _find_secret_keys(obj: Any, path: str = "config") -> List[str]:
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _is_sensitive_key(k):
                found.append("%s.%s" % (path, k))
            found += _find_secret_keys(v, "%s.%s" % (path, k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found += _find_secret_keys(v, "%s[%d]" % (path, i))
    return found


# ------------------------------------------------------------------ repositories
class SourceRepo:
    def __init__(self, db: Database, settings: Settings, credentials=None):
        self.db, self.settings, self.credentials = db, settings, credentials

    # ---- validation
    def _normalize(self, data: dict, current: Optional[dict] = None) -> dict:
        d = dict(current or {})
        for k in ("name", "type", "enabled", "collection", "endpoint", "credential_id", "include", "exclude",
                  "file_types", "schedule", "config"):
            if k in data:
                d[k] = data[k]
        prov = dict(DEFAULT_PROVENANCE)
        prov.update((current or {}).get("provenance") or {})
        prov.update(data.get("provenance") or {})
        d["provenance"] = prov
        d.setdefault("enabled", True)
        d.setdefault("collection", "default")
        d.setdefault("endpoint", "")
        d.setdefault("credential_id", None)
        d.setdefault("include", [])
        d.setdefault("exclude", [])
        d.setdefault("config", {})
        d.setdefault("schedule", None)
        if not d.get("file_types"):
            d["file_types"] = list(self.settings.default_file_types)
        return d

    def _validate(self, d: dict, exclude_id: Optional[str] = None) -> dict:
        name = (d.get("name") or "").strip()
        if not name or len(name) > 120:
            raise ValidationError("name is required (max 120 chars)")
        d["name"] = name
        if d.get("type") not in SOURCE_TYPES:
            raise ValidationError("type must be one of: %s" % ", ".join(SOURCE_TYPES))
        if not _NAME_RE.match(d.get("collection") or ""):
            raise ValidationError("collection may only contain letters, digits, '.', '_', '-' (max 64)")
        for key in ("include", "exclude", "file_types"):
            val = d.get(key)
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise ValidationError("%s must be a list of strings" % key)
        d["file_types"] = [t.strip().lower().lstrip(".") for t in d["file_types"]]
        for t in d["file_types"]:
            if not _FTYPE_RE.match(t):
                raise ValidationError("invalid file type %r" % t)
        prov = d["provenance"]
        if prov.get("trust_level") not in TRUST_LEVELS:
            raise ValidationError("trust_level must be one of: %s" % ", ".join(TRUST_LEVELS))
        if prov.get("verification_policy") not in VERIFICATION_POLICIES:
            raise ValidationError("verification_policy must be one of: %s" % ", ".join(VERIFICATION_POLICIES))
        if prov.get("deletion_policy") not in ("remove", "keep", "tombstone", "remove-after-grace-days"):
            raise ValidationError("choose keep, tombstone or remove-after-grace-days")
        if type(prov.get("grace_days")) is not int or not 1 <= prov["grace_days"] <= 365:
            raise ValidationError("grace_days must be between 1 and 365")
        if not isinstance(d.get("config"), dict):
            raise ValidationError("config must be an object")
        interval = d["config"].get("request_interval_seconds", 0)
        if type(interval) not in (int, float) or not 0 <= interval <= 3600:
            raise ValidationError("request_interval_seconds must be between 0 and 3600")
        secrets_found = _find_secret_keys(d["config"])
        if secrets_found:
            raise ValidationError("secret values must not be stored in config (%s): create a credential and use "
                                  "credential_id instead" % ", ".join(secrets_found))
        cid = d.get("credential_id")
        if cid and self.credentials is not None and not self.credentials.exists(cid):
            raise ValidationError("credential_id %s does not exist" % cid)
        self._validate_type(d)
        dup = self.db.query_one("SELECT id FROM sources WHERE name=?", (d["name"],))
        if dup and dup["id"] != exclude_id:
            raise ValidationError("a source named %r already exists" % d["name"])
        return d

    def _validate_type(self, d: dict) -> None:
        t, ep, cfg = d["type"], (d.get("endpoint") or "").strip(), d["config"]
        d["endpoint"] = ep
        if t == "local_folder" and not ep:
            raise ValidationError("endpoint (folder path) is required for local_folder")
        if t in ("public_web", "authenticated_web", "webdav") and not re.match(r"^https?://[^/\s]+", ep):
            raise ValidationError("endpoint must be an http(s) URL for %s" % t)
        if t == "ftp" and not re.match(r"^(ftp|ftps|sftp)://[^/\s]+", ep):
            raise ValidationError("endpoint must start with ftp://, ftps:// or sftp:// for ftp sources")
        if t == "email" and not ep:
            raise ValidationError("endpoint (IMAP host) is required for email")
        if t == "google_drive" and not (cfg.get("folder_id") or cfg.get("query")):
            raise ValidationError("google_drive needs config.folder_id or config.query")
        if t == "sql":
            if not d.get("credential_id"):
                raise ValidationError("sql sources require a credential (the DSN lives in the CredentialStore only)")
            if cfg.get("query"):
                cfg["query"] = validate_sql_query(cfg["query"])
            elif cfg.get("table"):
                if not re.match(r"^[A-Za-z_][\w.]{0,127}$", str(cfg["table"])):
                    raise ValidationError("invalid table/view name")
            else:
                raise ValidationError("sql sources need config.query (SELECT) or config.table")

    @staticmethod
    def _warnings(d: dict) -> List[str]:
        w, t, cfg = [], d["type"], d.get("config") or {}
        if t == "email":
            f = cfg.get("filters") or {}
            if not any(f.get(k) for k in ("subject", "from", "body")):
                w.append("email source has no subject/from/body filter: collection is blocked until a filter is set")
        if t == "ftp" and (d.get("endpoint") or "").lower().startswith("ftp://"):
            w.append("plain FTP is unencrypted (credentials and data are visible on the network); prefer SFTP or FTPS")
        if t in ("public_web", "authenticated_web", "webdav") and cfg.get("verify_tls") is False:
            w.append("TLS verification is disabled for this source")
        if t == "public_web" and cfg.get("robots_policy") == "ignore":
            w.append("robots.txt is ignored for this source")
        return w

    # ---- row mapping
    def _to_dict(self, row) -> dict:
        d = {"id": row["id"], "name": row["name"], "type": row["type"], "enabled": bool(row["enabled"]),
             "collection": row["collection"], "endpoint": row["endpoint"], "credential_id": row["credential_id"],
             "include": jload(row["include"], []), "exclude": jload(row["exclude"], []),
             "file_types": jload(row["file_types"], []), "schedule": jload(row["schedule"], None),
             "provenance": jload(row["provenance"], dict(DEFAULT_PROVENANCE)), "config": jload(row["config"], {}),
             "created_at": row["created_at"], "updated_at": row["updated_at"],
             "last_job_id": row["last_job_id"], "last_status": row["last_status"]}
        d["warnings"] = self._warnings(d)
        return d

    def _ensure_collection(self, name: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO collections(name, description, created_at) VALUES(?, '', ?)",
                        (name, time.time()))

    # ---- API
    def create(self, data: dict) -> dict:
        d = self._validate(self._normalize(data))
        sid = "src_" + secrets.token_hex(5)
        now = time.time()
        self._ensure_collection(d["collection"])
        self.db.execute(
            "INSERT INTO sources(id,name,type,enabled,collection,endpoint,credential_id,include,exclude,file_types,"
            "schedule,provenance,config,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, d["name"], d["type"], 1 if d["enabled"] else 0, d["collection"], d["endpoint"], d["credential_id"],
             jdump(d["include"]), jdump(d["exclude"]), jdump(d["file_types"]), jdump(d["schedule"]),
             jdump(d["provenance"]), jdump(d["config"]), now, now))
        return self.get(sid)

    def get(self, sid: str) -> Optional[dict]:
        row = self.db.query_one("SELECT * FROM sources WHERE id=?", (sid,))
        return self._to_dict(row) if row else None

    def get_by_name(self, name: str) -> Optional[dict]:
        row = self.db.query_one("SELECT * FROM sources WHERE name=?", (name,))
        return self._to_dict(row) if row else None

    def list(self) -> List[dict]:
        return [self._to_dict(r) for r in self.db.query("SELECT * FROM sources ORDER BY created_at, name")]

    def update(self, sid: str, patch: dict) -> dict:
        cur = self.get(sid)
        if cur is None:
            raise KeyError(sid)
        d = self._validate(self._normalize(patch, cur), exclude_id=sid)
        self._ensure_collection(d["collection"])
        self.db.execute(
            "UPDATE sources SET name=?,type=?,enabled=?,collection=?,endpoint=?,credential_id=?,include=?,exclude=?,"
            "file_types=?,schedule=?,provenance=?,config=?,updated_at=? WHERE id=?",
            (d["name"], d["type"], 1 if d["enabled"] else 0, d["collection"], d["endpoint"], d["credential_id"],
             jdump(d["include"]), jdump(d["exclude"]), jdump(d["file_types"]), jdump(d["schedule"]),
             jdump(d["provenance"]), jdump(d["config"]), time.time(), sid))
        return self.get(sid)

    def delete(self, sid: str) -> None:
        with self.db.transaction():
            self.db.execute("DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE source_id=?)", (sid,))
            self.db.execute("DELETE FROM chunks WHERE source_id=?", (sid,))
            self.db.execute("DELETE FROM documents WHERE source_id=?", (sid,))
            self.db.execute("DELETE FROM failed_documents WHERE source_id=?", (sid,))
            self.db.execute("DELETE FROM schedules WHERE source_id=?", (sid,))
            self.db.execute("DELETE FROM notification_state WHERE source_id=?", (sid,))
            for table in ("document_queue", "deletion_candidates", "source_pauses", "connector_inventory"):
                self.db.execute(f"DELETE FROM {table} WHERE source_id=?", (sid,))
            self.db.execute("DELETE FROM sources WHERE id=?", (sid,))


class CollectionRepo:
    def __init__(self, db: Database):
        self.db = db

    def list(self) -> List[dict]:
        out = []
        for r in self.db.query("SELECT * FROM collections ORDER BY name"):
            n = r["name"]
            out.append({
                "name": n, "description": r["description"], "created_at": r["created_at"],
                "sources": self.db.query_one("SELECT count(*) c FROM sources WHERE collection=?", (n,))["c"],
                "documents": self.db.query_one(
                    "SELECT count(*) c FROM documents d JOIN sources s ON s.id=d.source_id "
                    "WHERE s.collection=? AND d.status='active'", (n,))["c"],
                "chunks": self.db.query_one("SELECT count(*) c FROM chunks WHERE collection=?", (n,))["c"]})
        return out

    def create(self, name: str, description: str = "") -> dict:
        if not _NAME_RE.match(name or ""):
            raise ValidationError("collection may only contain letters, digits, '.', '_', '-' (max 64)")
        if self.db.query_one("SELECT 1 FROM collections WHERE name=?", (name,)):
            raise ValidationError("collection %r already exists" % name)
        self.db.execute("INSERT INTO collections(name, description, created_at) VALUES(?,?,?)",
                        (name, description, time.time()))
        return next(c for c in self.list() if c["name"] == name)

    def delete(self, name: str) -> None:
        if name == "default":
            raise ValidationError("the default collection cannot be deleted")
        if self.db.query_one("SELECT 1 FROM sources WHERE collection=?", (name,)):
            raise ValidationError("collection %r is still used by sources" % name)
        self.db.execute("DELETE FROM collections WHERE name=?", (name,))
