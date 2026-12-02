"""FastAPI application: REST /api/v1, /health, /ready, static admin UI, auth, security headers."""
import os
import hmac
import ipaddress
import secrets
import sys
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import List, Optional

from fastapi import BackgroundTasks, Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__, parsers
from .config import SEARCH_MODES, is_loopback
from .connectors import CONNECTORS, get_connector
from .connectors.authenticated_web import AuthenticatedWeb
from .credentials import CredentialError
from .errors import CapabilityError, ConnectorError
from .folder_picker import FolderPickerError, pick_windows_folder, register_allowed_root
from .security import Principal, SCOPES, redact, security_headers
from .services import Hub, _have
from .sources import ValidationError

JOB_STATUSES = ("queued", "running", "succeeded", "partial", "failed", "cancelled")
SESSION_COOKIE = "lrh_session"
FORM_COOKIE = "lrh_form"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class SafeJSONResponse(JSONResponse):
    """Every JSON body passes through redact(): a last line of defence against leaking secret-looking values."""

    def render(self, content) -> bytes:
        return super().render(redact(content))


class FailedAuthLimiter:
    def __init__(self, max_failures: int = 15, window: float = 60.0, now=time.monotonic):
        self.max_failures, self.window, self.now = max_failures, window, now
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def blocked(self, ip: str) -> bool:
        with self._lock:
            q = self._hits[ip]
            cutoff = self.now() - self.window
            while q and q[0] < cutoff:
                q.popleft()
            return len(q) >= self.max_failures

    def record(self, ip: str) -> None:
        with self._lock:
            self._hits[ip].append(self.now())


def ui_dir() -> Path:
    override = os.environ.get("LRH_UI_DIR")
    if override:
        return Path(override)
    here = Path(__file__).resolve()
    for cand in (here.parent / "ui", here.parents[2] / "ui"):
        if cand.is_dir():
            return cand
    return here.parent / "ui"


def _host_only(host_header: str) -> str:
    h = (host_header or "").strip()
    if h.startswith("["):
        return h.split("]")[0] + "]"
    return h.rsplit(":", 1)[0] if ":" in h else h


