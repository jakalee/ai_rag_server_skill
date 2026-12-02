"""Administrator credentials, browser sessions and email challenges."""
import hashlib
import hmac
import re
import secrets
import time
import unicodedata
from email.message import EmailMessage

from .config import ConfigError
from .sources import ValidationError

IDLE = 30 * 60
ABSOLUTE = 12 * 3600
OTP_TTL = 600
OTP_ATTEMPTS = 5
OTP_COOLDOWN = 60
OTP_HOURLY = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS admins (
    name TEXT PRIMARY KEY, phc TEXT NOT NULL, recovery_email TEXT, smtp_channel TEXT, verified INTEGER DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS admin_sessions (
    digest TEXT PRIMARY KEY, name TEXT NOT NULL, csrf TEXT NOT NULL, created REAL NOT NULL, seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS auth_limits (
    key TEXT PRIMARY KEY, opened REAL NOT NULL, attempts INTEGER NOT NULL, blocked_until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS admin_otp (
    name TEXT NOT NULL, purpose TEXT NOT NULL, digest TEXT NOT NULL, issued REAL NOT NULL, attempts INTEGER NOT NULL,
    PRIMARY KEY (name, purpose));
"""


def username(value):
    name = unicodedata.normalize("NFKC", value).strip().casefold() if isinstance(value, str) else ""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{2,63}", name):
        raise ValidationError("username must be 3–64 letters, digits, dots, underscores or hyphens")
    return name


def password(value, name):
    common = {"password1234", "password123!", "changeme1234", "letmein123456", "administrator",
              "admin12345678", "123456789012", "qwerty123456", "localraghub123"}
    if (not isinstance(value, str) or not 12 <= len(value) <= 256 or len(set(value)) < 5 or
            value.casefold() in common | {name, name + "12345678", name + "1234567890"}):
        raise ValidationError("use a unique password of 12–256 characters")
    return value


class PasswordHasher:
    def __init__(self, backend):
        self.backend = backend
        try:
            if backend == "argon2-cffi":
                from argon2 import PasswordHasher as Argon2
                from argon2.exceptions import VerificationError, InvalidHashError
                impl = Argon2(time_cost=3, memory_cost=65536, parallelism=4)
                self.hash, self.verify_phc = impl.hash, impl.verify
                self.errors = (VerificationError, InvalidHashError)
            elif backend == "cryptography-argon2id":
                from cryptography.exceptions import InvalidKey
                from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

                def hash_phc(value):
                    return Argon2id(salt=secrets.token_bytes(16), length=32, iterations=3,
                                    lanes=4, memory_cost=65536).derive_phc_encoded(value.encode("utf-8"))

                self.hash = hash_phc
                self.verify_phc = lambda phc, value: Argon2id.verify_phc_encoded(value.encode("utf-8"), phc)
                self.errors = (InvalidKey, ValueError)
            else:
                raise ConfigError("unknown administrator password backend")
        except ImportError as exc:
            raise ConfigError("administrator password backend unavailable: " + backend) from exc
        self.dummy = self.hash(secrets.token_urlsafe(32))

    def verify(self, phc, value):
        try:
            return self.verify_phc(phc or self.dummy, value) is not False and bool(phc)
        except self.errors:
            return False


class AdminAuth:
    def __init__(self, db, backend, clock=time.time):
        self.db, self.backend, self.clock = db, backend, clock
        self.mail = None
        self._hasher = None
        self._otp_key = secrets.token_bytes(32)
        db.executescript(SCHEMA)

    @property
    def hasher(self):
        if self._hasher is None:
            self._hasher = PasswordHasher(self.backend)
        return self._hasher

    def configured(self):
        return bool(self.db.query_one("SELECT 1 FROM admins LIMIT 1"))

    def create(self, name, value):
        name = username(name)
        phc = self.hasher.hash(password(value, name))
        if not self.db.execute("INSERT OR IGNORE INTO admins(name,phc) VALUES (?,?)", (name, phc)).rowcount:
            raise ValidationError("administrator already exists")

    def bootstrap_credentials(self, name, value):
        """Accept the documented local bootstrap pair only while no administrator exists."""
        supplied_name = unicodedata.normalize("NFKC", name).strip().casefold() if isinstance(name, str) else ""
        supplied_value = value if isinstance(value, str) else ""
        return (not self.configured() and hmac.compare_digest(supplied_name, "admin")
                and hmac.compare_digest(supplied_value, "admin"))

    def bootstrap(self, name, value, new_value, peer):
        """Replace the ephemeral admin/admin bootstrap with a real hashed administrator."""
        if not self.bootstrap_credentials(name, value):
            return None
        phc = self.hasher.hash(password(new_value, "admin"))
        with self.db.transaction():
            if self.db.query_one("SELECT 1 FROM admins LIMIT 1"):
                return None
            self.db.execute("INSERT INTO admins(name,phc) VALUES ('admin',?)", (phc,))
        return self.login("admin", new_value, peer)

    def _set_password(self, name, phc):
        if not self.db.execute("UPDATE admins SET phc=?, generation=generation+1 WHERE name=?", (phc, name)).rowcount:
            raise ValidationError("administrator does not exist")
        self.revoke_all(name)
        self.db.execute("DELETE FROM admin_otp WHERE name=?", (name,))

    def reset(self, name, value):
        name = username(name)
        phc = self.hasher.hash(password(value, name))
        with self.db.transaction():
            self._set_password(name, phc)

    def change_password(self, name, current, value):
        row = self.db.query_one("SELECT phc FROM admins WHERE name=?", (name,))
        current = current if isinstance(current, str) and len(current) <= 256 else ""
        if not row or not self.hasher.verify(row["phc"], current):
            raise ValidationError("current password rejected")
        phc = self.hasher.hash(password(value, name))
        with self.db.transaction():
            check = self.db.query_one("SELECT phc FROM admins WHERE name=?", (name,))
            if not check or check["phc"] != row["phc"]:
                raise ValidationError("current password rejected")
            self._set_password(name, phc)

    @staticmethod
    def digest(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _limited(self, key, window, limit, cooldown=0, backoff=False, record=True):
        now = self.clock()
        row = self.db.query_one("SELECT * FROM auth_limits WHERE key=?", (key,))
        fresh = row and now - row["opened"] < window
        count = row["attempts"] if fresh else 0
        until = row["blocked_until"] if fresh else 0
        if now < until or (not backoff and count >= limit):
            return True
        if record:
            wait = min(900, 60 * 2 ** min(count + 1 - limit, 4)) if backoff and count + 1 >= limit else cooldown
            self.db.execute("INSERT OR REPLACE INTO auth_limits VALUES(?,?,?,?)",
                            (key, row["opened"] if fresh else now, count + 1, now + wait))
        return False

    def login(self, name, value, peer):
        try:
            name = username(name)
        except ValidationError:
            name = ""
        value = value if isinstance(value, str) and len(value) <= 256 else ""
        keys = [("login:peer:" + peer, 20), ("login:account:" + self.digest(name), 5)]
        with self.db.transaction():
            self.db.execute("DELETE FROM auth_limits WHERE opened<=?", (self.clock() - 3600,))
            if any(self._limited(k, 900, n, backoff=True, record=False) for k, n in keys):
                return None
            for key, limit in keys:
                self._limited(key, 900, limit, backoff=True)
        if not self.configured():
            return None
        row = self.db.query_one("SELECT phc,generation FROM admins WHERE name=?", (name,))
        if not self.hasher.verify(row["phc"] if row else None, value):
            return None
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = self.clock()
        with self.db.transaction():
            current = self.db.query_one("SELECT phc,generation FROM admins WHERE name=?", (name,))
            if not current or tuple(current) != tuple(row):
                return None
            self.db.execute("DELETE FROM auth_limits WHERE key=?", (keys[1][0],))
            self.db.execute("DELETE FROM admin_sessions WHERE seen<=? OR created<=?", (now - IDLE, now - ABSOLUTE))
            self.db.execute("INSERT INTO admin_sessions VALUES(?,?,?,?,?)", (self.digest(token), name, csrf, now, now))
        return token, csrf

    def session(self, token):
        if not token or len(token) > 128:
            return None
        now = self.clock()
        digest = self.digest(token)
        with self.db.transaction():
            row = self.db.query_one("SELECT * FROM admin_sessions WHERE digest=?", (digest,))
            if not row or now - row["seen"] >= IDLE or now - row["created"] >= ABSOLUTE:
                return None
            if now - row["seen"] >= 30:
                self.db.execute("UPDATE admin_sessions SET seen=? WHERE digest=?", (now, digest))
            return dict(row)

    def logout(self, token):
        self.db.execute("DELETE FROM admin_sessions WHERE digest=?", (self.digest(token),))

    def revoke_all(self, name):
        self.db.execute("UPDATE admins SET generation=generation+1 WHERE name=?", (name,))
        self.db.execute("DELETE FROM admin_sessions WHERE name=?", (name,))

    def recovery_status(self, name):
        row = self.db.query_one("SELECT recovery_email,smtp_channel,verified FROM admins WHERE name=?", (name,))
        email = row["recovery_email"] or ""
        return {"email_masked": (email[:1] + "***@" + email.split("@")[-1]) if email else "",
                "verified": bool(row["verified"]), "smtp_channel": row["smtp_channel"],
                "smtp_configured": bool(self._channel(row["smtp_channel"]))}

    def configure_recovery(self, name, address, channel_id, current, peer):
        row = self.db.query_one("SELECT phc FROM admins WHERE name=?", (name,))
        if not isinstance(current, str) or len(current) > 256 or not self.hasher.verify(row["phc"], current):
            raise ValidationError("current password rejected")
        if not isinstance(address, str) or len(address) > 254 or not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", address):
            raise ValidationError("valid recovery email required")
        if not self._channel(channel_id):
            raise ValidationError("select an email notification channel for SMTP")
        with self.db.transaction():
            self.db.execute("UPDATE admins SET recovery_email=?,smtp_channel=?,verified=0 WHERE name=? AND phc=?",
                            (address, channel_id, name, row["phc"]))
            self.db.execute("DELETE FROM admin_otp WHERE name=?", (name,))
        return self.issue(name, "verify", peer)

    def _channel(self, cid):
        from .config import is_loopback

        ch = self.mail.channels.get(cid) if self.mail and cid else None
        if not ch or ch["type"] != "email":
            return None
        cfg = ch["config"]
        return ch if cfg.get("security", "starttls") in ("starttls", "ssl") or is_loopback(cfg["host"]) else None

    def send(self, channel, address, subject, body):
        ch = self._channel(channel)
        if not ch:
            return False
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = ch["config"]["from"], address, subject
        msg.set_content(body)
        ok, _ = self.mail._deliver(ch, {"kind": "email", "message": msg})
        return ok

    def _otp_digest(self, name, purpose, code):
        return hmac.new(self._otp_key, f"{name}:{purpose}:{code}".encode(), "sha256").hexdigest()

    def issue(self, name, purpose, peer):
        try:
            name = username(name)
        except ValidationError:
            name = ""
        code = f"{secrets.randbelow(100_000_000):08d}"
        with self.db.transaction():
            account = "otp:" + purpose + ":account:" + self.digest(name)
            if self._limited("otp:" + purpose + ":peer:" + peer, 3600, OTP_HOURLY * 2):
                return None
            if self._limited(account, 3600, OTP_HOURLY, OTP_COOLDOWN):
                return None
            row = self.db.query_one("SELECT * FROM admins WHERE name=?", (name,))
            if not row or not row["recovery_email"] or (purpose == "reset" and not row["verified"]):
                return None
            self.db.execute("INSERT OR REPLACE INTO admin_otp VALUES(?,?,?,?,0)",
                            (name, purpose, self._otp_digest(name, purpose, code), self.clock()))
        return (row["smtp_channel"], row["recovery_email"], "Local RAG Hub verification code",
                f"Your one-time code is {code}. It expires in 10 minutes.")

    def confirm(self, name, purpose, code, new_password=None):
        try:
            name = username(name)
        except ValidationError:
            return False, None
        valid_code = isinstance(code, str) and bool(re.fullmatch(r"[0-9]{8}", code))
        with self.db.transaction():
            row = self.db.query_one("SELECT * FROM admin_otp WHERE name=? AND purpose=?", (name, purpose))
            if not row or row["attempts"] >= OTP_ATTEMPTS or self.clock() - row["issued"] >= OTP_TTL:
                return False, None
            if not valid_code or not hmac.compare_digest(row["digest"], self._otp_digest(name, purpose, code)):
                self.db.execute("UPDATE admin_otp SET attempts=attempts+1 WHERE name=? AND purpose=?", (name, purpose))
                return False, None
            account = self.db.query_one("SELECT * FROM admins WHERE name=?", (name,))
            notice = None
            if purpose == "reset":
                if not account["verified"]:
                    return False, None
                self._set_password(name, self.hasher.hash(password(new_password, name)))
                notice = (account["smtp_channel"], account["recovery_email"], "Local RAG Hub security alert",
                          "Your administrator password was reset and all browser sessions were revoked.")
            else:
                self.db.execute("UPDATE admins SET verified=1 WHERE name=?", (name,))
                self.db.execute("DELETE FROM admin_otp WHERE name=? AND purpose=?", (name, purpose))
            return True, notice
