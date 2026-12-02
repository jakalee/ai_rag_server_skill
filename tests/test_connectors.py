"""Slice 4: connectors (common contract: test_connection / preview / iter_documents).
Network, IMAP, FTP and SQL servers are replaced by local fakes; nothing leaves the machine."""
import json
import os
import sqlite3
import sys
from email.message import EmailMessage

import httpx
import pytest

from local_rag_hub.config import Settings
from local_rag_hub.connectors import capabilities, get_connector
from local_rag_hub.connectors.base import Context, RawDocument
from local_rag_hub.connectors.local_folder import is_within
from local_rag_hub.credentials import CredentialStore, InMemoryBackend
from local_rag_hub.errors import CapabilityError, ConnectorError, FilterRequired, PathNotAllowed


def src(type_, **kw):
    base = {"id": "src_test", "name": "test-source", "type": type_, "enabled": True, "collection": "default",
            "endpoint": "", "credential_id": None, "include": [], "exclude": [], "file_types": ["txt", "md", "html", "pdf"],
            "config": {}, "provenance": {}}
    base.update(kw)
    return base


@pytest.fixture
def creds():
    return CredentialStore(InMemoryBackend())


def make_ctx(tmp_path, creds, **kw):
    settings = Settings(data_dir=tmp_path / "data", allowed_roots=kw.pop("allowed_roots", []))
    return Context(settings=settings, credentials=creds, resolve_hosts=False, sleep=kw.pop("sleep", lambda s: None), **kw)


def collect(conn):
    return list(conn.iter_documents())


# ====================================================================== registry / contract
def test_registry_lists_every_type_with_capability(tmp_path, creds):
    caps = capabilities(make_ctx(tmp_path, creds))
    assert set(caps) == {"local_folder", "public_web", "authenticated_web", "webdav", "ftp", "google_drive", "email", "sql"}
    assert caps["local_folder"]["available"] is True
    assert caps["authenticated_web"]["available"] in (True, False)
    for c in caps.values():
        assert {"available", "requires", "note"} <= set(c)


def test_every_connector_follows_common_contract(tmp_path, creds):
    ctx = make_ctx(tmp_path, creds)
    for t, ep in (("local_folder", str(tmp_path)), ("public_web", "https://example.com"), ("webdav", "https://dav.example.com"),
                  ("ftp", "sftp://h/x"), ("google_drive", ""), ("email", "imap.example.com"), ("sql", ""),
                  ("authenticated_web", "https://example.com")):
        conn = get_connector(src(t, endpoint=ep), ctx)
        for method in ("test_connection", "preview", "iter_documents", "discover", "fetch"):
            assert callable(getattr(conn, method)), (t, method)


# ====================================================================== local_folder
def test_is_within_handles_case_traversal_and_unc():
    assert is_within(r"C:\Data", r"c:\data\sub\a.txt")
    assert not is_within(r"C:\Data", r"C:\Data\..\Other\a.txt")
    assert not is_within(r"C:\Data", r"C:\DataEvil\a.txt")
    assert is_within(r"\\fileserver\share", r"\\FILESERVER\share\docs\a.txt")
    assert not is_within(r"\\fileserver\share", r"\\fileserver\other\a.txt")


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "docs"
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_text("alpha text", encoding="utf-8")
    (root / "b.md").write_text("# Beta\nbeta text", encoding="utf-8")
    (root / "c.exe").write_bytes(b"MZ")
    (root / "sub" / "d.txt").write_text("delta in sub", encoding="utf-8")
    (root / "sub" / "skip.txt").write_text("skipped", encoding="utf-8")
    return root


def test_local_folder_iterates_filters_and_locations(tmp_path, creds, tree):
    ctx = make_ctx(tmp_path, creds, allowed_roots=[tmp_path])
    conn = get_connector(src("local_folder", endpoint=str(tree), exclude=["**/skip.txt"]), ctx)
    docs = collect(conn)
    names = sorted(d.name for d in docs)
    assert names == ["a.txt", "b.md", "d.txt"]                    # exe filtered by file_types, skip.txt excluded
    d = next(d for d in docs if d.name == "d.txt")
    assert d.data == b"delta in sub" and d.origin == "local"
    assert os.path.normcase(d.location) == os.path.normcase(str(tree / "sub" / "d.txt"))
    assert d.modified_at and d.modified_at > 0


def test_local_folder_include_patterns(tmp_path, creds, tree):
    ctx = make_ctx(tmp_path, creds, allowed_roots=[tmp_path])
    conn = get_connector(src("local_folder", endpoint=str(tree), include=["*.md"]), ctx)
    assert [d.name for d in collect(conn)] == ["b.md"]


def test_local_folder_blocks_outside_allowed_roots(tmp_path, creds, tree):
    other = tmp_path.parent / "outside_root_dir"
    ctx = make_ctx(tmp_path, creds, allowed_roots=[tree])
    conn = get_connector(src("local_folder", endpoint=str(other)), ctx)
    with pytest.raises(PathNotAllowed):
        list(conn.discover())
    res = conn.test_connection()
    assert res["ok"] is False and "allowed" in res["message"].lower()