def create_app(hub: Hub) -> FastAPI:
    from urllib.parse import urlsplit

    from .mcp_server import http_server

    mcp = http_server(hub)
    app = FastAPI(title="Local RAG Hub", version=__version__, default_response_class=SafeJSONResponse,
                  docs_url=None, redoc_url=None, openapi_url=None, lifespan=mcp.lifespan)
    limiter = FailedAuthLimiter()
    loopback = is_loopback(hub.settings.host)
    allowed_hosts = {"127.0.0.1", "localhost", "[::1]"}
    if hub.settings.host not in ("0.0.0.0", "::"):
        allowed_hosts.add(hub.settings.host.lower())
    public = urlsplit(hub.settings.public_origin)
    if public.netloc:
        allowed_hosts.add(_host_only(public.netloc).lower())

    def peer(request):
        return request.client.host if request.client else "unknown"

    def external(request):
        return bool(public.netloc and request.headers.get("host", "").lower() == public.netloc.lower())

    def local_recovery(request):
        try:
            addr = ipaddress.ip_address(peer(request))
            actual_loopback = (getattr(addr, "ipv4_mapped", None) or addr).is_loopback
        except ValueError:
            actual_loopback = False
        return (actual_loopback and _host_only(request.headers.get("host", "")).lower() in
                {"localhost", "127.0.0.1", "[::1]"} and not any(
                    k == "forwarded" or k.startswith("x-forwarded-") for k in request.headers))

    def check_origin(request, required=True):
        host = request.headers.get("host", "")
        scheme = "https" if external(request) else request.url.scheme
        origin = request.headers.get("origin")
        if (required or origin) and origin != f"{scheme}://{host}":
            raise HTTPException(403, "same-origin request required")

    def csrf_matches(request, expected):
        provided = request.headers.get("x-csrf-token", "")
        check_origin(request)
        if not expected or not provided.isascii() or not hmac.compare_digest(provided, expected):
            raise HTTPException(403, "valid CSRF token required")

    def browser_session(request):
        return hub.admin.session(request.cookies.get(SESSION_COOKIE, ""))

    def set_cookie(response, request, key, token, max_age):
        response.set_cookie(key, token, httponly=True, samesite="strict", path="/",
                            secure=external(request) or request.url.scheme == "https", max_age=max_age)

    def browser_only(request: Request):
        row = browser_session(request)
        if not row:
            raise HTTPException(401, "administrator login required")
        if request.method not in SAFE_METHODS:
            csrf_matches(request, row["csrf"])
        return row

    # ------------------------------------------------------------------ middleware
    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = request.headers.get("host", "")
        host_name = _host_only(host).lower()
        explicit_ip = False
        if not loopback and hub.settings.host in ("0.0.0.0", "::"):
            try:
                explicit_ip = not ipaddress.ip_address(host_name.strip("[]")).is_unspecified
            except ValueError:
                pass
        if host_name not in allowed_hosts and not explicit_ip:
            resp = SafeJSONResponse({"error": "unexpected Host header"}, status_code=400)
        else:
            try:
                if request.url.path in {"/ui", "/ui/", "/ui/index.html"}:
                    resp = RedirectResponse("/admin", status_code=303)
                else:
                    resp = await call_next(request)
            except Exception as e:                                   # last resort: never leak details
                hub.logs.log("error", "api", "unhandled %s on %s" % (type(e).__name__, request.url.path))
                resp = SafeJSONResponse({"error": "internal error"}, status_code=500)
        for k, v in security_headers().items():
            resp.headers[k] = v
        return resp

    # ------------------------------------------------------------------ errors
    @app.exception_handler(ValidationError)
    async def _validation(request, exc):
        return SafeJSONResponse({"error": str(exc)}, status_code=422)

    @app.exception_handler(KeyError)
    async def _notfound(request, exc):
        return SafeJSONResponse({"error": "not found"}, status_code=404)

    @app.exception_handler(CapabilityError)
    async def _capability(request, exc):
        return SafeJSONResponse({"error": str(exc), "requires": exc.requires}, status_code=501)

    @app.exception_handler(ConnectorError)
    async def _connector(request, exc):
        return SafeJSONResponse({"error": str(exc)}, status_code=502)

    @app.exception_handler(CredentialError)
    async def _credential(request, exc):
        return SafeJSONResponse({"error": str(exc)}, status_code=422)

    @app.exception_handler(Exception)
    async def _unexpected(request, exc):
        hub.logs.log("error", "api", "unhandled %s on %s" % (type(exc).__name__, request.url.path))
        return SafeJSONResponse({"error": "internal error"}, status_code=500)

    # ------------------------------------------------------------------ auth
    def principal(request: Request):
        if (request.url.path.startswith(api + "/") and not request.headers.get("authorization")
                and not request.headers.get("x-api-key") and request.cookies.get(SESSION_COOKIE)):
            row = browser_only(request)
            return Principal("browser", row["name"], "admin")
        return api_principal(request)

    def api_principal(request):
        ip = peer(request)
        check_origin(request, required=False)
        if limiter.blocked(ip):
            raise HTTPException(status_code=429, detail="too many failed authentication attempts; wait a minute")
        header = request.headers.get("authorization", "")
        key = header[7:].strip() if header.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
        p = hub.keys.authenticate(key)
        if p is None:
            limiter.record(ip)
            raise HTTPException(status_code=401, detail="valid API key required", headers={"WWW-Authenticate": "Bearer"})
        return p

    def need_read(p=Depends(principal)):
        return p

    def need_admin(p=Depends(principal)):
        if not p.allows("admin"):
            raise HTTPException(status_code=403, detail="admin API key required")
        return p

    # ------------------------------------------------------------------ public endpoints
    @app.get("/health")
    def health():
        return {"status": "ok", "version": __version__, "instance": getattr(hub, "instance_id", None)}

    @app.get("/ready")
    def ready():
        try:
            hub.db.query_one("SELECT 1")
            database_ok = True
        except Exception:
            database_ok = False
        try:
            hub.vector.ready()
            vector_ok = True
        except Exception:
            vector_ok = False
        checks = {"database": database_ok, "vector": vector_ok, "mcp": mcp.available,
                  "scheduler": not hub.settings.scheduler_enabled or hub.scheduler.running}
        ok = all(checks.values())
        return SafeJSONResponse({"ready": ok, "checks": checks, "needs_setup": not hub.admin.configured(),
                                 "version": __version__}, status_code=200 if ok else 503)

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/admin")

    api = "/api/v1"

    @app.get("/admin", include_in_schema=False)
    def admin_page(request: Request):
        if not browser_session(request):
            return RedirectResponse("/login", status_code=303)
        return FileResponse(ui_dir() / "index.html")

    @app.get("/login", include_in_schema=False)
    def login_page():
        return FileResponse(ui_dir() / "index.html")

    @app.get("/recover", include_in_schema=False)
    def recovery_page(request: Request):
        if not local_recovery(request):
            raise HTTPException(404)
        return FileResponse(ui_dir() / "index.html")

    @app.get("/auth/form")
    def auth_form(request: Request):
        token = secrets.token_urlsafe(32)
        local = local_recovery(request)
        response = SafeJSONResponse({"csrf": token, "local_recovery": local,
                                     "bootstrap_available": local and not hub.admin.configured()})
        set_cookie(response, request, FORM_COOKIE, token, 600)
        return response

    @app.post("/auth/login")
    def login(request: Request, payload: dict = Body(...)):
        from .admin import ABSOLUTE

        csrf = request.cookies.get(FORM_COOKIE)
        csrf_matches(request, csrf)
        if local_recovery(request) and hub.admin.bootstrap_credentials(payload.get("username"), payload.get("password")):
            return {"bootstrap_required": True, "csrf": csrf}
        session = hub.admin.login(payload.get("username"), payload.get("password"), peer(request))
        if not session:
            raise HTTPException(401, "login rejected")
        token, csrf = session
        response = SafeJSONResponse({"csrf": csrf})
        response.delete_cookie(FORM_COOKIE)
        set_cookie(response, request, SESSION_COOKIE, token, ABSOLUTE)
        return response

    @app.post("/auth/bootstrap")
    def bootstrap(request: Request, payload: dict = Body(...)):
        from .admin import ABSOLUTE

        require_local(request)
        csrf_matches(request, request.cookies.get(FORM_COOKIE))
        session = hub.admin.bootstrap(payload.get("username"), payload.get("password"),
                                      payload.get("new_password"), peer(request))
        if not session:
            raise HTTPException(401, "bootstrap login rejected")
        token, csrf = session
        response = SafeJSONResponse({"csrf": csrf})
        response.delete_cookie(FORM_COOKIE)
        set_cookie(response, request, SESSION_COOKIE, token, ABSOLUTE)
        return response

    @app.get("/auth/session")
    def session_info(request: Request, row=Depends(browser_only)):
        return {"name": row["name"], "csrf": row["csrf"], "local_recovery": local_recovery(request)}

    @app.post("/auth/logout")
    @app.post("/auth/logout-all")
    def logout(request: Request, row=Depends(browser_only)):
        if request.url.path.endswith("-all"):
            hub.admin.revoke_all(row["name"])
        else:
            hub.admin.logout(request.cookies[SESSION_COOKIE])
        response = Response(status_code=204)
        response.delete_cookie(SESSION_COOKIE)
        return response

    @app.post("/auth/password")
    def change_password(payload: dict = Body(...), row=Depends(browser_only)):
        hub.admin.change_password(row["name"], payload.get("current"), payload.get("new_password"))
        response = Response(status_code=204)
        response.delete_cookie(SESSION_COOKIE)
        return response

    def require_local(request):
        if not local_recovery(request):
            raise HTTPException(404)

    @app.get("/auth/recovery/settings")
    def recovery_settings(request: Request, row=Depends(browser_only)):
        require_local(request)
        return hub.admin.recovery_status(row["name"])

    @app.post("/auth/recovery/settings")
    def recovery_configure(request: Request, payload: dict = Body(...), row=Depends(browser_only)):
        require_local(request)
        mail = hub.admin.configure_recovery(row["name"], payload.get("email"), payload.get("channel"),
                                             payload.get("current"), peer(request))
        return {"sent": bool(mail and hub.admin.send(*mail))}

    @app.post("/auth/recovery/resend")
    def recovery_resend(request: Request, row=Depends(browser_only)):
        require_local(request)
        mail = hub.admin.issue(row["name"], "verify", peer(request))
        return {"sent": bool(mail and hub.admin.send(*mail))}

    @app.post("/auth/recovery/verify")
    def recovery_verify(request: Request, payload: dict = Body(...), row=Depends(browser_only)):
        require_local(request)
        ok, _ = hub.admin.confirm(row["name"], "verify", payload.get("code"))
        if not ok:
            raise HTTPException(400, "invalid or expired code")
        return {"verified": True}

    @app.post("/auth/recovery/request", status_code=202)
    def recovery_request(request: Request, background: BackgroundTasks, payload: dict = Body(...)):
        require_local(request)
        csrf_matches(request, request.cookies.get(FORM_COOKIE))
        mail = hub.admin.issue(payload.get("username"), "reset", peer(request))
        if mail:
            background.add_task(hub.admin.send, *mail)
        return {"message": "If email recovery is available, a code will be sent."}

    @app.post("/auth/recovery/reset")
    def recovery_reset(request: Request, background: BackgroundTasks, payload: dict = Body(...)):
        require_local(request)
        csrf_matches(request, request.cookies.get(FORM_COOKIE))
        ok, mail = hub.admin.confirm(payload.get("username"), "reset", payload.get("code"), payload.get("new_password"))
        if not ok:
            raise HTTPException(400, "invalid or expired code")
        background.add_task(hub.admin.send, *mail)
        response = Response(status_code=204, background=background)
        response.delete_cookie(FORM_COOKIE)
        response.delete_cookie(SESSION_COOKIE)
        return response

    @app.api_route("/mcp", methods=["GET", "POST", "DELETE", "OPTIONS"], include_in_schema=False)
    async def mcp_endpoint(request: Request):
        p = api_principal(request)
        return mcp.response(request, p)

    @app.get(api + "/openapi.json", include_in_schema=False)
    def openapi(_=Depends(need_read)):
        return app.openapi()

    @app.get(api + "/whoami")
    def whoami(p=Depends(need_read)):
        return {"key_id": p.key_id, "name": p.name, "scope": p.scope}

    # ------------------------------------------------------------------ status / capabilities / settings
    @app.get(api + "/status")
    def status(_=Depends(need_read)):
        db = hub.db
        counts = {s: 0 for s in JOB_STATUSES}
        for r in db.query("SELECT status, count(*) c FROM jobs GROUP BY status"):
            counts[r["status"]] = r["c"]
        return {"version": __version__, "sources": db.query_one("SELECT count(*) c FROM sources")["c"],
                "documents": db.query_one("SELECT count(*) c FROM documents WHERE status='active'")["c"],
                "chunks": db.query_one("SELECT count(*) c FROM chunks")["c"], "jobs": counts,
                "schedules": db.query_one("SELECT count(*) c FROM schedules")["c"],
                "channels": db.query_one("SELECT count(*) c FROM channels")["c"],
                "disk_free_mb": hub.disk_free_mb(), "recent_jobs": hub.jobs.list(limit=5)}

    @app.get(api + "/capabilities")
    def capabilities(_=Depends(need_read)):
        conns = {t: c.capability() for t, c in CONNECTORS.items()}
        return {"connectors": conns, "parsers": parsers.capabilities(),
                "embedding": {"active": hub.settings.embedding_backend,
                              "available": {"hash": True, "sentence-transformers": _have("sentence_transformers")}},
                "vector": {"active": hub.settings.vector_backend,
                           "available": {"sqlite": True, "chroma": _have("chromadb")}},
                "credentials": {"backend": hub.credentials.backend.name, "dpapi_available": sys.platform == "win32"},
                "search_modes": list(SEARCH_MODES), "scheduler": {"enabled": hub.settings.scheduler_enabled},
                "mcp": {"available": mcp.available, "dependency_installed": _have("mcp")},
                "admin_auth": {"backend": hub.settings.password_backend,
                               "alternate_backend": hub.settings.password_backend != "argon2-cffi",
                               "configured": hub.admin.configured()}}

    @app.get(api + "/settings")
    def settings(_=Depends(need_read)):
        s = hub.settings
        return {"host": s.host, "port": s.port, "data_dir": str(s.data_dir), "sqlite_path": str(s.sqlite_path),
                "chroma_path": str(s.chroma_path), "default_search_mode": s.default_search_mode,
                "default_file_types": s.default_file_types, "allowed_roots": [str(p) for p in s.allowed_roots],
                "max_file_size_mb": s.max_file_size_mb, "log_retention_days": s.log_retention_days,
                "log_max_rows": s.log_max_rows, "log_max_mb": s.log_max_mb, "min_free_mb": s.min_free_mb,
                "embedding_backend": s.embedding_backend, "vector_backend": s.vector_backend,
                "scheduler_enabled": s.scheduler_enabled, "job_workers": s.job_workers}

    def local_operator(request: Request, row=Depends(browser_only)):
        require_local(request)
        return row

    @app.get(api + "/server")
    def server_status(request: Request, _=Depends(browser_only)):
        from .watchdog import read_status
        manager = getattr(hub, "server_manager", None)
        return {"available": bool(manager), "local_controls": bool(manager and local_recovery(request)),
                **(manager.status() if manager else {}), "watchdog": read_status(manager) if manager else {},
                "autostart": manager.task_status() if manager and local_recovery(request) else None}

    @app.post(api + "/server/{action}", status_code=202)
    def server_action(action: str, background: BackgroundTasks, payload: dict = Body(...), _=Depends(local_operator)):
        manager = getattr(hub, "server_manager", None)
        if not manager:
            raise HTTPException(503, "server controls unavailable")
        if action in ("stop", "restart") and payload.get("confirm") is True:
            background.add_task(manager.web_action, action)
        elif action == "autostart" and payload.get("confirm") is True and type(payload.get("enabled")) is bool:
            manager.configure_task(payload["enabled"], payload.get("watchdog") is True)
        else:
            raise HTTPException(422, "a valid action and explicit confirmation are required")
        return {"accepted": True}

    @app.get(api + "/server-autostart-preview")
    def server_task_preview(_=Depends(local_operator)):
        manager = getattr(hub, "server_manager", None)
        if not manager:
            raise HTTPException(503, "server controls unavailable")
        return {"xml": manager.preview_task()}

    @app.post(api + "/local-folders/pick")
    def local_folder_pick(payload: Optional[dict] = Body(default=None), _=Depends(local_operator)):
        """Open the native picker only for an authenticated, CSRF-protected loopback browser session."""
        payload = payload or {}
        initial = payload.get("initial")
        if initial is not None and not isinstance(initial, str):
            raise HTTPException(422, "initial folder must be text")
        try:
            selected = pick_windows_folder(initial=initial or None)
        except FolderPickerError as exc:
            raise HTTPException(503, str(exc)) from exc
        if not selected:
            return {"cancelled": True, "path": None, "added_to_allowed_roots": False,
                    "allowed_roots": [str(path) for path in hub.settings.allowed_roots]}
        try:
            path, added = register_allowed_root(
                hub.settings, Path(getattr(hub, "env_path", hub.settings.data_dir.parent / ".env")), selected
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"cancelled": False, "path": str(path), "added_to_allowed_roots": added,
                "allowed_roots": [str(root) for root in hub.settings.allowed_roots]}

    # ------------------------------------------------------------------ sources
    @app.get(api + "/sources")
    def list_sources(_=Depends(need_read)):
        return hub.sources.list()

    @app.post(api + "/sources", status_code=201)
    def create_source(payload: dict = Body(...), _=Depends(need_admin)):
        src = hub.sources.create(payload)
        hub.scheduler.sync_source(src)
        return src

    @app.get(api + "/sources/{sid}")
    def get_source(sid: str, _=Depends(need_read)):
        src = hub.sources.get(sid)
        if src is None:
            raise KeyError(sid)
        return src

    def _update_source(sid: str, payload: dict):
        src = hub.sources.update(sid, payload)
        hub.scheduler.sync_source(src)
        return src

    @app.patch(api + "/sources/{sid}")
    def patch_source(sid: str, payload: dict = Body(...), _=Depends(need_admin)):
        return _update_source(sid, payload)

    @app.put(api + "/sources/{sid}")
    def put_source(sid: str, payload: dict = Body(...), _=Depends(need_admin)):
        return _update_source(sid, payload)

    @app.delete(api + "/sources/{sid}", status_code=204)
    def delete_source(sid: str, _=Depends(need_admin)):
        if hub.sources.get(sid) is None:
            raise KeyError(sid)
        hub.sources.delete(sid)
        return Response(status_code=204)

    def _connector(sid: str):
        src = hub.sources.get(sid)
        if src is None:
            raise KeyError(sid)
        return src, get_connector(src, hub.ctx)

    @app.post(api + "/sources/{sid}/test")
    def test_source(sid: str, _=Depends(need_admin)):
        _, conn = _connector(sid)
        return conn.test_connection()

    @app.post(api + "/sources/{sid}/preview")
    def preview_source(sid: str, payload: Optional[dict] = Body(default=None), _=Depends(need_admin)):
        _, conn = _connector(sid)
        limit = int((payload or {}).get("limit", 20))
        return {"items": conn.preview(limit=max(1, min(limit, 200)))}

    @app.post(api + "/sources/{sid}/verify")
    def verify_source(sid: str, payload: Optional[dict] = Body(default=None), _=Depends(need_admin)):
        return hub.verify_source(sid, limit=max(1, min(int((payload or {}).get("limit", 5)), 50)))

    @app.post(api + "/sources/{sid}/index", status_code=202)
    def index_source(sid: str, payload: Optional[dict] = Body(None), _=Depends(need_admin)):
        return submit_index(sid, payload or {})

    @app.get(api + "/sources/{sid}/deletion-candidates")
    def deletion_candidates(sid: str, _=Depends(need_admin)):
        if not hub.sources.get(sid):
            raise KeyError(sid)
        return [dict(row) for row in hub.db.query(
            "SELECT d.id,d.location,d.title,c.missing_since,c.retained FROM deletion_candidates c "
            "JOIN documents d ON d.id=c.document_id WHERE c.source_id=? ORDER BY c.missing_since", (sid,))]

    @app.post(api + "/sources/{sid}/deletion-candidates/{document_id}/retain")
    def retain_candidate(sid: str, document_id: int, _=Depends(need_admin)):
        if not hub.db.execute("UPDATE deletion_candidates SET retained=1 WHERE source_id=? AND document_id=?",
                              (sid, document_id)).rowcount:
            raise KeyError(document_id)
        return {"retained": True}

    def _auth_web(sid: str) -> AuthenticatedWeb:
        src, conn = _connector(sid)
        if not isinstance(conn, AuthenticatedWeb):
            raise ValidationError("source %s is not an authenticated_web source" % src["name"])
        return conn

    @app.get(api + "/sources/{sid}/login-status")
    def login_status(sid: str, _=Depends(need_read)):
        return _auth_web(sid).profile_status()

    @app.post(api + "/sources/{sid}/login/start")
    def login_start(sid: str, _=Depends(need_admin)):
        return _auth_web(sid).start_login()

    @app.post(api + "/sources/{sid}/login/complete")
    def login_complete(sid: str, _=Depends(need_admin)):
        result = _auth_web(sid).mark_logged_in()
        hub.jobs.resume_source(sid)
        return result

    # ------------------------------------------------------------------ collections
    @app.get(api + "/collections")
    def list_collections(_=Depends(need_read)):
        return hub.collections.list()

    @app.post(api + "/collections", status_code=201)
    def create_collection(payload: dict = Body(...), _=Depends(need_admin)):
        return hub.collections.create(payload.get("name", ""), payload.get("description", ""))

    @app.delete(api + "/collections/{name}", status_code=204)
    def delete_collection(name: str, _=Depends(need_admin)):
        hub.collections.delete(name)
        return Response(status_code=204)

    # ------------------------------------------------------------------ jobs
    def submit_index(sid, payload):
        full = payload.get("full_reindex") is True
        if full and payload.get("confirm") != "REINDEX":
            raise ValidationError("full reindex may be expensive; confirm with REINDEX")
        return {"jobs": hub.jobs.submit(sid, trigger="manual", options={"full_reindex": full})}

    @app.post(api + "/index", status_code=202)
    def index_all(payload: Optional[dict] = Body(default=None), _=Depends(need_admin)):
        payload = payload or {}
        return submit_index(payload.get("source_id"), payload)

    @app.get(api + "/jobs")
    def list_jobs(status: Optional[str] = None, source_id: Optional[str] = None, limit: int = 100, _=Depends(need_read)):
        return hub.jobs.list(status=status, source_id=source_id, limit=limit)

    def _job(job_id: str) -> dict:
        job = hub.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    @app.get(api + "/jobs/{job_id}")
    def get_job(job_id: str, _=Depends(need_read)):
        return _job(job_id)

    @app.get(api + "/jobs/{job_id}/events")
    def job_events(job_id: str, since_id: int = 0, level: Optional[str] = None, stage: Optional[str] = None,
                   limit: int = 500, _=Depends(need_read)):
        _job(job_id)
        events = hub.jobs.events(job_id, since_id=since_id, level=level, stage=stage, limit=limit)
        return {"job": _job(job_id)["status"], "events": events, "last_id": events[-1]["id"] if events else since_id}

    @app.get(api + "/jobs/{job_id}/failed")
    def job_failed(job_id: str, _=Depends(need_read)):
        _job(job_id)
        return hub.jobs.failed_documents(job_id)

    @app.post(api + "/jobs/{job_id}/cancel")
    def job_cancel(job_id: str, _=Depends(need_admin)):
        _job(job_id)
        return {"cancelled": hub.jobs.cancel(job_id)}

    @app.post(api + "/jobs/{job_id}/retry", status_code=202)
    def job_retry(job_id: str, _=Depends(need_admin)):
        _job(job_id)
        return {"jobs": hub.jobs.retry_failed(job_id)}

    # ------------------------------------------------------------------ search
    def _search(query, mode, top_k, collection, source_ids, min_trust, verification, exclude_failed):
        try:
            return hub.search.search(query, mode=mode, top_k=top_k, collection=collection, source_ids=source_ids,
                                     min_trust=min_trust, verification=verification, exclude_failed=exclude_failed)
        except ValueError as e:
            raise ValidationError(str(e))

    @app.get(api + "/search")
    def search_get(q: str, mode: Optional[str] = None, top_k: int = 5, collection: Optional[str] = None,
                   source_id: Optional[List[str]] = Query(default=None), min_trust: Optional[str] = None,
                   verification: Optional[List[str]] = Query(default=None), exclude_failed: bool = False,
                   _=Depends(need_read)):
        return _search(q, mode, top_k, collection, source_id, min_trust, verification, exclude_failed)

    @app.post(api + "/search")
    def search_post(payload: dict = Body(...), _=Depends(need_read)):
        return _search(payload.get("query", ""), payload.get("mode"), payload.get("top_k", 5), payload.get("collection"),
                       payload.get("source_ids"), payload.get("min_trust"), payload.get("verification"),
                       bool(payload.get("exclude_failed", False)))

    @app.post(api + "/dify/retrieval")
    def dify_retrieval(payload: dict = Body(...), _=Depends(need_read)):
        """Dify External Knowledge API compatible retrieval (knowledge_id = collection name, '*' = all)."""
        query = payload.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValidationError("query is required")
        setting = payload.get("retrieval_setting") or {}
        top_k = int(setting.get("top_k", 5))
        threshold = float(setting.get("score_threshold", 0.0))
        kid = payload.get("knowledge_id") or "*"
        if kid != "*" and not any(c["name"] == kid for c in hub.collections.list()):
            return {"records": []}
        res = _search(query, None, max(1, min(top_k, 100)), None if kid == "*" else kid, None, None, None, False)
        top = max((r["score"] for r in res["results"]), default=0.0) or 1.0
        records = []
        for r in res["results"]:
            score = round(r["score"] / top, 6)                       # relative: the best hit is 1.0
            if score < threshold:
                continue
            c = r["citation"]
            records.append({"content": r["text"], "score": score, "title": c["title"],
                            "metadata": {"path": c["location"], "description": "%s / %s" % (c["trust_level"], c["verification_status"]),
                                         "source": c["source_name"], "verification_status": c["verification_status"],
                                         "trust_level": c["trust_level"], "content_hash": c["content_hash"]}})
        return {"records": records}

    # ------------------------------------------------------------------ schedules
    @app.get(api + "/schedules")
    def list_schedules(_=Depends(need_read)):
        return hub.scheduler.list()

    @app.post(api + "/schedules", status_code=201)
    def create_schedule(payload: dict = Body(...), _=Depends(need_admin)):
        return hub.scheduler.create(payload)

    @app.patch(api + "/schedules/{sid}")
    def update_schedule(sid: str, payload: dict = Body(...), _=Depends(need_admin)):
        return hub.scheduler.update(sid, payload)

    @app.delete(api + "/schedules/{sid}", status_code=204)
    def delete_schedule(sid: str, _=Depends(need_admin)):
        hub.scheduler.delete(sid)
        return Response(status_code=204)

    @app.post(api + "/schedules/run-due")
    def run_due(_=Depends(need_admin)):
        return {"fired": hub.scheduler.tick()}

    @app.post(api + "/schedules/{sid}/run", status_code=202)
    def run_schedule(sid: str, _=Depends(need_admin)):
        return hub.scheduler.run_now(sid)

    # ------------------------------------------------------------------ notifications
    @app.get(api + "/channels")
    def list_channels(_=Depends(need_read)):
        return hub.channels.list()

    @app.post(api + "/channels", status_code=201)
    def create_channel(payload: dict = Body(...), _=Depends(need_admin)):
        return hub.channels.create(payload)

    @app.patch(api + "/channels/{cid}")
    def update_channel(cid: str, payload: dict = Body(...), _=Depends(need_admin)):
        if hub.db.query_one("SELECT 1 FROM admins WHERE smtp_channel=?", (cid,)):
            raise HTTPException(409, "choose a new recovery SMTP channel before changing this one")
        return hub.channels.update(cid, payload)

    @app.delete(api + "/channels/{cid}", status_code=204)
    def delete_channel(cid: str, _=Depends(need_admin)):
        if hub.db.query_one("SELECT 1 FROM admins WHERE smtp_channel=?", (cid,)):
            raise HTTPException(409, "choose a new recovery SMTP channel before deleting this one")
        hub.channels.delete(cid)
        return Response(status_code=204)

    @app.post(api + "/channels/{cid}/test")
    def test_channel(cid: str, payload: Optional[dict] = Body(default=None), _=Depends(need_admin)):
        return hub.notifier.send_test(cid, dry_run=bool((payload or {}).get("dry_run", True)))

    @app.get(api + "/notifications/log")
    def notification_log(limit: int = 100, _=Depends(need_admin)):
        rows = hub.db.query("SELECT id, channel_id, ts, event, severity, status, attempts, suppressed, detail "
                            "FROM notification_log ORDER BY id DESC LIMIT ?", (max(1, min(limit, 1000)),))
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ credentials (write-only)
    @app.get(api + "/credentials")
    def list_credentials(_=Depends(need_admin)):
        return hub.credentials.list()

    @app.post(api + "/credentials", status_code=201)
    def create_credential(payload: dict = Body(...), _=Depends(need_admin)):
        return {**hub.create_credential(str(payload.get("label", "")).strip() or "credential",
                                         str(payload.get("kind", "secret")), payload.get("value") or ""), "configured": True}

    @app.put(api + "/credentials/{cid}")
    def rotate_credential(cid: str, payload: dict = Body(...), _=Depends(need_admin)):
        if not hub.credentials.exists(cid):
            raise KeyError(cid)
        hub.credentials.rotate(cid, payload.get("value") or "")
        return {"configured": True}

    @app.delete(api + "/credentials/{cid}", status_code=204)
    def delete_credential(cid: str, _=Depends(need_admin)):
        users = hub.credential_usage(cid)
        if users:
            return SafeJSONResponse({"error": "credential is in use by: %s" % ", ".join(users)}, status_code=409)
        hub.delete_credential(cid)
        return Response(status_code=204)

    # ------------------------------------------------------------------ logs
    @app.get(api + "/logs")
    def logs(level: Optional[str] = None, component: Optional[str] = None, job_id: Optional[str] = None,
             contains: Optional[str] = None, limit: int = 200, _=Depends(need_admin)):
        return hub.logs.query(level=level, component=component, job_id=job_id, contains=contains, limit=limit)

    @app.get(api + "/logs/export")
    def logs_export(fmt: str = "json", level: Optional[str] = None, job_id: Optional[str] = None, _=Depends(need_admin)):
        try:
            text = hub.logs.export(fmt, level=level, job_id=job_id)
        except ValueError as e:
            raise ValidationError(str(e))
        if fmt == "json":
            import json
            return json.loads(text)
        return Response(text, media_type="text/plain; charset=utf-8")

    @app.post(api + "/logs/retention")
    def logs_retention(_=Depends(need_admin)):
        return hub.logs.apply_retention()

    # ------------------------------------------------------------------ API keys
    @app.get(api + "/keys")
    def list_keys(_=Depends(need_admin)):
        return hub.keys.list_public()

    @app.post(api + "/keys", status_code=201)
    def create_key(payload: dict = Body(...), _=Depends(need_admin)):
        scope = payload.get("scope", "read")
        if scope not in SCOPES:
            raise ValidationError("scope must be one of: %s" % ", ".join(SCOPES))
        key_id, key = hub.keys.create(str(payload.get("name", "key"))[:80], scope)
        return {"id": key_id, "name": payload.get("name", "key"), "scope": scope, "key": key,
                "note": "store this key now: it is shown only once"}

    @app.delete(api + "/keys/{key_id}", status_code=204)
    def delete_key(key_id: str, _=Depends(need_admin)):
        if not hub.keys.revoke(key_id):
            raise KeyError(key_id)
        return Response(status_code=204)

    # ------------------------------------------------------------------ static UI (must be last)
    ui = ui_dir()
    if ui.is_dir():
        app.mount("/ui", StaticFiles(directory=str(ui), html=True), name="ui")
    return app
