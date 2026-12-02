"""Notifications: webhook / email (SMTP) / Telegram with triggers, severity, dedupe, cooldown, rate limit, retry, dry-run.

Payloads carry job metadata and counts only: never secrets, document text or mail content.
"""
import hashlib
import hmac
import json
import re
import secrets
import smtplib
import ssl
import time
from email.message import EmailMessage
from typing import Callable, List, Optional
from urllib.parse import urlparse

import httpx

from .db import Database, jdump, jload
from .security import MASK, redact, redact_text
from .sources import ValidationError, _find_secret_keys

SEVERITIES = ("info", "warning", "error")
EVENT_TYPES = ("succeeded", "partial", "failed", "auth_expired", "disk_low", "source_changed", "verification_failed",
               "recovered", "watchdog_failed")
DEFAULT_TRIGGERS = ["failed", "partial", "auth_expired", "disk_low", "verification_failed", "recovered"]
CHANNEL_TYPES = ("webhook", "email", "telegram")
SENSITIVE_SOURCE_TYPES = ("email", "sql")
FAILURE_TYPES = ("failed", "partial", "auth_expired", "verification_failed")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean(text, limit: int) -> str:
    out = _CTRL.sub("", redact_text(str(text)))
    return out if len(out) <= limit else out[: limit - 1] + "…"


def build_payload(event: dict, now: Optional[float] = None, grouped_count: Optional[int] = None) -> dict:
    """Whitelist of fields that may leave the machine."""
    error = event.get("error")
    if error and event.get("source_type") in SENSITIVE_SOURCE_TYPES:
        error = "details withheld for sensitive source types; see the job log"
    payload = {
        "app": "local-rag-hub", "type": event.get("type"), "severity": event.get("severity"),
        "source": {"id": event.get("source_id"), "name": _clean(event.get("source_name", ""), 120)},
        "job_id": event.get("job_id"), "summary": _clean(event.get("summary", ""), 300),
        "stats": {k: v for k, v in (event.get("stats") or {}).items()
                  if isinstance(v, (int, float)) and not isinstance(v, bool)},
        "error": _clean(error, 300) if error else None,
        "timestamp": int(time.time() if now is None else now)}
    if grouped_count and grouped_count > 1:
        payload["grouped_count"] = grouped_count
    return payload


