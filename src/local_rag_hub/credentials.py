"""CredentialStore: secrets live only in a backend (DPAPI file or memory); the database keeps credential ids."""
import base64
import ctypes
import json
import os
import secrets
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Dict, List, Optional


class CredentialError(Exception):
    pass


class InMemoryBackend:
    """Test backend; nothing is persisted."""

    name = "memory"

    def __init__(self):
        self._data: Dict[str, bytes] = {}

    def put(self, cid: str, blob: bytes) -> None:
        self._data[cid] = blob

    def get(self, cid: str) -> Optional[bytes]:
        return self._data.get(cid)

    def delete(self, cid: str) -> None:
        self._data.pop(cid, None)

    def ids(self) -> List[str]:
        return list(self._data)


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, protect: bool) -> bytes:
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    src = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out))
    if not ok:
        raise CredentialError("DPAPI %s failed" % ("protect" if protect else "unprotect"))
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


class DPAPIBackend:
    """Windows DPAPI (current user). Each credential is encrypted separately; the JSON file holds only ciphertext."""

    name = "dpapi"

    def __init__(self, path: Path):
        if sys.platform != "win32":
            raise CredentialError("DPAPI backend is only available on Windows")
        self.path = Path(path)

    def _load(self) -> Dict[str, str]:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, data: Dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self.path)

    def put(self, cid: str, blob: bytes) -> None:
        data = self._load()
        data[cid] = base64.b64encode(_dpapi(blob, True)).decode("ascii")
        self._save(data)

    def get(self, cid: str) -> Optional[bytes]:
        enc = self._load().get(cid)
        return _dpapi(base64.b64decode(enc), False) if enc else None

    def delete(self, cid: str) -> None:
        data = self._load()
        if data.pop(cid, None) is not None:
            self._save(data)

    def ids(self) -> List[str]:
        return list(self._load())


class CredentialStore:
    """Facade. Metadata (label/kind/created_at) travels inside the encrypted envelope with the value."""

    def __init__(self, backend):
        self.backend = backend

    def create(self, label: str, kind: str, value: str) -> dict:
        if not value:
            raise CredentialError("credential value must not be empty")
        cid = "cred_" + secrets.token_hex(6)
        env = {"label": label, "kind": kind, "created_at": time.time(), "value": value}
        self.backend.put(cid, json.dumps(env).encode("utf-8"))
        return self._meta(cid, env)

    @staticmethod
    def _meta(cid: str, env: dict) -> dict:
        return {"id": cid, "label": env["label"], "kind": env["kind"], "created_at": env["created_at"],
                "has_value": True}

    def _env(self, cid: str) -> dict:
        blob = self.backend.get(cid)
        if blob is None:
            raise CredentialError("credential %s not found" % cid)
        return json.loads(blob.decode("utf-8"))

    def get_secret(self, cid: str) -> str:
        return self._env(cid)["value"]

    def get_meta(self, cid: str) -> dict:
        return self._meta(cid, self._env(cid))

    def exists(self, cid: str) -> bool:
        return self.backend.get(cid) is not None

    def rotate(self, cid: str, value: str) -> dict:
        if not value:
            raise CredentialError("credential value must not be empty")
        env = self._env(cid)
        env["value"] = value
        env["rotated_at"] = time.time()
        self.backend.put(cid, json.dumps(env).encode("utf-8"))
        return self._meta(cid, env)

    def delete(self, cid: str) -> None:
        self.backend.delete(cid)

    def list(self) -> List[dict]:
        out = []
        for cid in self.backend.ids():
            try:
                out.append(self._meta(cid, self._env(cid)))
            except (CredentialError, ValueError):
                continue
        return sorted(out, key=lambda m: m["created_at"])
