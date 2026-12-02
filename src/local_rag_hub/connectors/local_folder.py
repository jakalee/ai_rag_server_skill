"""local_folder: Windows / UNC / SMB paths using the current Windows account's permissions."""
import ntpath
import os
import posixpath
from typing import Iterator

from ..errors import ConnectorError, PathNotAllowed
from .base import Connector, DocRef, RawDocument


def _norm(p: str) -> str:
    mod = ntpath if os.name == "nt" or "\\" in str(p) else posixpath
    return mod.normcase(mod.normpath(str(p)))


def is_within(root: str, path: str) -> bool:
    """True if path is root or below it after normalising case and '..' (no filesystem access)."""
    r, p = _norm(root), _norm(path)
    sep = "\\" if ("\\" in r or os.name == "nt") else "/"
    return p == r or p.startswith(r.rstrip(sep) + sep)


class LocalFolder(Connector):
    type = "local_folder"
    origin = "local"

    def _root(self) -> str:
        roots = [str(r) for r in self.ctx.settings.allowed_roots]
        if not roots:
            raise PathNotAllowed("no allowed roots configured: set LRH_ALLOWED_ROOTS to the folders this server may read")
        raw = self.source.get("endpoint") or ""
        # check the lexical path first so '..' tricks never reach the filesystem
        if not any(is_within(r, raw) for r in roots):
            raise PathNotAllowed("path %s is not inside an allowed root" % raw)
        real = os.path.realpath(raw)
        if not any(is_within(os.path.realpath(r), real) for r in roots):
            raise PathNotAllowed("path %s resolves outside the allowed roots" % raw)
        return real

    def test_connection(self) -> dict:
        try:
            root = self._root()
        except PathNotAllowed as e:
            return self.fail(str(e), status="not_allowed")
        if not os.path.isdir(root):
            return self.fail("folder does not exist or is not a directory: %s" % root, status="not_found")
        count = 0
        for _ in self.discover():
            count += 1
            if count >= 10000:
                break
        return self.ok("folder is readable, %d matching file(s)" % count, files=count, root=root)

    def discover(self) -> Iterator[DocRef]:
        root = self._root()
        real_roots = [os.path.realpath(str(r)) for r in self.ctx.settings.allowed_roots]
        limit = self.max_bytes()
        def fail_walk(exc):
            raise ConnectorError("folder inventory is incomplete") from exc

        for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=fail_walk):
            dirnames.sort()
            for fn in sorted(filenames):
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, root).replace("\\", "/")
                if not self.name_allowed(rel):
                    continue
                real = os.path.realpath(full)
                if not any(is_within(r, real) for r in real_roots):
                    continue                                    # symlink pointing outside the allowed roots
                try:
                    st = os.stat(full)
                except OSError as exc:
                    raise ConnectorError("folder inventory is incomplete") from exc
                if st.st_size > limit:
                    continue
                yield DocRef(location=os.path.normpath(real), name=fn, size=st.st_size, modified_at=st.st_mtime,
                             fingerprint="%d:%d" % (st.st_size, st.st_mtime_ns))

    def fetch(self, ref: DocRef) -> RawDocument:
        real = os.path.realpath(ref.location)
        if not any(is_within(os.path.realpath(str(root)), real) for root in self.ctx.settings.allowed_roots):
            raise PathNotAllowed("document resolves outside the allowed roots")
        try:
            with open(real, "rb") as f:
                data = f.read(self.max_bytes() + 1)
                st = os.fstat(f.fileno())
                if ref.fingerprint and ref.fingerprint != "%d:%d" % (st.st_size, st.st_mtime_ns):
                    raise ConnectorError("file changed after discovery; retry on the next run")
        except OSError as e:
            raise ConnectorError("cannot read %s: %s" % (ref.location, type(e).__name__))
        return RawDocument(location=ref.location, name=ref.name, data=data, modified_at=ref.modified_at, origin="local",
                           meta={"size": len(data)})
