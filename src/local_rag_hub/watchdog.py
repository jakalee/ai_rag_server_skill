"""Deterministic Task Scheduler watchdog with a bounded restart rate."""
import os
import subprocess
import time
import uuid

from .server_manager import InstanceBusy, atomic_json, read_json

COOLDOWN = 120
HOUR = 3600
MAX_ATTEMPTS = 3


def tick(state, healthy, recover, now):
    attempts = [ts for ts in state.get("attempts", []) if 0 <= now - ts < HOUR]
    state["attempts"] = attempts
    state["last_checked"] = now
    if healthy():
        if state.get("unhealthy"):
            state["last_recovery"] = now
            state["unhealthy"] = False
            return "recovered"
        return None
    first = not state.get("unhealthy")
    state["unhealthy"] = True
    if len(attempts) < MAX_ATTEMPTS and (not attempts or now - attempts[-1] >= COOLDOWN):
        attempts.append(now)
        state["last_attempt_ok"] = bool(recover())
    return "watchdog_failed" if first else None


def read_status(manager):
    state = read_json(manager.directory / "watchdog.json")
    return {k: state.get(k) for k in ("last_checked", "last_recovery", "unhealthy", "last_attempt_ok")}


def run(manager, task_name):
    from .config import is_loopback
    from .server_manager import ServerManager

    probe_host = manager.settings.host
    if not is_loopback(probe_host) and probe_host not in ("0.0.0.0", "::"):
        return 2

    def recover():
        if os.name != "nt":
            return False
        if manager.running():
            # Request that the owned instance release its lock before the Scheduler starts it.
            try:
                manager.stop()
            except ValueError:
                return False
        proc = subprocess.run(["schtasks.exe", "/Run", "/TN", task_name], capture_output=True,
                              creationflags=subprocess.CREATE_NO_WINDOW, timeout=15)
        return proc.returncode == 0

    state_path = manager.directory / "watchdog.json"
    lock = ServerManager(manager.settings)
    lock.directory = manager.directory / "watchdog"
    lock.directory.mkdir(exist_ok=True)
    try:
        with lock.lock():
            state = read_json(state_path)

            def healthy():
                identity = read_json(manager.instance_file).get("instance")
                return bool(identity and manager.health().get("instance") == identity)

            event = tick(state, healthy, recover, time.time())
            atomic_json(state_path, state)
            if event:
                atomic_json(lock.directory / (uuid.uuid4().hex + ".event.json"), {"event": event})
        return 0
    except InstanceBusy:
        return 0


def deliver_pending(manager, hub):
    for path in (manager.directory / "watchdog").glob("*.event.json"):
        event = read_json(path).get("event")
        if event in ("watchdog_failed", "recovered"):
            hub.notifier.notify({"type": event, "severity": "error" if event == "watchdog_failed" else "info",
                                 "source_id": "server", "source_name": "Local RAG Hub", "summary":
                                 "Local health check failed" if event == "watchdog_failed" else "Local health check recovered"})
        path.unlink(missing_ok=True)