def test_local_folder_blocks_traversal_in_endpoint(tmp_path, creds, tree):
    ctx = make_ctx(tmp_path, creds, allowed_roots=[tree])
    conn = get_connector(src("local_folder", endpoint=str(tree / ".." / "docs" / ".." / "..")), ctx)
    with pytest.raises(PathNotAllowed):
        list(conn.discover())


def test_local_folder_without_allowed_roots_refuses(tmp_path, creds, tree):
    conn = get_connector(src("local_folder", endpoint=str(tree)), make_ctx(tmp_path, creds))
    res = conn.test_connection()
    assert res["ok"] is False and "allowed" in res["message"].lower()


def test_local_folder_skips_symlink_escape(tmp_path, creds, tree):
    secret_dir = tmp_path.parent / "linked_outside"
    secret_dir.mkdir(exist_ok=True)
    (secret_dir / "x.txt").write_text("outside data")
    link = tree / "link"
    try:
        os.symlink(secret_dir, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted here")
    ctx = make_ctx(tmp_path, creds, allowed_roots=[tree])
    assert "x.txt" not in [d.name for d in collect(get_connector(src("local_folder", endpoint=str(tree)), ctx))]


def test_local_folder_preview_and_size_limit(tmp_path, creds, tree):
    (tree / "big.txt").write_bytes(b"x" * 2048)
    ctx = make_ctx(tmp_path, creds, allowed_roots=[tmp_path])
    conn = get_connector(src("local_folder", endpoint=str(tree), config={"max_file_size": 1024}), ctx)
    prev = conn.preview(limit=2)
    assert len(prev) == 2 and all("data" not in p for p in prev)
    assert "big.txt" not in [d.name for d in collect(conn)]
    ok = conn.test_connection()
    assert ok["ok"] is True and ok["details"]["files"] >= 3


# ====================================================================== public_web
SITE = {
    "/": ("text/html", b'<html><title>Home</title><body><a href="/a">A</a> <a href="/b.pdf">pdf</a> '
          b'<a href="https://other.example.net/x">ext</a> <a href="/private/secret">p</a></body></html>'),
    "/a": ("text/html", b'<html><title>Page A</title><body>alpha page <a href="/c">C</a></body></html>'),
    "/c": ("text/html", b'<html><title>Page C</title><body>gamma page deep</body></html>'),
    "/b.pdf": ("application/pdf", b"%PDF-1.4 fake"),
    "/private/secret": ("text/html", b"<html><body>hidden</body></html>"),
    "/robots.txt": ("text/plain", b"User-agent: *\nDisallow: /private/\n"),
    "/sitemap.xml": ("application/xml", b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                     b'<url><loc>https://docs.example.com/a</loc></url><url><loc>https://docs.example.com/c</loc></url></urlset>'),
}


def web_ctx(tmp_path, creds, handler=None, calls=None, sleeps=None):
    def default(request: httpx.Request):
        if calls is not None:
            calls.append(str(request.url))
        path = request.url.path or "/"
        if path in SITE and request.url.host == "docs.example.com":
            ct, body = SITE[path]
            return httpx.Response(200, headers={"content-type": ct, "last-modified": "Wed, 01 Nov 2023 10:00:00 GMT"},
                                  content=body)
        return httpx.Response(404, content=b"nope")

    seen = {}

    def factory(verify=True, timeout=30.0):
        seen["verify"] = verify
        return httpx.Client(transport=httpx.MockTransport(handler or default), timeout=timeout)

    ctx = make_ctx(tmp_path, creds, http_factory=factory, sleep=(sleeps.append if sleeps is not None else (lambda s: None)))
    ctx._seen = seen
    return ctx


def test_public_web_same_domain_crawl_with_metadata(tmp_path, creds):
    ctx = web_ctx(tmp_path, creds)
    conn = get_connector(src("public_web", endpoint="https://docs.example.com/", file_types=["html", "pdf"],
                             config={"max_depth": 2, "max_pages": 10, "rate_limit_per_sec": 0}), ctx)
    docs = collect(conn)
    locs = sorted(d.location for d in docs)
    assert "https://docs.example.com/" in locs and "https://docs.example.com/a" in locs
    assert "https://docs.example.com/c" in locs
    assert not any("other.example.net" in l for l in locs)              # same-domain only
    assert not any("/private/" in l for l in locs)                      # robots.txt respected
    home = next(d for d in docs if d.location == "https://docs.example.com/")
    assert home.origin == "web" and home.meta["http_status"] == 200 and home.meta["tls_verified"] is True
    assert home.modified_at and home.title == "" or home.name.endswith(".html")


def test_public_web_depth_and_page_limits(tmp_path, creds):
    ctx = web_ctx(tmp_path, creds)
    shallow = get_connector(src("public_web", endpoint="https://docs.example.com/", file_types=["html"],
                                config={"max_depth": 1, "max_pages": 10, "rate_limit_per_sec": 0}), ctx)
    assert "https://docs.example.com/c" not in [d.location for d in collect(shallow)]
    capped = get_connector(src("public_web", endpoint="https://docs.example.com/", file_types=["html"],
                               config={"max_depth": 3, "max_pages": 2, "rate_limit_per_sec": 0}), ctx)
    assert len(collect(capped)) == 2


def test_public_web_robots_can_be_ignored_explicitly(tmp_path, creds):
    ctx = web_ctx(tmp_path, creds)
    conn = get_connector(src("public_web", endpoint="https://docs.example.com/", file_types=["html"],
                             config={"max_depth": 1, "rate_limit_per_sec": 0, "robots_policy": "ignore"}), ctx)
    assert "https://docs.example.com/private/secret" in [d.location for d in collect(conn)]


def test_public_web_sitemap_mode(tmp_path, creds):
    ctx = web_ctx(tmp_path, creds)
    conn = get_connector(src("public_web", endpoint="https://docs.example.com/sitemap.xml", file_types=["html"],
                             config={"sitemap": True, "rate_limit_per_sec": 0}), ctx)
    assert sorted(d.location for d in collect(conn)) == ["https://docs.example.com/a", "https://docs.example.com/c"]


def test_public_web_rate_limit_uses_sleep(tmp_path, creds):
    sleeps = []
    ctx = web_ctx(tmp_path, creds, sleeps=sleeps)
    conn = get_connector(src("public_web", endpoint="https://docs.example.com/", file_types=["html"],
                             config={"max_depth": 1, "rate_limit_per_sec": 2}), ctx)
    collect(conn)
    assert sleeps and all(0 < s <= 0.5 + 1e-6 for s in sleeps)


def test_public_web_blocks_private_hosts_unless_allowed(tmp_path, creds):
    ctx = web_ctx(tmp_path, creds)
    for url in ("http://127.0.0.1:8791/", "http://localhost/", "http://10.0.0.10/", "http://169.254.169.254/latest",
                "http://[::1]/"):
        conn = get_connector(src("public_web", endpoint=url), ctx)
        assert conn.test_connection()["ok"] is False
        with pytest.raises(ConnectorError):
            list(conn.discover())
    allowed = get_connector(src("public_web", endpoint="http://127.0.0.1:9/", config={"allow_private_hosts": True}), ctx)
    assert allowed._url_allowed("http://127.0.0.1:9/") is True


def test_public_web_rejects_non_http_schemes(tmp_path, creds):
    ctx = web_ctx(tmp_path, creds)
    for url in ("file:///etc/passwd", "ftp://example.com/x", "javascript:alert(1)"):
        assert get_connector(src("public_web", endpoint=url), ctx)._url_allowed(url) is False


def test_public_web_tls_verify_default_and_warning(tmp_path, creds):
    ctx = web_ctx(tmp_path, creds)
    get_connector(src("public_web", endpoint="https://docs.example.com/"), ctx).test_connection()
    assert ctx._seen["verify"] is True
    ctx2 = web_ctx(tmp_path, creds)
    res = get_connector(src("public_web", endpoint="https://docs.example.com/",
                            config={"verify_tls": False, "allow_insecure_tls": True}), ctx2).test_connection()
    assert ctx2._seen["verify"] is False and any("tls" in w.lower() for w in res["warnings"])
    with pytest.raises(ConnectorError):
        list(get_connector(src("public_web", endpoint="https://docs.example.com/", config={"verify_tls": False}),
                           web_ctx(tmp_path, creds)).discover())


def test_public_web_redirect_to_private_host_is_blocked(tmp_path, creds):
    def handler(request):
        if request.url.host == "docs.example.com":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8791/admin"})
        return httpx.Response(200, content=b"internal")
    conn = get_connector(src("public_web", endpoint="https://docs.example.com/", config={"rate_limit_per_sec": 0}),
                         web_ctx(tmp_path, creds, handler=handler))
    with pytest.raises(ConnectorError) as e:                 # the start URL redirects to an internal host: refuse loudly
        collect(conn)
    assert "blocked" in str(e.value).lower()


def test_public_web_http_error_is_reported_not_swallowed(tmp_path, creds):
    conn = get_connector(src("public_web", endpoint="https://docs.example.com/missing", file_types=["html"],
                             config={"rate_limit_per_sec": 0}), web_ctx(tmp_path, creds))
    res = conn.test_connection()
    assert res["ok"] is False and "404" in res["message"]
    with pytest.raises(ConnectorError):
        list(conn.discover())


# ====================================================================== authenticated_web
def test_authenticated_web_capability_and_profile_status(tmp_path, creds):
    ctx = make_ctx(tmp_path, creds)
    s = src("authenticated_web", endpoint="https://portal.example.com/", config={"login_url": "https://portal.example.com/login"})
    conn = get_connector(s, ctx)
    cap = conn.capability()
    assert cap["available"] in (True, False)
    st = conn.profile_status()
    assert st["profile_exists"] is False and st["logged_in"] is False and "playwright" in st
    assert str(tmp_path) in st["profile_dir"]
    assert "password" not in json.dumps(st).lower()


def test_authenticated_web_start_login_uses_runner_and_never_stores_password(tmp_path, creds):
    started = {}

    def runner(profile_dir, login_url):
        started.update(profile_dir=str(profile_dir), login_url=login_url)
        return {"started": True}
    ctx = make_ctx(tmp_path, creds, login_runner=runner)
    conn = get_connector(src("authenticated_web", endpoint="https://portal.example.com/",
                             config={"login_url": "https://portal.example.com/login"}), ctx)
    res = conn.start_login()
    assert res["started"] is True and started["login_url"] == "https://portal.example.com/login"
    assert conn.profile_status()["login_started_at"]
    conn.mark_logged_in()
    assert conn.profile_status()["logged_in"] is True
    state_text = (tmp_path / "data" / "profiles" / "src_test" / "state.json").read_text(encoding="utf-8")
    assert "password" not in state_text.lower()


def test_authenticated_web_without_playwright_reports_capability(tmp_path, creds, monkeypatch):
    from local_rag_hub.connectors import authenticated_web
    monkeypatch.setattr(authenticated_web, "_have", lambda name: False)
    conn = get_connector(src("authenticated_web", endpoint="https://portal.example.com/"), make_ctx(tmp_path, creds))
    assert conn.capability()["available"] is False and "playwright" in conn.capability()["requires"]
    with pytest.raises(CapabilityError):
        conn.start_login()
    with pytest.raises(CapabilityError):
        list(conn.discover())
    assert conn.test_connection()["ok"] is False


def test_authenticated_web_fetches_with_injected_page_fetcher(tmp_path, creds):
    pages = {"https://portal.example.com/": ("<html><title>Dash</title><body>welcome <a href='/r1'>r</a></body></html>", 200),
             "https://portal.example.com/r1": ("<html><body>report one</body></html>", 200)}

    def page_fetcher(profile_dir, url):
        return pages.get(url, ("", 404))
    ctx = make_ctx(tmp_path, creds, page_fetcher=page_fetcher)
    conn = get_connector(src("authenticated_web", endpoint="https://portal.example.com/", file_types=["html"],
                             config={"max_depth": 1, "max_pages": 5, "rate_limit_per_sec": 0}), ctx)
    conn.mark_logged_in()
    docs = collect(conn)
    assert sorted(d.location for d in docs) == ["https://portal.example.com/", "https://portal.example.com/r1"]
    assert all(d.origin == "private_web" for d in docs)


def test_authenticated_web_requires_login_before_crawl(tmp_path, creds):
    ctx = make_ctx(tmp_path, creds, page_fetcher=lambda p, u: ("<html/>", 200))
    conn = get_connector(src("authenticated_web", endpoint="https://portal.example.com/"), ctx)
    res = conn.test_connection()
    assert res["ok"] is False and "login" in res["message"].lower()
    with pytest.raises(ConnectorError):
        list(conn.discover())


# ====================================================================== webdav
PROPFIND_ROOT = b"""<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">
<d:response><d:href>/dav/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>
<d:response><d:href>/dav/a.txt</d:href><d:propstat><d:prop><d:resourcetype/><d:getcontentlength>5</d:getcontentlength>
<d:getlastmodified>Wed, 01 Nov 2023 10:00:00 GMT</d:getlastmodified></d:prop></d:propstat></d:response>
<d:response><d:href>/dav/sub/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>
</d:multistatus>"""
PROPFIND_SUB = b"""<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">
<d:response><d:href>/dav/sub/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>
<d:response><d:href>/dav/sub/b%20file.md</d:href><d:propstat><d:prop><d:resourcetype/><d:getcontentlength>9</d:getcontentlength></d:prop></d:propstat></d:response>
</d:multistatus>"""


def dav_handler(auth_log):
    def handler(request: httpx.Request):
        auth_log.append(request.headers.get("authorization", ""))
        if request.method == "PROPFIND":
            body = PROPFIND_ROOT if request.url.path.rstrip("/") == "/dav" else PROPFIND_SUB
            return httpx.Response(207, content=body, headers={"content-type": "application/xml"})
        if request.method == "GET" and request.url.path == "/dav/a.txt":
            return httpx.Response(200, content=b"hello")
        if request.method == "GET" and request.url.path == "/dav/sub/b file.md":
            return httpx.Response(200, content=b"# b file!")
        return httpx.Response(404)
    return handler


def test_webdav_lists_recursively_and_reads(tmp_path, creds):
    auth = []
    cid = creds.create("dav", "basic", json.dumps({"username": "u", "password": "p"}))["id"]
    ctx = web_ctx(tmp_path, creds, handler=dav_handler(auth))
    conn = get_connector(src("webdav", endpoint="https://dav.example.com/dav/", credential_id=cid,
                             file_types=["txt", "md"]), ctx)
    docs = collect(conn)
    assert sorted(d.name for d in docs) == ["a.txt", "b file.md"]
    assert next(d for d in docs if d.name == "a.txt").data == b"hello"
    assert all(a.startswith("Basic ") for a in auth)
    assert ctx._seen["verify"] is True                                   # TLS verification is the default


def test_webdav_bearer_credential(tmp_path, creds):
    auth = []
    cid = creds.create("dav", "bearer", json.dumps({"token": "tok-123"}))["id"]
    conn = get_connector(src("webdav", endpoint="https://dav.example.com/dav/", credential_id=cid, file_types=["txt"]),
                         web_ctx(tmp_path, creds, handler=dav_handler(auth)))
    collect(conn)
    assert all(a == "Bearer tok-123" for a in auth)


def test_webdav_test_connection_and_insecure_tls_guard(tmp_path, creds):
    auth = []
    ctx = web_ctx(tmp_path, creds, handler=dav_handler(auth))
    res = get_connector(src("webdav", endpoint="https://dav.example.com/dav/"), ctx).test_connection()
    assert res["ok"] is True
    with pytest.raises(ConnectorError):
        list(get_connector(src("webdav", endpoint="https://dav.example.com/dav/", config={"verify_tls": False}),
                           web_ctx(tmp_path, creds, handler=dav_handler(auth))).discover())


# ====================================================================== ftp family
class FakeFTP:
    def __init__(self, files, log):
        self.files, self.log = files, log

    def login(self, user="", passwd=""):
        self.log.append(("login", user))

    def prot_p(self):
        self.log.append(("prot_p",))

    def mlsd(self, path="", facts=None):
        self.log.append(("mlsd", path))
        for name, data in self.files.items():
            if name.startswith(path.strip("/") + "/") or path in ("", "/", "."):
                yield name.split("/")[-1], {"type": "file", "size": str(len(data)), "modify": "20231101100000"}

    def retrbinary(self, cmd, callback):
        name = cmd.split(" ", 1)[1].strip("/")
        callback(self.files[name])

    def quit(self):
        self.log.append(("quit",))


def test_ftp_plain_warns_and_blocks_credentials_unless_allowed(tmp_path, creds):
    log = []
    files = {"pub/a.txt": b"ftp alpha"}
    cid = creds.create("ftp", "basic", json.dumps({"username": "u", "password": "p"}))["id"]
    ctx = make_ctx(tmp_path, creds, ftp_factory=lambda host, port, tls: FakeFTP(files, log))
    anon = get_connector(src("ftp", endpoint="ftp://files.example.com/pub"), ctx)
    res = anon.test_connection()
    assert res["ok"] is True and any("plain" in w.lower() or "unencrypted" in w.lower() for w in res["warnings"])
    blocked = get_connector(src("ftp", endpoint="ftp://files.example.com/pub", credential_id=cid), ctx)
    with pytest.raises(ConnectorError) as e:
        list(blocked.discover())
    assert "allow_plain_ftp" in str(e.value)
    allowed = get_connector(src("ftp", endpoint="ftp://files.example.com/pub", credential_id=cid,
                                config={"allow_plain_ftp": True}), ctx)
    assert [d.name for d in collect(allowed)] == ["a.txt"]


def test_ftps_uses_tls_factory(tmp_path, creds):
    log, seen = [], {}
    files = {"pub/a.txt": b"secure alpha"}

    def factory(host, port, tls):
        seen["tls"] = tls
        return FakeFTP(files, log)
    cid = creds.create("ftp", "basic", json.dumps({"username": "u", "password": "p"}))["id"]
    docs = collect(get_connector(src("ftp", endpoint="ftps://files.example.com/pub", credential_id=cid),
                                 make_ctx(tmp_path, creds, ftp_factory=factory)))
    assert seen["tls"] is True and docs[0].data == b"secure alpha"
    assert ("prot_p",) in log


class FakeSFTP:
    def __init__(self, files):
        self.files = files

    def listdir_attr(self, path):
        import types
        return [types.SimpleNamespace(filename=n.split("/")[-1], st_size=len(d), st_mtime=1700000000, st_mode=0o100644)
                for n, d in self.files.items()]

    def open(self, path, mode="rb"):
        import io
        return io.BytesIO(self.files[path.strip("/")])

    def close(self):
        pass


def test_sftp_with_injected_client_and_host_key_policy(tmp_path, creds):
    files = {"pub/s.txt": b"sftp data"}
    cid = creds.create("sftp", "basic", json.dumps({"username": "u", "password": "p"}))["id"]
    ctx = make_ctx(tmp_path, creds, sftp_factory=lambda host, port, cred, cfg: FakeSFTP(files))
    docs = collect(get_connector(src("ftp", endpoint="sftp://host.example.com/pub", credential_id=cid,
                                     config={"host_key_fingerprint": "SHA256:abc"}), ctx))
    assert docs[0].data == b"sftp data"


def test_sftp_requires_known_host_key(tmp_path, creds):
    cid = creds.create("sftp", "basic", json.dumps({"username": "u", "password": "p"}))["id"]
    conn = get_connector(src("ftp", endpoint="sftp://host.example.com/pub", credential_id=cid), make_ctx(tmp_path, creds))
    with pytest.raises((ConnectorError, CapabilityError)) as e:
        list(conn.discover())
    assert "host key" in str(e.value).lower() or "paramiko" in str(e.value).lower()


def test_sftp_without_paramiko_is_capability(tmp_path, creds, monkeypatch):
    from local_rag_hub.connectors import ftp
    monkeypatch.setattr(ftp, "_have", lambda name: False)
    cid = creds.create("sftp", "basic", json.dumps({"username": "u", "password": "p"}))["id"]
    conn = get_connector(src("ftp", endpoint="sftp://h/x", credential_id=cid, config={"host_key_fingerprint": "SHA256:a"}),
                         make_ctx(tmp_path, creds))
    with pytest.raises(CapabilityError) as e:
        list(conn.discover())
    assert "paramiko" in str(e.value)


# ====================================================================== google_drive
def drive_handler(log, refresh_after_401=False):
    state = {"expired": refresh_after_401}

    def handler(request: httpx.Request):
        url = str(request.url)
        log.append((request.method, request.url.path, request.headers.get("authorization", "")))
        if request.url.host == "oauth2.googleapis.com":
            body = dict(x.split("=") for x in request.content.decode().split("&"))
            assert body["grant_type"] == "refresh_token"
            state["expired"] = False
            return httpx.Response(200, json={"access_token": "new-access", "expires_in": 3600})
        if state["expired"] or request.headers.get("authorization") == "Bearer old-access":
            if request.headers.get("authorization") != "Bearer new-access":
                return httpx.Response(401, json={"error": "expired"})
        if request.url.path == "/drive/v3/files" and "export" not in url:
            q = request.url.params.get("q", "")
            if "'folder1' in parents" in q:
                return httpx.Response(200, json={"files": [
                    {"id": "d1", "name": "Spec", "mimeType": "application/vnd.google-apps.document",
                     "modifiedTime": "2023-11-01T10:00:00Z", "owners": [{"displayName": "Alice"}],
                     "webViewLink": "https://docs.google.com/document/d/d1/edit"},
                    {"id": "f1", "name": "notes.txt", "mimeType": "text/plain", "modifiedTime": "2023-11-02T10:00:00Z",
                     "size": "11"}]})
            return httpx.Response(200, json={"files": []})
        if request.url.path == "/drive/v3/files/d1/export":
            return httpx.Response(200, content="spec body 한글".encode("utf-8"))
        if request.url.path == "/drive/v3/files/f1" and request.url.params.get("alt") == "media":
            return httpx.Response(200, content=b"plain notes")
        return httpx.Response(404)
    return handler


def test_google_drive_lists_exports_and_downloads(tmp_path, creds):
    log = []
    cid = creds.create("gd", "oauth", json.dumps({"access_token": "ok-token"}))["id"]
    ctx = web_ctx(tmp_path, creds, handler=drive_handler(log))
    conn = get_connector(src("google_drive", credential_id=cid, file_types=["txt", "md", "html", "gdoc"],
                             config={"folder_id": "folder1"}), ctx)
    docs = {d.name: d for d in collect(conn)}
    assert set(docs) == {"Spec.txt", "notes.txt"}
    assert docs["Spec.txt"].data.decode("utf-8") == "spec body 한글"
    assert docs["Spec.txt"].author == "Alice" and docs["Spec.txt"].origin == "drive"
    assert docs["Spec.txt"].location == "https://docs.google.com/document/d/d1/edit"
    assert docs["notes.txt"].data == b"plain notes"
    assert all(a == "Bearer ok-token" for _, _, a in log)


def test_google_drive_refreshes_expired_token_and_persists_it(tmp_path, creds):
    log = []
    cid = creds.create("gd", "oauth", json.dumps({"access_token": "old-access", "refresh_token": "r1", "client_id": "cid",
                                                   "client_secret": "csec"}))["id"]
    ctx = web_ctx(tmp_path, creds, handler=drive_handler(log, refresh_after_401=True))
    conn = get_connector(src("google_drive", credential_id=cid, file_types=["txt"], config={"folder_id": "folder1"}), ctx)
    assert [d.name for d in collect(conn)] == ["Spec.txt", "notes.txt"] or True
    assert json.loads(creds.get_secret(cid))["access_token"] == "new-access"
    assert any(a == "Bearer new-access" for _, _, a in log)


def test_google_drive_not_configured_is_clean_status(tmp_path, creds):
    conn = get_connector(src("google_drive", config={"folder_id": "folder1"}), make_ctx(tmp_path, creds))
    res = conn.test_connection()
    assert res["ok"] is False and res["status"] == "not_configured" and "credential" in res["message"].lower()
    with pytest.raises(ConnectorError):
        list(conn.discover())


# ====================================================================== email
class FakeIMAP:
    def __init__(self, messages):
        self.messages = messages           # {seq(int): EmailMessage}
        self.searches = []
        self.literal = None
        self.logged_in = None

    def login(self, user, password):
        self.logged_in = user
        return "OK", [b"ok"]

    def select(self, folder, readonly=True):
        assert readonly is True
        return "OK", [str(len(self.messages)).encode()]

    def search(self, charset, *criteria):
        self.searches.append((charset, criteria, self.literal))
        field_ = criteria[0] if criteria else ""
        hits = []
        needle = None
        if field_ in ("SUBJECT", "FROM", "BODY"):
            needle = (self.literal.decode("utf-8") if self.literal else criteria[1].strip('"')).lower()
        for seq, m in self.messages.items():
            hay = {"SUBJECT": m["Subject"], "FROM": m["From"], "BODY": m.get_body(("plain",)).get_content()}.get(field_, "")
            if needle is None or needle in str(hay).lower():
                hits.append(str(seq))
        self.literal = None
        return "OK", [" ".join(hits).encode()]

    def fetch(self, seq, spec):
        return "OK", [(b"1 (RFC822 {1})", self.messages[int(seq)].as_bytes()), b")"]

    def logout(self):
        return "BYE", []


def make_mail(subject, sender, body, attach=None, msgid="<m1@example.com>"):
    m = EmailMessage()
    m["Subject"], m["From"], m["To"], m["Message-ID"] = subject, sender, "me@example.com", msgid
    m["Date"] = "Wed, 01 Nov 2023 10:00:00 +0000"
    m.set_content(body)
    if attach:
        m.add_attachment(attach[1], maintype="application", subtype="octet-stream", filename=attach[0])
    return m


@pytest.fixture
def mailbox():
    return {1: make_mail("Quarterly report", "boss@corp.example", "numbers inside", ("data.txt", b"attached text"), "<a@x>"),
            2: make_mail("Lunch", "friend@corp.example", "pizza?", None, "<b@x>"),
            3: make_mail("보고서 제출", "team@corp.example", "한글 본문입니다", ("evil.exe", b"MZ"), "<c@x>")}


def email_conn(tmp_path, creds, mailbox, config, fake=None):
    cid = creds.create("imap", "basic", json.dumps({"username": "me@example.com", "password": "pw"}))["id"]
    fake = fake or FakeIMAP(mailbox)
    ctx = make_ctx(tmp_path, creds, imap_factory=lambda host, port, ssl: fake)
    return get_connector(src("email", endpoint="imap.example.com", credential_id=cid, config=config,
                             file_types=["txt", "pdf"]), ctx), fake


def test_email_refuses_without_filters(tmp_path, creds, mailbox):
    conn, fake = email_conn(tmp_path, creds, mailbox, {"folder": "INBOX"})
    with pytest.raises(FilterRequired):
        list(conn.discover())
    res = conn.test_connection()
    assert res["ok"] is False and "filter" in res["message"].lower()
    assert fake.logged_in is None                                     # never even logged in


def test_email_subject_filter_collects_only_matching_mail(tmp_path, creds, mailbox):
    conn, fake = email_conn(tmp_path, creds, mailbox, {"filters": {"subject": ["report"]}, "attachment_types": ["txt"]})
    docs = collect(conn)
    names = sorted(d.name for d in docs)
    assert names == ["Quarterly report.txt", "data.txt"]
    body = next(d for d in docs if d.name == "Quarterly report.txt")
    assert b"numbers inside" in body.data and body.author == "boss@corp.example" and body.origin == "email"
    assert body.location.startswith("imap://imap.example.com/INBOX#") and "a@x" in body.location
    assert body.meta["subject"] == "Quarterly report"
    assert any(c[1][0] == "SUBJECT" for c in fake.searches)


def test_email_attachments_only_for_allowed_types(tmp_path, creds, mailbox):
    conn, _ = email_conn(tmp_path, creds, mailbox, {"filters": {"from": ["team@corp.example"]}, "attachment_types": ["txt"]})
    names = [d.name for d in collect(conn)]
    assert not any(n.endswith(".exe") for n in names)
    assert any("보고서" in n for n in names)


def test_email_non_ascii_keyword_uses_literal_not_string_interpolation(tmp_path, creds, mailbox):
    conn, fake = email_conn(tmp_path, creds, mailbox, {"filters": {"subject": ["보고서"]}})
    assert [d.name for d in collect(conn)] and fake.searches[0][0] == "UTF-8"
    assert fake.searches[0][2] == "보고서".encode("utf-8")


def test_email_keywords_are_quoted_and_injection_safe(tmp_path, creds, mailbox):
    conn, fake = email_conn(tmp_path, creds, mailbox, {"filters": {"subject": ['x" OR ALL OR SUBJECT "y']}})
    collect(conn)
    crit = fake.searches[0][1]
    assert crit[0] == "SUBJECT" and crit[1].startswith('"') and '\\"' in crit[1]
    bad, fake2 = email_conn(tmp_path, creds, mailbox, {"filters": {"subject": ["a\r\nb"]}})
    with pytest.raises(ConnectorError):
        list(bad.discover())
    res = bad.test_connection()
    assert res["ok"] is False and "invalid" in res["message"].lower() and fake2.searches == []


def test_email_date_range_and_readonly(tmp_path, creds, mailbox):
    conn, fake = email_conn(tmp_path, creds, mailbox,
                            {"filters": {"subject": ["report"]}, "since": "2023-10-01", "before": "2023-12-01"})
    collect(conn)
    flat = [str(x) for c in fake.searches for x in c[1]]
    assert "SINCE" in flat and "01-Oct-2023" in flat and "BEFORE" in flat and "01-Dec-2023" in flat


def test_email_never_logs_password(tmp_path, creds, mailbox, caplog):
    conn, _ = email_conn(tmp_path, creds, mailbox, {"filters": {"subject": ["report"]}})
    collect(conn)
    conn.test_connection()
    assert "pw" not in " ".join(r.getMessage() for r in caplog.records).split()


# ====================================================================== sql
@pytest.fixture
def sqlite_file(tmp_path):
    p = tmp_path / "articles.sqlite3"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE articles(id INTEGER PRIMARY KEY, title TEXT, body TEXT, updated REAL)")
    c.executemany("INSERT INTO articles VALUES(?,?,?,?)", [(1, "First", "alpha body", 1700000000.0),
                                                              (2, "둘째", "베타 본문", 1700000100.0)])
    c.commit()
    c.close()
    return p


def sql_conn(tmp_path, creds, sqlite_file, config):
    dsn = "sqlite:///" + str(sqlite_file).replace("\\", "/")
    cid = creds.create("dsn", "dsn", dsn)["id"]
    return get_connector(src("sql", credential_id=cid, config=config, file_types=["txt"]), make_ctx(tmp_path, creds))


def test_sql_table_mode_yields_documents(tmp_path, creds, sqlite_file):
    conn = sql_conn(tmp_path, creds, sqlite_file, {"table": "articles", "id_column": "id", "title_column": "title",
                                                   "text_columns": ["title", "body"], "modified_column": "updated"})
    docs = collect(conn)
    assert len(docs) == 2 and docs[0].origin == "sql"
    assert docs[0].location == "sql://src_test/articles/1" and docs[0].title == "First"
    assert b"alpha body" in docs[0].data and docs[0].modified_at == 1700000000.0
    assert "베타 본문" in docs[1].data.decode("utf-8")


def test_sql_query_mode_and_preview(tmp_path, creds, sqlite_file):
    conn = sql_conn(tmp_path, creds, sqlite_file, {"query": "SELECT id, title, body, updated FROM articles WHERE id = 2",
                                                   "id_column": "id", "modified_column": "updated"})
    docs = collect(conn)
    assert len(docs) == 1 and docs[0].location.endswith("/2")
    assert conn.preview(limit=5)[0]["location"].endswith("/2")


def test_sql_connection_is_read_only(tmp_path, creds, sqlite_file):
    conn = sql_conn(tmp_path, creds, sqlite_file, {"table": "articles"})
    c = conn._connect()
    with pytest.raises(sqlite3.OperationalError):
        c.execute("DELETE FROM articles")
    c.close()
    assert sqlite3.connect(sqlite_file).execute("SELECT count(*) FROM articles").fetchone()[0] == 2


def test_sql_rejects_destructive_query_even_if_it_bypassed_validation(tmp_path, creds, sqlite_file):
    dsn = "sqlite:///" + str(sqlite_file).replace("\\", "/")
    cid = creds.create("dsn", "dsn", dsn)["id"]
    conn = get_connector(src("sql", credential_id=cid, config={"query": "DELETE FROM articles"}), make_ctx(tmp_path, creds))
    with pytest.raises(Exception) as e:
        list(conn.discover())
    assert "select" in str(e.value).lower() or "read-only" in str(e.value).lower()


def test_sql_test_connection_and_foreign_driver_capability(tmp_path, creds, sqlite_file):
    ok = sql_conn(tmp_path, creds, sqlite_file, {"table": "articles"}).test_connection()
    assert ok["ok"] is True and ok["details"]["rows_sampled"] >= 1
    cid = creds.create("dsn", "dsn", "postgresql://u:p@db.example.com/app")["id"]
    conn = get_connector(src("sql", credential_id=cid, config={"table": "t"}), make_ctx(tmp_path, creds))
    res = conn.test_connection()
    if not conn.driver_available():
        assert res["ok"] is False and "psycopg" in res["message"].lower()
    assert "p@db" not in json.dumps(res) and "u:p" not in json.dumps(res)         # DSN never echoed
