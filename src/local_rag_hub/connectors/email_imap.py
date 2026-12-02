"""email: IMAP (read-only). A subject/from/body filter is mandatory: an unfiltered mailbox is never collected."""
import datetime
import email
import imaplib
import hashlib
import ssl
import logging
import re
from email import policy
from email.utils import parseaddr, parsedate_to_datetime
from typing import Iterator, List, Optional, Set

from ..errors import AuthError, ConnectorError, FilterRequired
from .base import Connector, DocRef, RawDocument

log = logging.getLogger("local_rag_hub.email")
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
BLOCKED_ATTACHMENT_EXT = {"exe", "dll", "bat", "cmd", "com", "scr", "msi", "js", "jse", "vbs", "vbe", "ps1", "jar", "lnk",
                          "hta", "reg", "sh"}
FIELDS = (("subject", "SUBJECT"), ("from", "FROM"), ("body", "BODY"))


def _imap_date(iso: str) -> str:
    try:
        d = datetime.date.fromisoformat(iso)
    except ValueError:
        raise ConnectorError("invalid date %r (use YYYY-MM-DD)" % iso)
    return "%02d-%s-%04d" % (d.day, MONTHS[d.month - 1], d.year)


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return cleaned[:120] or "message"


class Email(Connector):
    type = "email"
    origin = "email"

    # ---- config
    def _filters(self) -> dict:
        f = self.config.get("filters") or {}
        return {k: [str(x) for x in (f.get(k) or []) if str(x).strip()] for k, _ in FIELDS}

    def _require_filters(self) -> dict:
        f = self._filters()
        if not any(f.values()):
            raise FilterRequired("email collection needs at least one subject/from/body filter: refusing to collect "
                                 "the whole mailbox")
        for kws in f.values():
            for kw in kws:
                if re.search(r"[\r\n\x00]", kw):
                    raise ConnectorError("invalid filter keyword: control characters are not allowed")
        return f

    def _date_criteria(self) -> List[str]:
        out = []
        if self.config.get("since"):
            out += ["SINCE", _imap_date(self.config["since"])]
        if self.config.get("before"):
            out += ["BEFORE", _imap_date(self.config["before"])]
        return out

    # ---- connection
    def _connect(self):
        cred = self.credential_json()
        if not cred or cred.get("username") is None or cred.get("password") is None:
            raise ConnectorError("email source needs a credential with username and password")
        host = self.source["endpoint"]
        use_ssl = self.config.get("ssl", True)
        port = int(self.config.get("port") or (993 if use_ssl else 143))
        if self.ctx.imap_factory:
            conn = self.ctx.imap_factory(host, port, use_ssl)
        else:
            conn = (imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=20)
                    if use_ssl else imaplib.IMAP4(host, port, timeout=20))
        try:
            conn.login(cred["username"], cred["password"])
        except imaplib.IMAP4.error as exc:
            self._logout(conn)
            raise AuthError("IMAP authorization failed") from exc
        typ, _ = conn.select(self.config.get("folder", "INBOX"), readonly=True)
        if typ != "OK":
            raise ConnectorError("cannot open folder %s" % self.config.get("folder", "INBOX"))
        return conn

    def test_connection(self) -> dict:
        try:
            self._require_filters()
        except FilterRequired as e:
            return self.fail(str(e), status="filter_required")
        except ConnectorError as e:
            return self.fail("invalid filter: %s" % e, status="invalid_filter")
        try:
            conn = self._connect()
            conn.logout()
        except ConnectorError as e:
            return self.fail(str(e), status="error")
        except Exception as e:
            return self.fail("IMAP connection failed: %s" % type(e).__name__, status="unreachable")
        warnings = [] if self.config.get("ssl", True) else ["IMAP without SSL sends the password in clear text"]
        return self.ok("IMAP login and folder selection succeeded", warnings)

    # ---- search
    def _search(self, conn, field_name: str, keyword: str) -> Set[int]:
        dates = self._date_criteria()
        try:
            keyword.encode("ascii")
            criteria = [field_name, _quote(keyword)] + dates
            typ, data = conn.uid("SEARCH", "CHARSET", "US-ASCII", *criteria) if hasattr(conn, "uid") else conn.search(None, *criteria)
        except UnicodeEncodeError:
            conn.literal = keyword.encode("utf-8")           # sent as an IMAP literal, never interpolated into the command
            typ, data = (conn.uid("SEARCH", "CHARSET", "UTF-8", *dates, field_name) if hasattr(conn, "uid")
                         else conn.search("UTF-8", *(dates + [field_name])))
        if typ != "OK":
            raise ConnectorError("IMAP SEARCH failed")
        raw = data[0].decode("ascii", "ignore") if data and data[0] else ""
        return {int(x) for x in raw.split() if x.isdigit()}

    def _matching(self, conn) -> List[int]:
        f = self._require_filters()
        result: Optional[Set[int]] = None
        for key, imap_field in FIELDS:
            if not f[key]:
                continue
            hits: Set[int] = set()
            for kw in f[key]:
                hits |= self._search(conn, imap_field, kw)
            result = hits if result is None else result & hits
        cap = int(self.config.get("max_messages", 500))
        matches = sorted(result or [])
        self.complete_inventory = len(matches) <= cap
        return matches[:cap]

    # ---- inventory and attachment cache
    @staticmethod
    def _logout(conn):
        try:
            conn.logout()
        except (OSError, imaplib.IMAP4.error):
            pass

    def close(self):
        if getattr(self, "_conn", None):
            self._logout(self._conn)
            self._conn = None

    def _load(self, index, immutable):
        conn = self._conn
        if hasattr(conn, "uid"):
            typ, data = conn.uid("FETCH", str(index), f"(BODY.PEEK[]<0.{self.max_bytes() + 1}>)")
        else:
            typ, data = conn.fetch(str(index), "(RFC822)")
        if typ != "OK" or not data or not isinstance(data[0], tuple):
            raise ConnectorError("IMAP inventory changed or the message could not be read")
        payload = data[0][1]
        if len(payload) > self.max_bytes():
            raise ConnectorError("IMAP message exceeds the size limit")
        msg = email.message_from_bytes(payload, policy=policy.default)
        mid = (msg.get("Message-ID") or str(index)).strip().strip("<>")
        signature = immutable or hashlib.sha256(payload).hexdigest()
        base = f"imap://{self.source['endpoint']}/{self.config.get('folder', 'INBOX')}#{mid}"
        if immutable:
            base += "/" + immutable
        subject = str(msg.get("Subject") or "(no subject)")
        sender = parseaddr(str(msg.get("From") or ""))[1] or str(msg.get("From") or "")
        try:
            modified = parsedate_to_datetime(str(msg["Date"])).timestamp() if msg.get("Date") else None
        except (TypeError, ValueError):
            modified = None
        meta = {"subject": subject, "from": sender, "message_id": mid}
        body = msg.get_body(preferencelist=("plain", "html"))
        docs = []
        if body is not None:
            ext = "html" if body.get_content_subtype() == "html" else "txt"
            name = f"{_safe_filename(subject)}.{ext}"
            if self.name_allowed(name):
                docs.append(("body", RawDocument(base, name, body.get_content().encode("utf-8"), title=subject,
                                                modified_at=modified, author=sender, origin="email", meta=meta)))
        att_types = {t.lower().lstrip(".") for t in (self.config.get("attachment_types") or [])} - BLOCKED_ATTACHMENT_EXT
        for part, att in enumerate(msg.iter_attachments()):
            fname = att.get_filename()
            if not fname or fname.rsplit(".", 1)[-1].lower() not in att_types:
                continue
            content = att.get_payload(decode=True) or b""
            if len(content) > self.max_bytes():
                continue
            label = _safe_filename(fname)
            suffix = f"{part}/{label}" if immutable else label
            docs.append((str(part), RawDocument(f"{base}/att/{suffix}", label, content, title=label,
                                                modified_at=modified, author=sender, origin="email",
                                                meta={**meta, "attachment": True})))
        refs = []
        for part, doc in docs:
            self._docs[doc.location] = doc
            refs.append(DocRef(doc.location, doc.name, len(doc.data), modified, f"{signature}:{part}",
                               {"id": index, "immutable": immutable}))
        return refs

    def discover(self) -> Iterator[DocRef]:
        self._require_filters()
        self._conn = self._connect()
        self._docs = {}
        conn = self._conn
        validity = None
        if hasattr(conn, "uid"):
            _, info = conn.response("UIDVALIDITY")
            if info and info[0]:
                validity = info[0].decode("ascii")
        config_sig = hashlib.sha256(repr((self.source["endpoint"], self.config, self.source.get("file_types"),
                                         self.source.get("include"), self.source.get("exclude"))).encode()).hexdigest()
        for index in self._matching(conn):
            immutable = f"{validity}-{index}" if validity else ""
            key = config_sig + ":" + immutable
            cached = self.inventory("imap", key) if immutable else {}
            if "refs" in cached:
                yield from (DocRef(**entry) for entry in cached["refs"])
            else:
                refs = self._load(index, immutable)
                if immutable:
                    self.save_inventory("imap", key, {"refs": [vars(ref) for ref in refs]})
                yield from refs

    def fetch(self, ref: DocRef) -> RawDocument:
        if ref.location not in self._docs:
            self._load(ref.extra["id"], ref.extra["immutable"])
        if ref.location not in self._docs:
            raise ConnectorError("IMAP document changed after discovery")
        return self._docs[ref.location]
