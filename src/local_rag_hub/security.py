"""Redaction, API keys and HTTP security headers."""
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

MASK = "***REDACTED***"

_SENSITIVE_EXACT = {
    "password", "passwd", "pwd", "secret", "token", "apikey", "api_key", "cookie", "cookies", "authorization",
    "connection_string", "connectionstring", "dsn", "private_key", "bearer", "access_token", "refresh_token",
    "client_secret", "session_id", "sessionid", "value", "secret_value",
}
_SENSITIVE_SUFFIX = ("_token", "_secret", "_password", "_passwd", "_apikey")


def _is_sensitive_key(key: str) -> bool:
    k = str(key).strip().lower().replace("-", "_")
    return k in _SENSITIVE_EXACT or k.endswith(_SENSITIVE_SUFFIX)


def redact(data: Any) -> Any:
    """Return a copy with secret-looking keys masked (recursive) and strings scrubbed."""
    if isinstance(data, dict):
        return {k: (MASK if _is_sensitive_key(k) and v not in (None, "") else redact(v)) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [redact(v) for v in data]
    if isinstance(data, str):
        return redact_text(data)
    return data


_TEXT_PATTERNS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"(?i)(cookie\s*:\s*)[^\r\n]+"), r"\1" + MASK),
    (re.compile(r"(?i)(authorization\s*[:=]\s*)(?:(?:bearer|basic|token)\s+)?[^\s,;\"']+"), r"\1" + MASK),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]{6,}"), r"\1 " + MASK),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?token|client[_-]?secret)\s*[:=]\s*[^\s&;,\"']+"),
     r"\1=" + MASK),
    # scheme length is bounded: an unbounded [a-z0-9+.-]* made this pattern quadratic on long text
    (re.compile(r"(?i)([a-z][a-z0-9+.\-]{0,20}://[^/\s:@]{1,200}:)[^@\s/]{1,500}(@)"), r"\1" + MASK + r"\2"),
    (re.compile(r"\bbot\d{5,}:[A-Za-z0-9_\-]+"), "bot" + MASK),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{20,}\b"), MASK),
]


def redact_text(text: str) -> str:
    out = text
    for pat, repl in _TEXT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def security_headers() -> Dict[str, str]:
    csp = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
           "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
    return {
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    }


# ------------------------------------------------------------------ API keys
SCOPES = ("read", "admin")


@dataclass(frozen=True)
class Principal:
    key_id: str
    name: str
    scope: str

    def allows(self, required: str) -> bool:
        if required == "read":
            return self.scope in ("read", "admin")
        return self.scope == "admin"


class ApiKeyManager:
    """Keeps only SHA-256 hashes of API keys; the plain key is returned once at creation."""

    def __init__(self, records: Optional[List[dict]] = None):
        self._records: Dict[str, dict] = {}
        for r in records or []:
            self._records[r["id"]] = dict(r)

    @staticmethod
    def _hash(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def create(self, name: str, scope: str) -> Tuple[str, str]:
        if scope not in SCOPES:
            raise ValueError("scope must be one of %s" % ", ".join(SCOPES))
        key_id = "key_" + secrets.token_hex(4)
        key = "lrh_%s_%s" % (scope, secrets.token_urlsafe(32))
        self._records[key_id] = {"id": key_id, "name": name, "scope": scope, "hash": self._hash(key),
                                 "created_at": time.time()}
        return key_id, key

    def authenticate(self, key: Optional[str]) -> Optional[Principal]:
        if not key:
            return None
        digest = self._hash(key)
        found = None
        for rec in self._records.values():           # compare all, constant time per record
            if hmac.compare_digest(rec["hash"], digest):
                found = rec
        return Principal(found["id"], found["name"], found["scope"]) if found else None

    def revoke(self, key_id: str) -> bool:
        return self._records.pop(key_id, None) is not None

    def has_admin(self) -> bool:
        return any(r["scope"] == "admin" for r in self._records.values())

    def export_hashes(self) -> List[dict]:
        return [dict(r) for r in self._records.values()]

    def list_public(self) -> List[dict]:
        return [{"id": r["id"], "name": r["name"], "scope": r["scope"], "created_at": r.get("created_at")}
                for r in self._records.values()]
