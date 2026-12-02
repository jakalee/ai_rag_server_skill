"""Instance ownership and Windows-safe background process management."""
import contextlib
import json
import logging
import logging.handlers
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

from . import __version__
from .config import ConfigError


class InstanceBusy(ConfigError):
    pass


def atomic_json(path, value):
    temp = path.with_name(f"{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        temp.write_text(json.dumps(value), encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


class ServerManager:
    def __init__(self, settings):
        self.settings = settings
        self.directory = settings.data_dir.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.instance_file = self.directory / "server-instance.json"
        self.control_file = self.directory / "server-control.json"
        self.log_file = self.directory / "server.log"

    @contextlib.contextmanager
    def lock(self):
        with (self.directory / "server.lock").open("a+b") as stream:
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise InstanceBusy("Local RAG Hub already holds this data directory") from exc
            yield

    @contextlib.contextmanager
    def listener(self):
        host = self.settings.host.strip("[]")
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, self.settings.port))
            except OSError as exc:
                raise ConfigError("configured address or port is already in use or inaccessible") from exc
            yield sock

    def base(self):
        host = self.settings.host
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host).strip("[]")
        if ":" in host:
            host = f"[{host}]"
        return f"http://{host}:{self.settings.port}"

    def health(self, route="/health"):
        try:
            response = httpx.get(self.base() + route, timeout=0.8, trust_env=False)
            data = response.json()
            return data if response.is_success and isinstance(data, dict) else {}
        except (httpx.HTTPError, ValueError):
            return {}

    def running(self):
        try:
            with self.lock():
                return False
        except InstanceBusy:
            return True

    def status(self):
        state = read_json(self.instance_file)
        running = self.running()
        healthy = running and bool(state.get("instance")) and self.health().get("instance") == state["instance"]
        return {"running": running, "healthy": healthy, "ready": bool(healthy and self.health("/ready").get("ready")),
                "pid": state.get("pid") if running else None, "started_at": state.get("started_at"),
                "uptime_seconds": round(max(0, time.time() - state["started_at"])) if running and state.get("started_at") else 0,
                "version": __version__, "last_exit": state.get("last_exit")}

    def command(self, *args):
        return [sys.executable, "-I", "-m", "local_rag_hub", *args, "--data-dir", str(self.directory),
                "--host", self.settings.host, "--port", str(self.settings.port)]

    def detach(self, command, env=None):
        isolated = dict(os.environ if env is None else env)
        for name in ("PYTHONPATH", "PYTHONHOME"):
            isolated.pop(name, None)
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        return subprocess.Popen(command, env=isolated, close_fds=True, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags,
                                start_new_session=os.name != "nt")

    def start(self, env=None):
        if self.running():
            raise InstanceBusy("Local RAG Hub already running")
        instance = secrets.token_hex(16)
        child = self.detach(self.command("serve", "--background-child", instance), env)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and child.poll() is None:
            if self.health().get("instance") == instance:
                return
            time.sleep(0.15)
        if read_json(self.instance_file).get("instance") == instance:
            atomic_json(self.control_file, {"instance": instance, "action": "stop"})
        raise ConfigError("background startup failed; inspect server.log in the data directory")

    def stop(self, wait=True):
        if not self.running():
            return
        deadline = time.monotonic() + 10
        while self.running():
            state = read_json(self.instance_file)
            if state.get("state") == "running" and state.get("instance"):
                atomic_json(self.control_file, {"instance": state["instance"], "action": "stop"})
                break
            if time.monotonic() >= deadline:
                raise ConfigError("instance is still starting; try again")
            time.sleep(0.15)
        if wait:
            deadline = time.monotonic() + 45
            while self.running() and time.monotonic() < deadline:
                time.sleep(0.15)
            if self.running():
                raise ConfigError("shutdown is waiting for the current document checkpoint")

    def logs(self, lines=100):
        try:
            from collections import deque
            with self.log_file.open(encoding="utf-8", errors="replace") as stream:
                return "".join(deque(stream, maxlen=lines))
        except FileNotFoundError:
            return ""

    def web_action(self, action):
        if action == "stop":
            self.stop(wait=False)
        elif action == "restart":
            self.detach(self.command("server", "restart"))

    def task_status(self):
        if os.name != "nt":
            return None
        try:
            data = {}
            for key, name in (("enabled", "Local RAG Hub"), ("watchdog", "Local RAG Hub Watchdog")):
                result = subprocess.run(["schtasks.exe", "/Query", "/TN", name], capture_output=True,
                                        timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
                data[key] = result.returncode == 0
            return data
        except (OSError, subprocess.SubprocessError):
            return None

    def _task_command(self, *flags):
        from .sources import ValidationError

        path = Path(__file__).resolve().parents[2] / "scripts" / "register_task.ps1"
        if os.name != "nt" or not path.is_file():
            raise ValidationError("Task Scheduler controls require the Windows project scripts")
        proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-File", str(path), "-OutFile", str(self.directory / "LocalRAGHub.task.xml"), *flags],
                              cwd=path.parent.parent, capture_output=True, timeout=30,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        if proc.returncode:
            raise ValidationError("Task Scheduler operation failed; run scripts/register_task.ps1 at a terminal")

    def preview_task(self):
        self._task_command("-WithWatchdog")
        paths = ("LocalRAGHub.task.xml", "LocalRAGHub.task.watchdog.xml")
        return [ (self.directory / name).read_text(encoding="utf-16") for name in paths ]

    def configure_task(self, enabled, watchdog):
        self._task_command(*(
            ["-Register", "-WithWatchdog"] if enabled and watchdog else ["-Register"] if enabled else ["-Remove"]))

    def serve(self, hub, instance, listener, background=False):
        import threading
        import uvicorn
        from .app import create_app
        from .watchdog import deliver_pending

        handler = logging.handlers.RotatingFileHandler(self.log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger = logging.getLogger()
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        previous = read_json(self.instance_file)
        state = {"instance": instance, "pid": os.getpid(), "started_at": time.time(), "state": "running",
                 "last_exit": (previous.get("last_exit") if previous.get("state") != "running" else
                               {"reason": "interrupted", "time": time.time()}), "version": __version__}
        atomic_json(self.instance_file, state)
        hub.instance_id = instance
        hub.server_manager = self
        stop_watchdog = threading.Event()

        def notify_watchdog():
            while not stop_watchdog.is_set():
                try:
                    deliver_pending(self, hub)
                except Exception as exc:
                    logger.warning("watchdog notification failed: %s", type(exc).__name__)
                stop_watchdog.wait(10)

        watch_thread = threading.Thread(target=notify_watchdog, name="lrh-watchdog-notify", daemon=True)
        watch_thread.start()

        class ManagedServer(uvicorn.Server):
            reason = "shutdown signal"

            async def on_tick(server, counter):
                command = read_json(self.control_file)
                if command.get("instance") == instance and command.get("action") == "stop":
                    server.reason = "stop requested"
                    server.should_exit = True
                if server.should_exit:
                    hub.jobs.begin_shutdown()
                return await super().on_tick(counter)

        server = ManagedServer(uvicorn.Config(create_app(hub), host=self.settings.host, port=self.settings.port,
                                               log_config=None, access_log=False, proxy_headers=False,
                                               timeout_graceful_shutdown=30))
        original = None
        if hasattr(signal, "SIGBREAK"):
            original = signal.signal(signal.SIGBREAK, lambda *_: setattr(server, "should_exit", True))
        try:
            if not background:
                console = logging.StreamHandler()
                logger.addHandler(console)
            try:
                server.run(sockets=[listener])
            finally:
                if not background:
                    logger.removeHandler(console)
            return 0 if server.started else 2
        except BaseException:
            server.reason = "server interrupted"
            raise
        finally:
            if original is not None:
                signal.signal(signal.SIGBREAK, original)
            try:
                stop_watchdog.set()
                watch_thread.join()
                hub.scheduler.stop()
                hub.jobs.shutdown()
            finally:
                state.update({"state": "stopped", "last_exit": {"reason": server.reason, "time": time.time()}})
                atomic_json(self.instance_file, state)
                logger.removeHandler(handler)
                handler.close()
