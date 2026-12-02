"""authenticated_web: a Playwright persistent browser profile that the USER logs into manually.

No account password is ever stored by this application; only the browser profile directory (managed by the browser)
and a small state file. Without Playwright installed the connector reports a clear capability status.
"""
import importlib.util
import json
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from typing import Iterator
from urllib.parse import urlparse

from ..errors import AuthError, CapabilityError, ConnectorError
from .base import Connector, DocRef, RawDocument
from .web_common import extract_links, name_for_url


def _have(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


class AuthenticatedWeb(Connector):
    type = "authenticated_web"
    origin = "private_web"

    @classmethod
    def capability(cls) -> dict:
        ok = _have("playwright")
        return {"available": ok, "requires": [] if ok else ["playwright"],
                "note": "needs 'pip install playwright' and 'playwright install chromium' for manual login and crawling"}

    # ---- profile state
    @property
    def profile_dir(self) -> Path:
        return Path(self.ctx.settings.profiles_dir) / str(self.source["id"])

    @property
    def _state_file(self) -> Path:
        return self.profile_dir / "state.json"

    def _state(self) -> dict:
        try:
            return json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_state(self, **kw) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        st = self._state()
        st.update(kw)
        self._state_file.write_text(json.dumps(st), encoding="utf-8")

    def profile_status(self) -> dict:
        st = self._state()
        return {"profile_exists": self.profile_dir.exists(), "profile_dir": str(self.profile_dir),
                "logged_in": bool(st.get("logged_in")), "login_started_at": st.get("login_started_at"),
                "last_login_at": st.get("last_login_at"), "login_url": self.config.get("login_url") or self.source["endpoint"],
                "playwright": self.capability()}

    def start_login(self) -> dict:
        login_url = self.config.get("login_url") or self.source["endpoint"]
        runner = self.ctx.login_runner
        if runner is None:
            if not _have("playwright"):
                raise CapabilityError("manual login needs the optional package 'playwright'", ["playwright"])
            runner = _default_login_runner
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        res = runner(self.profile_dir, login_url) or {}
        self._save_state(login_started_at=time.time())
        return {"started": True, "profile_dir": str(self.profile_dir), "login_url": login_url,
                "message": "A browser window was opened: log in manually, then call mark_logged_in. "
                           "Passwords are never stored by Local RAG Hub.", **{k: v for k, v in res.items() if k != "started"}}

    def mark_logged_in(self) -> dict:
        self._save_state(logged_in=True, last_login_at=time.time())
        return self.profile_status()

    # ---- contract
    def _fetcher(self):
        if self.ctx.page_fetcher is not None:
            return self.ctx.page_fetcher
        if not _have("playwright"):
            raise CapabilityError("authenticated crawling needs the optional package 'playwright'", ["playwright"])
        return _default_page_fetcher

    def test_connection(self) -> dict:
        try:
            self._fetcher()
        except CapabilityError as e:
            return self.fail(str(e), status="capability_missing")
        if not self._state().get("logged_in"):
            return self.fail("login required: start a manual login first (profile has no recorded login)",
                             status="login_required")
        return self.ok("profile is marked as logged in", **self.profile_status())

    def discover(self) -> Iterator[DocRef]:
        fetcher = self._fetcher()
        if not self._state().get("logged_in"):
            raise AuthError("login required: no logged-in browser profile for this source")
        start = self.source["endpoint"]
        host = (urlparse(start).hostname or "").lower()
        max_pages, max_depth = int(self.config.get("max_pages", 50)), int(self.config.get("max_depth", 2))
        self._pages = {}
        queue, seen = deque([(start, 0)]), set()
        while queue and len(self._pages) < max_pages:
            url, depth = queue.popleft()
            if url in seen:
                continue
            seen.add(url)
            html, status = fetcher(self.profile_dir, url)
            if status >= 400:
                if url == start:
                    err = AuthError if status in (401, 403) else ConnectorError
                    raise err("HTTP %d for %s (login may have expired)" % (status, url))
                continue
            name = name_for_url(url, "text/html")
            if self.name_allowed(name):
                doc = RawDocument(location=url, name=name, data=html.encode("utf-8"), origin="private_web",
                                  publisher=host, meta={"http_status": status, "authenticated": True})
                self._pages[url] = doc
                yield DocRef(location=url, name=name, size=len(doc.data))
            if depth < max_depth:
                for link in extract_links(html, url):
                    if (urlparse(link).hostname or "").lower() == host and link not in seen:
                        queue.append((link, depth + 1))

    def fetch(self, ref: DocRef) -> RawDocument:
        return self._pages[ref.location]


def _default_login_runner(profile_dir, login_url) -> dict:
    """Open a visible Chromium window on the persistent profile in a separate process."""
    proc = subprocess.Popen([sys.executable, "-m", "local_rag_hub.browser_login", str(profile_dir), login_url],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"pid": proc.pid}


def _default_page_fetcher(profile_dir, url):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(profile_dir), headless=True)
        try:
            page = ctx.new_page()
            resp = page.goto(url, wait_until="load", timeout=30000)
            return page.content(), (resp.status if resp else 0)
        finally:
            ctx.close()
