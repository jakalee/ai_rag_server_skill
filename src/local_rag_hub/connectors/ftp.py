"""ftp family: SFTP (preferred), FTPS (explicit TLS) and plain FTP (warned, credentials blocked by default)."""
import datetime
import hashlib
import importlib.util
import io
import posixpath
import stat as statmod
from typing import Iterator
from urllib.parse import unquote, urlparse

from ..errors import CapabilityError, ConnectorError
from .base import Connector, DocRef, RawDocument


def _have(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


PLAIN_WARNING = "plain FTP is unencrypted: credentials and data are visible on the network; prefer SFTP or FTPS"


class Ftp(Connector):
    type = "ftp"
    origin = "ftp"

    @classmethod
    def capability(cls) -> dict:
        ok = _have("paramiko")
        return {"available": True, "requires": [], "note": "FTP/FTPS use the standard library; SFTP %s" % (
            "is available" if ok else "needs the optional package 'paramiko'")}

    def _url(self):
        p = urlparse(self.source["endpoint"])
        scheme = p.scheme.lower()
        default_port = {"ftp": 21, "ftps": 21, "sftp": 22}[scheme]
        return scheme, p.hostname, p.port or default_port, unquote(p.path) or "/"

    def _warnings(self):
        scheme = self._url()[0]
        return [PLAIN_WARNING] if scheme == "ftp" else []

    # ---- connections
    def _open(self):
        scheme, host, port, _ = self._url()
        cred = self.credential_json()
        if scheme == "sftp":
            if not (self.config.get("host_key_fingerprint") or self.config.get("known_hosts_path")):
                raise ConnectorError("SFTP needs a trusted host key: set config.host_key_fingerprint (SHA256:...) or "
                                     "config.known_hosts_path; unknown host keys are rejected")
            if self.ctx.sftp_factory is not None:
                return scheme, self.ctx.sftp_factory(host, port, cred, self.config)
            if not _have("paramiko"):
                raise CapabilityError("SFTP needs the optional package 'paramiko' (pip install paramiko)", ["paramiko"])
            return scheme, _paramiko_connect(host, port, cred, self.config)
        if scheme == "ftp" and cred and not self.config.get("allow_plain_ftp"):
            raise ConnectorError("refusing to send credentials over plain FTP: use ftps:// or sftp://, or set "
                                 "config.allow_plain_ftp=true if you accept the risk")
        tls = scheme == "ftps"
        if self.ctx.ftp_factory is not None:
            ftp = self.ctx.ftp_factory(host, port, tls)
        else:
            import ftplib
            ftp = ftplib.FTP_TLS() if tls else ftplib.FTP()
            ftp.connect(host, port, timeout=30)
        if cred:
            ftp.login(cred.get("username", ""), cred.get("password", ""))
        else:
            ftp.login()
        if tls:
            ftp.prot_p()
        return scheme, ftp

    def test_connection(self) -> dict:
        warnings = self._warnings()
        try:
            scheme, conn = self._open()
            self._close(scheme, conn)
        except (ConnectorError, CapabilityError) as e:
            return self.fail(str(e), status="error", warnings=warnings)
        except Exception as e:
            return self.fail("connection failed: %s" % type(e).__name__, status="unreachable", warnings=warnings)
        return self.ok("connected", warnings)

    @staticmethod
    def _close(scheme, conn):
        try:
            conn.close() if scheme == "sftp" else conn.quit()
        except Exception:
            pass

    # ---- listing
    def discover(self) -> Iterator[DocRef]:
        scheme, host, port, base = self._url()
        sch, conn = self._open()
        self._conn, self._scheme = conn, sch
        max_depth = int(self.config.get("max_depth", 8))
        self._paths = {}
        try:
            stack = [(base, 0)]
            while stack:
                path, depth = stack.pop()
                for name, is_dir, size, mod in self._list(path):
                    full = posixpath.join(path, name)
                    if is_dir:
                        if depth < max_depth:
                            stack.append((full, depth + 1))
                        continue
                    rel = full[len(base.rstrip("/")):].lstrip("/") or name
                    if not self.name_allowed(rel) or (size or 0) > self.max_bytes():
                        continue
                    loc = "%s://%s%s" % (scheme, host, full)
                    self._paths[loc] = full
                    signature = f"{size}:{mod}" if size is not None and mod is not None else ""
                    yield DocRef(location=loc, name=name, size=size, modified_at=mod, fingerprint=signature)
        finally:
            pass

    def _list(self, path):
        if self._scheme == "sftp":
            for a in self._conn.listdir_attr(path):
                yield a.filename, statmod.S_ISDIR(a.st_mode or 0), a.st_size, float(a.st_mtime) if a.st_mtime else None
            return
        for name, facts in self._conn.mlsd(path):
            t = facts.get("type", "")
            if t in ("cdir", "pdir") or name in (".", ".."):
                continue
            mod = None
            if facts.get("modify"):
                try:
                    mod = datetime.datetime.strptime(facts["modify"][:14], "%Y%m%d%H%M%S").replace(
                        tzinfo=datetime.timezone.utc).timestamp()
                except ValueError:
                    mod = None
            yield name, t == "dir", int(facts["size"]) if facts.get("size", "").isdigit() else None, mod

    def fetch(self, ref: DocRef) -> RawDocument:
        path = self._paths[ref.location]
        if self._scheme == "sftp":
            with self._conn.open(path, "rb") as f:
                data = f.read()
        else:
            buf = io.BytesIO()
            self._conn.retrbinary("RETR " + path, buf.write)
            data = buf.getvalue()
        return RawDocument(location=ref.location, name=ref.name, data=data, modified_at=ref.modified_at, origin="ftp",
                           meta={"size": len(data), "transport": self._scheme})

    def close(self):
        if getattr(self, "_conn", None):
            self._close(self._scheme, self._conn)
            self._conn = None


def _paramiko_connect(host, port, cred, cfg):
    """SFTP with host key verification (fingerprint or known_hosts). Not exercised against a real server in tests."""
    import base64
    import paramiko
    transport = paramiko.Transport((host, port))
    transport.connect(username=(cred or {}).get("username"), password=(cred or {}).get("password"))
    key = transport.get_remote_server_key()
    want = cfg.get("host_key_fingerprint")
    if want:
        got = "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")
        if got != want:
            transport.close()
            raise ConnectorError("SFTP host key does not match the configured fingerprint")
    else:
        keys = paramiko.HostKeys()
        keys.load(cfg["known_hosts_path"])
        if not keys.check(host, key):
            transport.close()
            raise ConnectorError("SFTP host key is not in known_hosts")
    return paramiko.SFTPClient.from_transport(transport)
