"""Command line: init / gen-key / serve / health / version."""
import argparse
import getpass
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from . import __version__
from .config import ConfigError, Settings, load_env_file, validate_bind
from .security import SCOPES
from .services import build_hub, make_credential_backend
from .server_manager import ServerManager


def _restrict_to_current_user(path: Path) -> None:
    """Best effort: remove inherited permissions so only the current Windows user can read the secret files."""
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o700 if path.is_dir() else 0o600)
        except OSError:
            pass
        return
    user = os.environ.get("USERNAME")
    if not user:
        return
    grant = "%s:(OI)(CI)F" % user if path.is_dir() else "%s:F" % user
    try:
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", grant], capture_output=True, timeout=20,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        pass


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--data-dir", help="data folder (default ./data or LRH_DATA_DIR)")
    p.add_argument("--credential-backend", choices=["dpapi", "memory"], help="secret storage (default dpapi on Windows)")


def _settings(args, env):
    settings = Settings.from_env(env)
    if getattr(args, "data_dir", None):
        settings.data_dir = Path(args.data_dir)
    if getattr(args, "host", None):
        settings.host = args.host
    if getattr(args, "port", None):
        settings.port = args.port
    return settings


def _build(args, env) -> tuple:
    settings = _settings(args, env)
    backend = make_credential_backend(settings, getattr(args, "credential_backend", None))
    return settings, build_hub(settings, credential_backend=backend, executor=None)


def cmd_init(args, env) -> int:
    settings, hub = _build(args, env)
    try:
        sdir = settings.secrets_dir
        sdir.mkdir(parents=True, exist_ok=True)
        _restrict_to_current_user(sdir)
        if args.rotate:
            for rec in hub.keys.list_public():
                hub.keys.revoke(rec["id"])
        created = []
        for scope in ("admin", "read"):
            file = sdir / ("%s_api_key.txt" % scope)
            have = any(k["scope"] == scope for k in hub.keys.list_public())
            if have:
                if not file.exists():
                    print("note: a %s key exists but %s is missing; use 'gen-key' or 'init --rotate'" % (scope, file))
                continue
            _, key = hub.keys.create("init-%s" % scope, scope)
            file.write_text(key + "\n", encoding="utf-8")
            _restrict_to_current_user(file)
            created.append(file)
        print("data folder : %s" % settings.data_dir)
        print("database    : %s" % settings.sqlite_path)
        for f in created:
            print("created key file: %s (keep it private; the key is not printed)" % f)
        if not created:
            print("API keys already exist; nothing changed (use --rotate to replace them)")
        return 0
    finally:
        hub.close()


def cmd_gen_key(args, env) -> int:
    settings, hub = _build(args, env)
    try:
        _, key = hub.keys.create(args.name, args.scope)
        print("# store this key now; it is shown only once and only its hash is saved")
        print(key)
        return 0
    finally:
        hub.close()


def cmd_serve(args, env) -> int:
    settings = _settings(args, env)
    manager = ServerManager(settings)
    if args.check:
        _, hub = _build(args, env)
        try:
            validate_bind(settings, hub.keys.has_admin(), hub.admin.configured())
            if hub.admin.configured():
                hub.admin.hasher
            print(f"configuration ok for {manager.base()}; initialize keys with raghub init")
            return 0
        finally:
            hub.close()
    with manager.lock(), manager.listener() as listener:
        backend = make_credential_backend(settings, getattr(args, "credential_backend", None))
        hub = build_hub(settings, credential_backend=backend, executor="thread")
        hub.env_path = Path.cwd() / ".env"
        try:
            validate_bind(settings, hub.keys.has_admin(), hub.admin.configured())
            if hub.admin.configured():
                hub.admin.hasher
            if not settings.host in ("127.0.0.1", "localhost", "::1"):
                print("External access requires an HTTPS reverse proxy or a trusted private network.", file=sys.stderr)
            hub.logs.apply_retention()
            hub.jobs.recover()
            if settings.scheduler_enabled:
                hub.scheduler.start()
            return manager.serve(hub, args.background_child or secrets.token_hex(16), listener,
                                 background=bool(args.background_child or args.task_host))
        finally:
            hub.close()