def _normalise_error(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\d+", "#", (text or "").lower())).strip()


class ChannelRepo:
    def __init__(self, db: Database, credentials=None):
        self.db, self.credentials = db, credentials

    # ---- validation
    def _cred_exists(self, cid) -> bool:
        return self.credentials is None or self.credentials.exists(cid)

    def _validate(self, d: dict, exclude_id=None) -> dict:
        name = (d.get("name") or "").strip()
        if not name or len(name) > 120:
            raise ValidationError("channel name is required (max 120 chars)")
        d["name"] = name
        if d.get("type") not in CHANNEL_TYPES:
            raise ValidationError("type must be one of: %s" % ", ".join(CHANNEL_TYPES))
        trig = d.get("triggers")
        if not isinstance(trig, list) or not trig or any(t not in EVENT_TYPES for t in trig):
            raise ValidationError("triggers must be a non-empty subset of: %s" % ", ".join(EVENT_TYPES))
        if d.get("min_severity") not in SEVERITIES:
            raise ValidationError("min_severity must be one of: %s" % ", ".join(SEVERITIES))
        for key, lo, hi in (("cooldown_sec", 0, 86400 * 7), ("rate_limit_per_hour", 1, 10000), ("retries", 0, 10)):
            v = d.get(key)
            if not isinstance(v, int) or isinstance(v, bool) or not (lo <= v <= hi):
                raise ValidationError("%s must be an integer between %d and %d" % (key, lo, hi))
        cfg = d.get("config")
        if not isinstance(cfg, dict):
            raise ValidationError("config must be an object")
        leaks = _find_secret_keys({k: v for k, v in cfg.items() if not k.endswith("_credential_id")})
        if leaks:
            raise ValidationError("secrets must not be stored in config (%s): use credentials" % ", ".join(leaks))
        for hname in (cfg.get("headers") or {}):
            if re.search(r"auth|token|secret|key|cookie|password", str(hname), re.I):
                raise ValidationError("header %r looks secret: use bearer_credential_id/hmac_credential_id" % hname)
        for key in ("credential_id",):
            if d.get(key) and not self._cred_exists(d[key]):
                raise ValidationError("credential_id %s does not exist" % d[key])
        for key in ("bearer_credential_id", "hmac_credential_id"):
            if cfg.get(key) and not self._cred_exists(cfg[key]):
                raise ValidationError("%s %s does not exist" % (key, cfg[key]))
        t = d["type"]
        if t == "webhook":
            if not re.match(r"^https?://[^/\s]+", str(cfg.get("url", ""))):
                raise ValidationError("webhook config.url must be an http(s) URL")
        elif t == "email":
            if not cfg.get("host"):
                raise ValidationError("email config.host is required")
            if not _EMAIL_RE.match(str(cfg.get("from", ""))):
                raise ValidationError("email config.from must be an address")
            to = cfg.get("to")
            if not isinstance(to, list) or not to or not all(_EMAIL_RE.match(str(a)) for a in to):
                raise ValidationError("email config.to must be a non-empty list of addresses")
            if cfg.get("security", "starttls") not in ("starttls", "ssl", "none"):
                raise ValidationError("email config.security must be starttls, ssl or none")
        elif t == "telegram":
            if not str(cfg.get("chat_id", "")).strip():
                raise ValidationError("telegram config.chat_id is required")
            if not d.get("credential_id"):
                raise ValidationError("telegram needs a credential holding the bot token")
        dup = self.db.query_one("SELECT id FROM channels WHERE name=?", (d["name"],))
        if dup and dup["id"] != exclude_id:
            raise ValidationError("a channel named %r already exists" % d["name"])
        return d

    @staticmethod
    def _warnings(d: dict) -> List[str]:
        w, cfg = [], d.get("config") or {}
        if d["type"] == "webhook" and str(cfg.get("url", "")).lower().startswith("http://"):
            w.append("webhook URL is not HTTPS: use HTTPS so payloads and tokens are encrypted in transit")
        if d["type"] == "email" and cfg.get("security", "starttls") == "none":
            w.append("SMTP without TLS sends mail and password in clear text")
        return w

    def _to_dict(self, r) -> dict:
        d = {"id": r["id"], "name": r["name"], "type": r["type"], "enabled": bool(r["enabled"]),
             "config": jload(r["config"], {}), "credential_id": r["credential_id"], "triggers": jload(r["triggers"], []),
             "min_severity": r["min_severity"], "cooldown_sec": r["cooldown_sec"],
             "rate_limit_per_hour": r["rate_limit_per_hour"], "retries": r["retries"], "created_at": r["created_at"]}
        d["warnings"] = self._warnings(d)
        return d

    # ---- CRUD
    def create(self, data: dict) -> dict:
        d = {"enabled": True, "triggers": list(DEFAULT_TRIGGERS), "min_severity": "info", "cooldown_sec": 900,
             "rate_limit_per_hour": 30, "retries": 2, "config": {}, "credential_id": None}
        d.update(data)
        self._validate(d)
        cid = "ch_" + secrets.token_hex(4)
        self.db.execute("INSERT INTO channels(id,name,type,enabled,config,credential_id,triggers,min_severity,cooldown_sec,"
                        "rate_limit_per_hour,retries,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, d["name"], d["type"], 1 if d["enabled"] else 0, jdump(d["config"]), d["credential_id"],
                         jdump(d["triggers"]), d["min_severity"], d["cooldown_sec"], d["rate_limit_per_hour"], d["retries"],
                         time.time()))
        return self.get(cid)

    def get(self, cid: str) -> Optional[dict]:
        r = self.db.query_one("SELECT * FROM channels WHERE id=?", (cid,))
        return self._to_dict(r) if r else None

    def list(self) -> List[dict]:
        return [self._to_dict(r) for r in self.db.query("SELECT * FROM channels ORDER BY created_at, id")]

    def update(self, cid: str, patch: dict) -> dict:
        cur = self.get(cid)
        if cur is None:
            raise KeyError(cid)
        d = dict(cur)
        d.update({k: v for k, v in patch.items() if k in ("name", "type", "enabled", "config", "credential_id", "triggers",
                                                          "min_severity", "cooldown_sec", "rate_limit_per_hour", "retries")})
        self._validate(d, exclude_id=cid)
        self.db.execute("UPDATE channels SET name=?,type=?,enabled=?,config=?,credential_id=?,triggers=?,min_severity=?,"
                        "cooldown_sec=?,rate_limit_per_hour=?,retries=? WHERE id=?",
                        (d["name"], d["type"], 1 if d["enabled"] else 0, jdump(d["config"]), d["credential_id"],
                         jdump(d["triggers"]), d["min_severity"], d["cooldown_sec"], d["rate_limit_per_hour"], d["retries"], cid))
        return self.get(cid)

    def delete(self, cid: str) -> None:
        self.db.execute("DELETE FROM channels WHERE id=?", (cid,))


def _default_smtp(host: str, port: int, security: str):
    if security == "ssl":
        return smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=20)
    smtp = smtplib.SMTP(host, port, timeout=20)
    if security == "starttls":
        smtp.starttls(context=ssl.create_default_context())
    return smtp


