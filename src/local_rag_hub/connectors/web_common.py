"""Shared helpers for web style connectors: SSRF guard, link extraction, naming."""
import ipaddress
import posixpath
import socket
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import List, Optional
from urllib.parse import unquote, urldefrag, urljoin, urlparse

KNOWN_EXT = {"txt", "md", "html", "htm", "json", "csv", "xml", "pdf", "docx", "pptx", "xlsx", "hwp", "hwpx"}


def host_is_private(host: str, resolve: bool = True) -> bool:
    h = (host or "").strip("[]").lower()
    if not h:
        return True
    if h == "localhost" or h.endswith(".localhost") or h.endswith(".local") or h.endswith(".internal"):
        return True
    try:
        ips = [ipaddress.ip_address(h)]
    except ValueError:
        if not resolve:
            return False
        try:
            ips = [ipaddress.ip_address(i[4][0]) for i in socket.getaddrinfo(h, None)]
        except (socket.gaierror, ValueError, OSError):
            return False
    return any(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
               or ip.is_unspecified for ip in ips)


def url_allowed(url: str, allow_private: bool, resolve: bool) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    return allow_private or not host_is_private(p.hostname, resolve)


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for k, v in attrs:
                if k == "href" and v:
                    self.links.append(v)


def extract_links(html: str, base: str) -> List[str]:
    p = _Links()
    try:
        p.feed(html)
    except Exception:
        pass
    out = []
    for href in p.links:
        if href.startswith(("mailto:", "javascript:", "tel:", "#", "data:")):
            continue
        absolute, _ = urldefrag(urljoin(base, href))
        if absolute.startswith(("http://", "https://")):
            out.append(absolute)
    return out


def name_for_url(url: str, content_type: str = "") -> str:
    path = unquote(urlparse(url).path)
    base = posixpath.basename(path.rstrip("/")) or "index"
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    if ext in KNOWN_EXT:
        return base
    ct = (content_type or "").lower()
    if "html" in ct or not ct:
        return base + ".html"
    if "pdf" in ct:
        return base + ".pdf"
    if "json" in ct:
        return base + ".json"
    if "xml" in ct:
        return base + ".xml"
    if "csv" in ct:
        return base + ".csv"
    return base + ".txt"


def parse_http_date(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError):
        return None
