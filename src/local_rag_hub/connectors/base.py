"""Connector contract: test_connection / preview / iter_documents (discover + fetch underneath)."""
import fnmatch
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional

import httpx

from ..config import Settings
from ..errors import ConnectorError

USER_AGENT = "LocalRAGHub/0.1 (+local indexer)"


@dataclass
class DocRef:
    location: str
    name: str
    size: Optional[int] = None
    modified_at: Optional[float] = None
    fingerprint: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class RawDocument:
    location: str
    name: str
    data: bytes
    title: str = ""
    modified_at: Optional[float] = None
    author: str = ""
    publisher: str = ""
    origin: str = "local"
    meta: dict = field(default_factory=dict)


@dataclass
class Context:
    """Everything a connector may need from the outside world; tests inject fakes here."""
    settings: Settings
    credentials: Any = None
    http_factory: Optional[Callable] = None        # (verify, timeout) -> httpx.Client
    imap_factory: Optional[Callable] = None        # (host, port, ssl) -> imaplib-like
    ftp_factory: Optional[Callable] = None         # (host, port, tls) -> ftplib-like
    sftp_factory: Optional[Callable] = None        # (host, port, credential, config) -> sftp-like
    page_fetcher: Optional[Callable] = None        # (profile_dir, url) -> (html, status)
    login_runner: Optional[Callable] = None        # (profile_dir, login_url) -> dict
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    resolve_hosts: bool = True
    inventory_db: Any = None

    def http(self, verify: bool = True, timeout: float = 30.0) -> httpx.Client:
        if self.http_factory:
            return self.http_factory(verify=verify, timeout=timeout)
        return httpx.Client(verify=verify, timeout=timeout, follow_redirects=False, headers={"User-Agent": USER_AGENT})


class Connector:
    type = ""
    origin = "private"
    complete_inventory = True

    def __init__(self, source: dict, ctx: Context):
        self.source = source
        self.ctx = ctx
        self.config: dict = source.get("config") or {}

    # ---- capability
    @classmethod
    def capability(cls) -> dict:
        return {"available": True, "requires": [], "note": ""}

    # ---- contract
    def test_connection(self) -> dict:
        raise NotImplementedError

    def discover(self) -> Iterator[DocRef]:
        raise NotImplementedError

    def fetch(self, ref: DocRef) -> RawDocument:
        raise NotImplementedError

    def preview(self, limit: int = 20) -> List[dict]:
        out = []
        try:
            for ref in self.discover():
                out.append({"location": ref.location, "name": ref.name, "size": ref.size, "modified_at": ref.modified_at})
                if len(out) >= limit:
                    break
        finally:
            self.close()
        return out

    def iter_documents(self) -> Iterator[RawDocument]:
        try:
            for ref in self.discover():
                yield self.fetch(ref)
        finally:
            self.close()

    def close(self):
        pass

    def inventory(self, kind, item):
        from ..db import jload

        if self.ctx.inventory_db:
            row = self.ctx.inventory_db.query_one(
                "SELECT metadata FROM connector_inventory WHERE source_id=? AND kind=? AND item=?",
                (self.source["id"], kind, item))
            return jload(row["metadata"], {}) if row else {}
        return {}

    def save_inventory(self, kind, item, metadata):
        from ..db import jdump

        if self.ctx.inventory_db:
            self.ctx.inventory_db.execute("INSERT OR REPLACE INTO connector_inventory VALUES(?,?,?,?)",
                                          (self.source["id"], kind, item, jdump(metadata)))

    # ---- helpers
    def ok(self, message: str, warnings: Optional[List[str]] = None, **details) -> dict:
        return {"ok": True, "status": "ok", "message": message, "warnings": warnings or [], "details": details}

    def fail(self, message: str, status: str = "error", warnings: Optional[List[str]] = None, **details) -> dict:
        return {"ok": False, "status": status, "message": message, "warnings": warnings or [], "details": details}

    def credential_json(self) -> Optional[dict]:
        cid = self.source.get("credential_id")
        if not cid:
            return None
        if self.ctx.credentials is None:
            raise ConnectorError("no credential store available")
        try:
            raw = self.ctx.credentials.get_secret(cid)
        except Exception:
            raise ConnectorError("credential %s could not be read" % cid)
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"token": raw}
        except ValueError:
            return {"token": raw}

    def name_allowed(self, rel_path: str) -> bool:
        """file_types + include/exclude globs on a relative (posix style) path."""
        name = rel_path.rsplit("/", 1)[-1]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        types = [t.lower() for t in (self.source.get("file_types") or [])]
        if types and ext not in types:
            return False

        def match(pattern: str) -> bool:
            pats = [pattern] + ([pattern[3:]] if pattern.startswith("**/") else [])
            return any(fnmatch.fnmatch(rel_path, p) or fnmatch.fnmatch(name, p) for p in pats)

        include = self.source.get("include") or []
        exclude = self.source.get("exclude") or []
        if include and not any(match(p) for p in include):
            return False
        return not any(match(p) for p in exclude)

    def max_bytes(self) -> int:
        return int(self.config.get("max_file_size") or self.ctx.settings.max_file_size_mb * 1024 * 1024)