class NotificationService:
    def __init__(self, db: Database, channels: ChannelRepo, credentials, http_factory: Optional[Callable] = None,
                 smtp_factory: Optional[Callable] = None, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.time):
        self.db, self.channels, self.credentials = db, channels, credentials
        self.http_factory = http_factory or (lambda verify=True, timeout=10.0: httpx.Client(verify=verify, timeout=timeout))
        self.smtp_factory, self.sleep, self.now = smtp_factory or _default_smtp, sleep, now

    # ------------------------------------------------------------------ request construction (shared by dry-run)
    def _secret_json(self, cid: Optional[str]) -> Optional[dict]:
        if not cid:
            return None
        raw = self.credentials.get_secret(cid)
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"token": raw}
        except ValueError:
            return {"token": raw}

    def _build_request(self, ch: dict, payload: dict) -> dict:
        cfg, t = ch["config"], ch["type"]
        if t == "webhook":
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "LocalRAGHub/0.1"}
            headers.update(cfg.get("headers") or {})
            if cfg.get("bearer_credential_id"):
                token = (self._secret_json(cfg["bearer_credential_id"]) or {}).get("token") or \
                    self.credentials.get_secret(cfg["bearer_credential_id"])
                headers["Authorization"] = "Bearer " + token
            if cfg.get("hmac_credential_id"):
                secret = self.credentials.get_secret(cfg["hmac_credential_id"])
                ts = str(int(self.now()))
                headers["X-LRH-Timestamp"] = ts
                headers["X-LRH-Signature"] = "sha256=" + hmac.new(secret.encode("utf-8"), ts.encode() + b"." + body,
                                                                   hashlib.sha256).hexdigest()
            return {"kind": "http", "method": "POST", "url": cfg["url"], "headers": headers, "content": body, "body": payload}
        if t == "telegram":
            token = self.credentials.get_secret(ch["credential_id"]).strip()
            lines = ["[%s] %s - %s" % (payload["severity"], payload["type"], payload["source"]["name"]), payload["summary"]]
            if payload.get("error"):
                lines.append("error: %s" % payload["error"])
            if payload.get("grouped_count"):
                lines.append("(%d similar events grouped)" % payload["grouped_count"])
            body = {"chat_id": str(cfg["chat_id"]), "text": _clean("\n".join(lines), 4096),
                    "disable_web_page_preview": True}                 # no parse_mode: text is never interpreted as markup
            return {"kind": "http", "method": "POST", "url": "https://api.telegram.org/bot%s/sendMessage" % token,
                    "headers": {"Content-Type": "application/json"}, "content": json.dumps(body, ensure_ascii=False).encode("utf-8"),
                    "body": body}
        msg = EmailMessage()
        msg["Subject"] = _clean("[LRH][%s] %s: %s" % (payload["severity"], payload["type"], payload["source"]["name"]), 200)
        msg["From"], msg["To"] = cfg["from"], ", ".join(cfg["to"])
        text = "%s\n\nsource: %s\njob: %s\nstats: %s\n" % (payload["summary"], payload["source"]["name"], payload["job_id"],
                                                         json.dumps(payload["stats"]))
        if payload.get("error"):
            text += "error: %s\n" % payload["error"]
        if payload.get("grouped_count"):
            text += "grouped events: %d\n" % payload["grouped_count"]
        msg.set_content(text)
        return {"kind": "email", "message": msg, "body": {"subject": msg["Subject"], "to": cfg["to"]}}

    @staticmethod
    def _describe(req: dict) -> dict:
        """Redacted view of a request (dry-run output)."""
        if req["kind"] == "email":
            return {"method": "SMTP", "url": "smtp", "headers": {}, "body": redact(req["body"])}
        headers = {k: (MASK if re.search(r"auth|token|secret|signature|key|cookie", k, re.I) else v)
                   for k, v in req["headers"].items()}
        return {"method": req["method"], "url": redact_text(req["url"]), "headers": headers, "body": redact(req["body"])}

    # ------------------------------------------------------------------ delivery
    def _deliver(self, ch: dict, req: dict):
        """One attempt. Returns (ok, detail) with a detail string that never contains secrets."""
        try:
            if req["kind"] == "email":
                cfg = ch["config"]
                smtp = self.smtp_factory(cfg["host"], int(cfg.get("port", 587)), cfg.get("security", "starttls"))
                try:
                    cred = self._secret_json(ch.get("credential_id"))
                    if cred and cred.get("username") is not None:
                        smtp.login(cred["username"], cred.get("password", ""))
                    smtp.send_message(req["message"])
                finally:
                    try:
                        smtp.quit()
                    except Exception:
                        pass
                return True, "smtp ok"
            client = self.http_factory(verify=True, timeout=10.0)
            resp = client.post(req["url"], content=req["content"], headers=req["headers"])
            if 200 <= resp.status_code < 300:
                return True, "HTTP %d" % resp.status_code
            return False, "HTTP %d" % resp.status_code
        except Exception as e:
            return False, "%s" % type(e).__name__                    # type only: exception text may contain URLs/tokens

    def _log(self, ch_id, event, status, attempts, dedupe_key, detail, suppressed=0):
        self.db.execute("INSERT INTO notification_log(channel_id, ts, event, severity, dedupe_key, status, attempts, "
                        "suppressed, detail) VALUES(?,?,?,?,?,?,?,?,?)",
                        (ch_id, self.now(), event.get("type"), event.get("severity"), dedupe_key, status, attempts,
                         suppressed, redact_text(str(detail))[:500]))

    def notify(self, event: dict) -> List[dict]:
        etype = event.get("type")
        sev_rank = SEVERITIES.index(event.get("severity", "info")) if event.get("severity") in SEVERITIES else 0
        key = "%s:%s:%s" % (event.get("source_id"), etype,
                            hashlib.sha1(_normalise_error(event.get("error")).encode("utf-8")).hexdigest()[:12])
        results = []
        for ch in self.channels.list():
            if not ch["enabled"] or etype not in ch["triggers"] or sev_rank < SEVERITIES.index(ch["min_severity"]):
                continue
            now = self.now()
            grouped = 1
            if etype != "recovered":
                last = self.db.query_one("SELECT * FROM notification_log WHERE channel_id=? AND dedupe_key=? AND status='sent' "
                                         "ORDER BY id DESC LIMIT 1", (ch["id"], key))
                if last and now - last["ts"] < ch["cooldown_sec"]:
                    self.db.execute("UPDATE notification_log SET suppressed = suppressed + 1 WHERE id=?", (last["id"],))
                    self._log(ch["id"], event, "suppressed", 0, key, "same event inside the cooldown window")
                    results.append({"channel_id": ch["id"], "status": "suppressed", "attempts": 0})
                    continue
                grouped = 1 + (last["suppressed"] if last else 0)
            sent_last_hour = self.db.query_one("SELECT count(*) c FROM notification_log WHERE channel_id=? AND status='sent' "
                                               "AND ts >= ?", (ch["id"], now - 3600))["c"]
            if sent_last_hour >= ch["rate_limit_per_hour"]:
                self._log(ch["id"], event, "rate_limited", 0, key, "rate limit of %d per hour reached" % ch["rate_limit_per_hour"])
                results.append({"channel_id": ch["id"], "status": "rate_limited", "attempts": 0})
                continue
            req = self._build_request(ch, build_payload(event, now=now, grouped_count=grouped))
            attempts, ok, detail = 0, False, ""
            for attempt in range(ch["retries"] + 1):
                attempts = attempt + 1
                ok, detail = self._deliver(ch, req)
                if ok:
                    break
                if attempt < ch["retries"]:
                    self.sleep(0.5 * (2 ** attempt))
            status = "sent" if ok else "failed"
            self._log(ch["id"], event, status, attempts, key, detail)
            if ok and etype == "recovered":
                self.db.execute("UPDATE notification_log SET status='cleared' WHERE channel_id=? AND status='sent' "
                                "AND dedupe_key LIKE ?", (ch["id"], "%s:%%" % event.get("source_id")))
                self._log(ch["id"], event, "sent", attempts, key, detail)      # keep the recovery itself on record
                self.db.execute("DELETE FROM notification_log WHERE id=(SELECT id FROM notification_log WHERE channel_id=? "
                                "AND event='recovered' AND status='cleared' ORDER BY id DESC LIMIT 1)", (ch["id"],))
            results.append({"channel_id": ch["id"], "status": status, "attempts": attempts, "detail": detail})
        return results

    # ------------------------------------------------------------------ test sends
    def send_test(self, channel_id: str, dry_run: bool = True) -> dict:
        ch = self.channels.get(channel_id)
        if ch is None:
            raise KeyError(channel_id)
        event = {"type": "test", "severity": "info", "source_id": "-", "source_name": "(test)", "job_id": None,
                 "summary": "Test notification from Local RAG Hub", "stats": {}, "error": None}
        req = self._build_request(ch, build_payload(event, now=self.now()))
        if dry_run:
            self._log(ch["id"], event, "dry_run", 0, "test", "dry run: nothing was sent")
            return {"dry_run": True, "status": "dry_run", "channel_id": ch["id"], "request": self._describe(req)}
        ok, detail = self._deliver(ch, req)
        self._log(ch["id"], event, "test_sent" if ok else "failed", 1, "test", detail)
        return {"dry_run": False, "status": "sent" if ok else "failed", "channel_id": ch["id"], "detail": detail}
