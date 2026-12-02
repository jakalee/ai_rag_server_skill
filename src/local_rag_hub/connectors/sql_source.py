"""sql: read-only SELECT query or table/view. The DSN lives only in the CredentialStore and is never echoed."""
import datetime
import importlib.util
import re
import sqlite3
from pathlib import Path
from typing import Iterator, List
from urllib.parse import quote, urlparse

from ..errors import CapabilityError, ConnectorError
from ..security import redact_text
from ..sources import validate_sql_query
from .base import Connector, DocRef, RawDocument


def _have(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _quote_ident(name: str) -> str:
    return ".".join('"%s"' % part.replace('"', '""') for part in name.split("."))


class SqlSource(Connector):
    type = "sql"
    origin = "sql"

    # ---- DSN handling (never logged)
    def _dsn(self) -> str:
        cid = self.source.get("credential_id")
        if not cid or self.ctx.credentials is None:
            raise ConnectorError("sql source needs a credential holding the DSN")
        return self.ctx.credentials.get_secret(cid)

    def _scheme(self) -> str:
        return urlparse(self._dsn()).scheme.lower()

    def driver_available(self) -> bool:
        scheme = self._scheme()
        if scheme == "sqlite":
            return True
        return _have("psycopg") if scheme in ("postgresql", "postgres") else _have("pyodbc") if scheme in ("mssql", "odbc") \
            else False

    def _connect(self):
        dsn = self._dsn()
        scheme = urlparse(dsn).scheme.lower()
        if scheme == "sqlite":
            path = dsn[len("sqlite:///"):]
            if not path:
                raise ConnectorError("sqlite DSN needs a path: sqlite:///C:/path/to/file.db")
            uri = Path(path).resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            conn.execute("PRAGMA query_only=ON")
            return conn
        if scheme in ("postgresql", "postgres"):
            if not _have("psycopg"):
                raise CapabilityError("PostgreSQL needs the optional package 'psycopg'", ["psycopg"])
            import psycopg
            conn = psycopg.connect(dsn)
            conn.read_only = True
            return conn
        if scheme in ("mssql", "odbc"):
            if not _have("pyodbc"):
                raise CapabilityError("ODBC/SQL Server needs the optional package 'pyodbc'", ["pyodbc"])
            import pyodbc
            return pyodbc.connect(dsn.split("://", 1)[1], readonly=True, timeout=20)
        raise ConnectorError("unsupported DSN scheme %r (supported: sqlite, postgresql, odbc)" % scheme)

    # ---- query construction
    def _select(self) -> str:
        cfg = self.config
        if cfg.get("query"):
            q = validate_sql_query(cfg["query"])             # re-validated on every run
            return q
        if cfg.get("table"):
            if not re.match(r"^[A-Za-z_][\w.]{0,127}$", str(cfg["table"])):
                raise ConnectorError("invalid table/view name")
            return "SELECT * FROM %s" % _quote_ident(cfg["table"])
        raise ConnectorError("sql source needs config.query or config.table")

    def _label(self) -> str:
        return self.config.get("table") or "query"

    def test_connection(self) -> dict:
        try:
            conn = self._connect()
            try:
                cur = conn.cursor()
                cur.execute("SELECT * FROM (%s) AS t" % self._select().rstrip(";"))
                rows = cur.fetchmany(5)
            finally:
                conn.close()
        except (ConnectorError, CapabilityError) as e:
            return self.fail(redact_text(str(e)), status="error")
        except Exception as e:
            return self.fail("query failed: %s" % type(e).__name__, status="error")
        return self.ok("read-only query succeeded", rows_sampled=len(rows))

    # ---- inventory reads only identifying columns
    def _columns(self):
        key = self.config.get("id_column")
        revision = self.config.get("version_column") or self.config.get("modified_column")
        if not revision and self.config.get("watermark_mode") == "append_only":
            revision = self.config.get("watermark_column")
        for name in (key, revision):
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name):
                raise ConnectorError("SQL indexing requires id_column and a version/modified column or an append-only watermark")
        return key, revision

    def _mark(self):
        return "%s" if self._scheme() in ("postgresql", "postgres") else "?"

    def _location(self, key):
        return f"sql://{self.source.get('id', 'source')}/{quote(self._label(), safe='')}/{quote(str(key), safe='')}"

    @staticmethod
    def _modified(value):
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return datetime.datetime.fromisoformat(value).timestamp()
            except ValueError:
                pass
        return None

    def discover(self) -> Iterator[DocRef]:
        source = self._select()
        ident, version = self._columns()
        i, v = _quote_ident(ident), _quote_ident(version)
        cap = int(self.config.get("max_rows", 10000))
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT {i}, {v} FROM ({source}) AS t ORDER BY {i}")
            self.complete_inventory = True
            previous = None
            for n, (key, revision) in enumerate(cur):
                if n >= cap:
                    self.complete_inventory = False
                    break
                if key is None or revision is None or key == previous:
                    raise ConnectorError("SQL source needs a unique immutable key and a non-null revision")
                previous = key
                yield DocRef(self._location(key), f"{key}.txt", modified_at=self._modified(revision),
                             fingerprint=str(revision), extra={"key": key})
        finally:
            conn.close()

    def fetch(self, ref: DocRef) -> RawDocument:
        ident, version = self._columns()
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT * FROM ({self._select()}) AS t WHERE {_quote_ident(ident)}={self._mark()}", (ref.extra["key"],))
            rows = cur.fetchmany(2)
            if len(rows) != 1:
                raise ConnectorError("SQL document changed after discovery")
            cols = [d[0] for d in cur.description]
            rec = dict(zip(cols, rows[0]))
        finally:
            conn.close()
        if str(rec[version]) != ref.fingerprint:
            raise ConnectorError("SQL document changed after discovery")
        text_cols = self.config.get("text_columns") or [c for c in cols if c not in (ident, version)]
        body = "\n".join(f"{column}: {rec[column]}" for column in text_cols if rec.get(column) not in (None, ""))
        title = str(rec.get(self.config.get("title_column")) or "")
        return RawDocument(ref.location, ref.name, body.encode("utf-8"), title=title, modified_at=ref.modified_at,
                           origin="sql", meta={"table": self._label()})