def cmd_admin(args, env) -> int:
    from .sources import ValidationError

    if not sys.stdin.isatty() or not sys.stderr.isatty() or any(env.get(k) for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")):
        raise ConfigError("administrator commands require a local interactive terminal")
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        session = wintypes.DWORD()
        if (not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
                or session.value != ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()):
            raise ConfigError("administrator commands require the active Windows console session")
    name = args.username or input("Administrator username: ")
    first, confirm = getpass.getpass("New password: "), getpass.getpass("Repeat password: ")
    if first != confirm:
        raise ConfigError("passwords did not match")
    _, hub = _build(args, env)
    try:
        (hub.admin.create if args.action == "create" else hub.admin.reset)(name, first)
        print("Administrator credentials saved.")
        return 0
    except ValidationError as exc:
        raise ConfigError(str(exc)) from exc
    finally:
        hub.close()


def cmd_server(args, env) -> int:
    import json

    manager = ServerManager(_settings(args, env))
    if args.action == "watchdog":
        from .watchdog import run
        return run(manager, args.task_name)
    if args.action in ("stop", "restart"):
        manager.stop()
        if args.action == "stop":
            print("Local RAG Hub stopped.")
            return 0
    if args.action in ("start", "restart"):
        if args.foreground:
            return cmd_serve(args, env)
        manager.start(env)
        print(f"Local RAG Hub is running at {manager.base()}/admin")
    elif args.action == "status":
        print(json.dumps(manager.status()))
    elif args.action == "logs":
        print(manager.logs(max(1, min(args.lines, 2000))), end="")
    return 0


def cmd_health(args, env) -> int:
    import httpx
    url = (args.url or "http://127.0.0.1:%s" % (env.get("LRH_PORT") or "8792")).rstrip("/")
    try:
        r = httpx.get(url + "/health", timeout=5)
        print("%s -> HTTP %d %s" % (url, r.status_code, r.text.strip()))
        return 0 if r.status_code == 200 else 1
    except httpx.HTTPError as e:
        print("unreachable: %s (%s)" % (url, type(e).__name__), file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="local-rag-hub", description="Local RAG Hub server and tools")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init", help="create data folder, database and API key files")
    _common(s)
    s.add_argument("--rotate", action="store_true", help="revoke all keys and create new ones")
    s = sub.add_parser("gen-key", help="create one more API key (printed once)")
    _common(s)
    s.add_argument("--scope", choices=list(SCOPES), default="read")
    s.add_argument("--name", default="key")
    s = sub.add_parser("serve", help="start the server (default 127.0.0.1:8792)")
    _common(s)
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.add_argument("--check", action="store_true", help="validate configuration and exit")
    s.add_argument("--background-child", help=argparse.SUPPRESS)
    s.add_argument("--task-host", action="store_true", help=argparse.SUPPRESS)
    s = sub.add_parser("admin", help="create or recover an administrator from the local terminal")
    actions = s.add_subparsers(dest="action", required=True)
    for action in ("create", "reset-password"):
        a = actions.add_parser(action)
        _common(a)
        a.add_argument("--username")
    s = sub.add_parser("server", help="manage the local server")
    actions = s.add_subparsers(dest="action", required=True)
    for action in ("start", "stop", "restart", "status", "logs", "watchdog"):
        a = actions.add_parser(action)
        _common(a)
        a.add_argument("--host")
        a.add_argument("--port", type=int)
        a.add_argument("--lines", type=int, default=100, help=argparse.SUPPRESS)
        if action == "watchdog":
            a.add_argument("--task-name", default="Local RAG Hub")
        modes = a.add_mutually_exclusive_group()
        modes.add_argument("--foreground", action="store_true")
        modes.add_argument("--background", action="store_true")
        a.set_defaults(check=False, background_child=None, task_host=False)
    s = sub.add_parser("health", help="call /health of a running server")
    s.add_argument("--url")
    sub.add_parser("version")
    return p


def main(argv: Optional[List[str]] = None, env: Optional[dict] = None) -> int:
    if env is None:
        env = os.environ
        load_env_file(Path.cwd() / ".env", env)
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:
        return int(e.code or 0)
    if args.cmd == "version":
        print("local-rag-hub %s" % __version__)
        return 0
    handler = {"init": cmd_init, "gen-key": cmd_gen_key, "serve": cmd_serve, "health": cmd_health,
               "admin": cmd_admin, "server": cmd_server}[args.cmd]
    try:
        return handler(args, env)
    except ConfigError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
