"""webdav: HTTP PROPFIND listing and GET reads. TLS verification is on by default."""
import base64
import posixpath
from collections import deque
from typing import Iterator
from urllib.parse import unquote, urljoin, urlparse
from xml.etree import ElementTree as ET

from ..errors import AuthError, ConnectorError
from .base import Connector, DocRef, RawDocument
from .web_common import parse_http_date

PROPFIND_BODY = (b'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/>'
                 b'<d:getcontentlength/><d:getlastmodified/><d:getetag/></d:prop></d:propfind>')


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


class WebDav(Connector):
    type = "webdav"
    origin = "webdav"

    def _client(self):
        verify = self.config.get("verify_tls", True)
        if verify is False and not self.config.get("allow_insecure_tls", False):
            raise ConnectorError("verify_tls=false requires allow_insecure_tls=true (TLS verification is on by default)")
        self._verify_flag = bool(verify)
        return self.ctx.http(verify=bool(verify))

    def _auth(self) -> dict:
        cred = self.credential_json()
        if not cred:
            return {}
        if cred.get("username") is not None and cred.get("password") is not None:
            raw = ("%s:%s" % (cred["username"], cred["password"])).encode("utf-8")
            return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
        if cred.get("token"):
            return {"Authorization": "Bearer " + cred["token"]}
        raise ConnectorError("credential must contain username/password or token")

    def _base(self) -> str:
        ep = self.source["endpoint"]
        return ep if ep.endswith("/") else ep + "/"

    def _propfind(self, client, url: str, depth: str):
        resp = client.request("PROPFIND", url, content=PROPFIND_BODY,
                              headers={"Depth": depth, "Content-Type": "application/xml", **self._auth()})
        if resp.status_code != 207:
            if resp.status_code in (401, 403):
                raise AuthError("WebDAV authorization rejected")
            raise ConnectorError("PROPFIND %s returned HTTP %d" % (url, resp.status_code))
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError:
            raise ConnectorError("PROPFIND response is not valid XML")
        entries = []
        for r in root:
            if _local(r.tag) != "response":
                continue
            href = next((e.text for e in r if _local(e.tag) == "href"), None)
            if not href:
                continue
            is_col, size, mod, etag = False, None, None, ""
            status = next((e.text or "" for e in r if _local(e.tag) == "status"), "")
            if status and " 200 " not in status:
                self.complete_inventory = False
                continue
            for el in r.iter():
                ln = _local(el.tag)
                if ln == "collection":
                    is_col = True
                elif ln == "getcontentlength" and el.text and el.text.strip().isdigit():
                    size = int(el.text.strip())
                elif ln == "getlastmodified":
                    mod = parse_http_date(el.text)
                elif ln == "getetag":
                    etag = el.text or ""
            entries.append((href, is_col, size, mod, etag))
        return entries

    def test_connection(self) -> dict:
        try:
            client = self._client()
            self._propfind(client, self._base(), "0")
        except ConnectorError as e:
            return self.fail(str(e), status="error")
        except Exception as e:
            return self.fail("request failed: %s" % type(e).__name__, status="unreachable")
        warnings = ["TLS verification is disabled for this source"] if self.config.get("verify_tls", True) is False else []
        return self.ok("WebDAV endpoint answered PROPFIND", warnings)

    def discover(self) -> Iterator[DocRef]:
        client = self._listing_client = self._client()
        base = self._base()
        parsed = urlparse(base)
        root_origin = "%s://%s" % (parsed.scheme, parsed.netloc)
        max_depth, max_files = int(self.config.get("max_depth", 10)), int(self.config.get("max_files", 10000))
        queue, seen, count = deque([(base, 0)]), set(), 0
        self._urls = {}
        self.complete_inventory = True
        while queue:
            url, depth = queue.popleft()
            if url in seen:
                continue
            seen.add(url)
            req_path = unquote(urlparse(url).path).rstrip("/")
            for href, is_col, size, mod, etag in self._propfind(client, url, "1"):
                full = urljoin(root_origin, href)
                target = urlparse(full)
                base_path = posixpath.normpath(unquote(parsed.path)).rstrip("/")
                safe_path = posixpath.normpath(unquote(target.path))
                if ((target.scheme, target.netloc) != (parsed.scheme, parsed.netloc) or
                        not (safe_path == base_path or safe_path.startswith(base_path + "/"))):
                    self.complete_inventory = False
                    continue
                if unquote(urlparse(full).path).rstrip("/") == req_path:
                    continue
                if is_col:
                    if depth < max_depth:
                        queue.append((full if full.endswith("/") else full + "/", depth + 1))
                    continue
                name = unquote(urlparse(full).path).rsplit("/", 1)[-1]
                rel = unquote(urlparse(full).path)[len(unquote(parsed.path)):].lstrip("/") or name
                if not self.name_allowed(rel) or (size or 0) > self.max_bytes():
                    continue
                count += 1
                if count > max_files:
                    self.complete_inventory = False
                    return
                self._urls[full] = (client, name, mod)
                signature = f"{etag}:{mod}:{size}" if etag or (mod is not None and size is not None) else ""
                yield DocRef(location=full, name=name, size=size, modified_at=mod, fingerprint=signature,
                             extra={"etag": etag})

    def fetch(self, ref: DocRef) -> RawDocument:
        client, name, mod = self._urls[ref.location]
        headers = self._auth()
        tag = ref.extra.get("etag")
        if tag and not tag.startswith("W/"):
            headers["If-Match"] = tag
        resp = client.get(ref.location, headers=headers)
        if resp.status_code in (401, 403):
            raise AuthError("WebDAV authorization rejected")
        if resp.status_code != 200:
            raise ConnectorError("GET %s returned HTTP %d" % (ref.location, resp.status_code))
        return RawDocument(location=ref.location, name=name, data=resp.content, modified_at=mod, origin="webdav",
                           meta={"http_status": 200, "tls_verified": ref.location.startswith("https://") and self._verify_flag})

    def close(self):
        if hasattr(self, "_listing_client"):
            self._listing_client.close()
