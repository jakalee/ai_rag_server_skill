"""Application log store: redacted, filterable, exportable, with retention by age, row count and size."""
import datetime
import json
import time
from typing import List, Optional

from .config import Settings
from .db import Database
from .security import redact_text

MAX_MESSAGE = 200000


class LogStore:
    def __init__(self, db: Database, settings: Settings, now=time.time):
        self.db, self.settings, self.now = db, settings, now

    def log(self, level: str, component: str, message: str, job_id: Optional[str] = None) -> None:
        self.db.execute("INSERT INTO logs(ts, level, component, job_id, message) VALUES(?,?,?,?,?)",
                        (self.now(), level, component, job_id, redact_text(str(message))[:MAX_MESSAGE]))

    def query(self, level: Optional[str] = None, component: Optional[str] = None, job_id: Optional[str] = None,
              since: Optional[float] = None, until: Optional[float] = None, contains: Optional[str] = None,
              limit: int = 200) -> List[dict]:
        where, params = ["1=1"], []
        for col, val in (("level", level), ("component", component), ("job_id", job_id)):
            if val:
                where.append("%s = ?" % col)
                params.append(val)
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        if until is not None:
            where.append("ts <= ?")
            params.append(until)
        if contains:
            where.append("message LIKE ? ESCAPE '\\'")
            params.append("%" + contains.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        rows = self.db.query("SELECT id, ts, level, component, job_id, message FROM logs WHERE %s ORDER BY id DESC LIMIT ?"
                             % " AND ".join(where), params + [max(1, min(int(limit), 5000))])
        return [dict(r) for r in rows]

    def export(self, fmt: str = "json", **filters) -> str:
        if fmt not in ("json", "txt"):
            raise ValueError("export format must be 'json' or 'txt'")
        filters.setdefault("limit", 5000)
        rows = list(reversed(self.query(**filters)))                  # oldest first
        if fmt == "json":
            return json.dumps(rows, ensure_ascii=False, indent=1)
        lines = []
        for r in rows:
            stamp = datetime.datetime.fromtimestamp(r["ts"]).isoformat(timespec="seconds")
            lines.append("%s [%s] %s%s: %s" % (stamp, r["level"].upper(), r["component"],
                                              (" job=" + r["job_id"]) if r["job_id"] else "", r["message"]))
        return "\n".join(lines) + "\n"

    def apply_retention(self, now: Optional[float] = None) -> dict:
        now = self.now() if now is None else now
        out = {"deleted_by_age": 0, "deleted_by_rows": 0, "deleted_by_size": 0}
        cutoff = now - self.settings.log_retention_days * 86400
        out["deleted_by_age"] = self.db.execute("DELETE FROM logs WHERE ts < ?", (cutoff,)).rowcount
        max_rows = self.settings.log_max_rows
        row = self.db.query_one("SELECT id FROM logs ORDER BY id DESC LIMIT 1 OFFSET ?", (max_rows,))
        if row:
            out["deleted_by_rows"] = self.db.execute("DELETE FROM logs WHERE id <= ?", (row["id"],)).rowcount
        limit = self.settings.log_max_mb * 1024 * 1024
        while True:
            total = self.db.query_one("SELECT coalesce(sum(length(message) + 64), 0) s FROM logs")["s"]
            if total <= limit:
                break
            oldest = self.db.query("SELECT id FROM logs ORDER BY id LIMIT 10")
            if not oldest:
                break
            out["deleted_by_size"] += self.db.execute(
                "DELETE FROM logs WHERE id IN (%s)" % ",".join("?" * len(oldest)), [r["id"] for r in oldest]).rowcount
        return out
