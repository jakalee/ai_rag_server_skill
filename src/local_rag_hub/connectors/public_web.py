"""public_web: URL / sitemap crawl with same-domain, depth/page limits, rate limit, robots policy and an SSRF guard."""
import urllib.robotparser
import hashlib
from collections import deque
from typing import Dict, Iterator, Optional
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree as ET

from ..errors import ConnectorError
from .base import USER_AGENT, Connector, DocRef, RawDocument
from .web_common import extract_links, name_for_url, parse_http_date, url_allowed

MAX_REDIRECTS = 5


class PublicWeb(Connector):
    type = "public_web"
    origin = "web"

    # ---- configuration
    def _cfg(self, key, default):
        return self.config.get(key, default)

    def _url_allowed(self, url: str) -> bool:
        return url_allowed(url, bool(self._cfg("allow_private_hosts", False)), self.ctx.resolve_hosts)

    def _verify(self) -> bool:
        verify = self._cfg("verify_tls", True)
        if verify is False and not self._cfg("allow_insecure_tls", False):
            raise ConnectorError("verify_tls=false requires allow_insecure_tls=true (TLS verification is on by default)")
        return bool(verify)

    def _warnings(self):
        w = []
        if self._cfg("verify_tls", True) is False:
            w.append("TLS verification is disabled for this source")
        if self._cfg("robots_policy", "respect") == "ignore":
            w.append("robots.txt is ignored for this source")
        return w

    # ---- HTTP with rate limit, manual redirects and guard
    def _setup(self):
        self._client = self.ctx.http(verify=self._verify())
        self._verify_flag = self._verify()
        self._last = None
        self._robots: Dict[str, Optional[urllib.robotparser.RobotFileParser]] = {}
        self._pages: Dict[str, RawDocument] = {}
        self._errors = []

    def _rate_wait(self):
        rate = float(self._cfg("rate_limit_per_sec", 1.0))
        if rate <= 0:
            return
        interval = 1.0 / rate
        now = self.ctx.monotonic()
        if self._last is not None:
            wait = interval - (now - self._last)
            if wait > 0:
                self.ctx.sleep(wait)
        self._last = self.ctx.monotonic()

    def _get(self, url: str, rate: bool = True, headers=None):
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            if not self._url_allowed(current):
                raise ConnectorError("blocked URL (private/internal host or unsupported scheme): %s" % current)
            if rate:
                self._rate_wait()
            resp = self._client.get(current, headers=headers if current == url else None)
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                current = urljoin(current, resp.headers["location"])
                continue
            return resp, current
        raise ConnectorError("too many redirects for %s" % url)

    def _robots_allows(self, url: str) -> bool:
        if self._cfg("robots_policy", "respect") == "ignore":
            return True
        p = urlparse(url)
        origin = "%s://%s" % (p.scheme, p.netloc)
        if origin not in self._robots:
            rp = None
            try:
                resp, _ = self._get(origin + "/robots.txt", rate=False)
                if resp.status_code == 200:
                    rp = urllib.robotparser.RobotFileParser()
                    rp.parse(resp.text.splitlines())
            except ConnectorError:
                rp = None
            self._robots[origin] = rp
        rp = self._robots[origin]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    # ---- contract
    def test_connection(self) -> dict:
        try:
            self._setup()
            start = self.source["endpoint"]
            resp, final = self._get(start, rate=False)
        except ConnectorError as e:
            return self.fail(str(e), status="blocked")
        except Exception as e:
            return self.fail("request failed: %s" % type(e).__name__, status="unreachable")
        warnings = self._warnings()
        if resp.status_code >= 400:
            return self.fail("HTTP %d from %s" % (resp.status_code, final), status="http_error", warnings=warnings)
        return self.ok("reachable (HTTP %d)" % resp.status_code, warnings, http_status=resp.status_code,
                       content_type=resp.headers.get("content-type", ""),
                       tls_verified=final.startswith("https://") and self._verify_flag)

    def _store(self, url: str, resp, final: str) -> Optional[RawDocument]:
        ctype = resp.headers.get("content-type", "")
        name = name_for_url(final, ctype)
        if not self.name_allowed(name):
            return None
        data = resp.content
        if len(data) > self.max_bytes():
            return None
        host = urlparse(final).hostname or ""
        doc = RawDocument(
            location=final, name=name, data=data, modified_at=parse_http_date(resp.headers.get("last-modified")),
            publisher=host, origin="web",
            meta={"http_status": resp.status_code, "tls_verified": final.startswith("https://") and self._verify_flag,
                  "final_url": final, "content_type": ctype, "etag": resp.headers.get("etag", "")})
        self._pages[final] = doc
        return doc

    def _same_domain_ok(self, url: str, start_host: str) -> bool:
        if not self._cfg("same_domain", True):
            return True
        return (urlparse(url).hostname or "").lower() == start_host

    def _ref(self, doc: RawDocument, signature: str) -> DocRef:
        return DocRef(location=doc.location, name=doc.name, size=len(doc.data), modified_at=doc.modified_at,
                      fingerprint=signature)

    def discover(self) -> Iterator[DocRef]:
        self._setup()
        self.complete_inventory = True
        start = self.source["endpoint"]
        start_host = (urlparse(start).hostname or "").lower()
        max_pages = int(self._cfg("max_pages", 50))
        max_depth = int(self._cfg("max_depth", 2))
        if self._cfg("sitemap", False):
            queue = deque((u, max_depth) for u in self._sitemap_urls(start, start_host))
        else:
            queue = deque([(start, 0)])
        seen, stored = set(), 0
        while queue and stored < max_pages:
            url, depth = queue.popleft()
            if url in seen:
                continue
            seen.add(url)
            if not self._robots_allows(url):
                self.complete_inventory = False
                continue
            cached = self.inventory("web", url)
            headers = {}
            if cached.get("etag"):
                headers["If-None-Match"] = cached["etag"]
            elif cached.get("last_modified"):
                headers["If-Modified-Since"] = cached["last_modified"]
            try:
                resp, final = self._get(url, headers=headers)
            except ConnectorError as e:
                if url == start:
                    raise
                self._errors.append(str(e))                  # a bad link must not abort the whole crawl
                self.complete_inventory = False
                continue
            if resp.status_code >= 400:
                if url == start:
                    raise ConnectorError("HTTP %d for %s" % (resp.status_code, url))
                self._errors.append("HTTP %d for %s" % (resp.status_code, url))
                self.complete_inventory = False
                continue
            if not self._same_domain_ok(final, start_host):
                continue
            if resp.status_code == 304 and cached.get("ref"):
                ref = DocRef(**cached["ref"])
                links = cached.get("links", [])
            else:
                doc = self._store(url, resp, final)
                ctype = resp.headers.get("content-type", "").lower()
                links = extract_links(resp.text, final) if "html" in ctype and len(resp.content) <= self.max_bytes() else []
                ref = None
                if doc:
                    signature = hashlib.sha256(doc.data).hexdigest()
                    ref = self._ref(doc, signature)
                    self.save_inventory("web", url, {"ref": vars(ref), "links": list(links),
                                                     "etag": resp.headers.get("etag"),
                                                     "last_modified": resp.headers.get("last-modified")})
            if ref:
                stored += 1
                yield ref
            if depth < max_depth:
                for link in links:
                    if link not in seen and self._same_domain_ok(link, start_host) and self._url_allowed(link):
                        queue.append((link, depth + 1))
        if queue:
            self.complete_inventory = False

    def _sitemap_urls(self, sitemap_url: str, start_host: str, depth: int = 0):
        resp, final = self._get(sitemap_url)
        if resp.status_code >= 400:
            raise ConnectorError("HTTP %d for sitemap %s" % (resp.status_code, sitemap_url))
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError:
            raise ConnectorError("sitemap is not valid XML: %s" % sitemap_url)
        locs = [(el.text or "").strip() for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "loc"]
        if root.tag.rsplit("}", 1)[-1] == "sitemapindex" and depth < 1:
            urls = []
            for loc in locs:
                urls += self._sitemap_urls(loc, start_host, depth + 1)
            return urls
        return [u for u in locs if self._same_domain_ok(u, start_host)]

    def fetch(self, ref: DocRef) -> RawDocument:
        doc = self._pages.get(ref.location)
        if doc is None:
            resp, final = self._get(ref.location)
            if resp.status_code != 200 or final != ref.location:
                raise ConnectorError("page changed after discovery")
            doc = self._store(ref.location, resp, final)
            if not doc:
                raise ConnectorError("page is no longer indexable")
        if hashlib.sha256(doc.data).hexdigest() != ref.fingerprint:
            raise ConnectorError("page changed after discovery")
        return doc

    def close(self):
        if hasattr(self, "_client"):
            self._client.close()
