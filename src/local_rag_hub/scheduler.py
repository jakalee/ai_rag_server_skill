"""Schedules: cron (5 fields) or interval, deterministic tick(now) plus an optional background thread."""
import datetime
import re
import secrets
import threading
import time
import uuid
from typing import List, Optional, Set
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .db import Database, jdump, jload
from .sources import ValidationError

MIN_INTERVAL_SEC = 60
OPTIONS = ("timezone", "start_at", "days", "max_run_minutes", "max_documents", "max_bytes", "max_chunks",
           "allowed_window", "quiet_hours", "resume_mode")
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def local_time(ts, zone):
    return datetime.datetime.fromtimestamp(ts, ZoneInfo(zone) if zone and zone != "local" else None)


def in_window(options, ts):
    now = local_time(ts, options.get("timezone")).strftime("%H:%M")

    def inside(window):
        start, end = window.split("-")
        return start <= now < end if start < end else now >= start or now < end

    allowed, quiet = options.get("allowed_window"), options.get("quiet_hours")
    return (not allowed or inside(allowed)) and not (quiet and inside(quiet))


def parse_interval(expr: str) -> int:
    m = re.match(r"^\s*(\d+)\s*([smhd]?)\s*$", expr or "")
    if not m:
        raise ValueError("interval must look like 30m, 2h, 1d (bare numbers are minutes)")
    n, unit = int(m.group(1)), m.group(2) or "m"
    seconds = n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    if seconds < MIN_INTERVAL_SEC:
        raise ValueError("interval must be at least %d seconds" % MIN_INTERVAL_SEC)
    return seconds


def _parse_field(field: str, lo: int, hi: int) -> Set[int]:
    values: Set[int] = set()
    if not field:
        raise ValueError("empty cron field")
    for part in field.split(","):
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) < 1:
                raise ValueError("invalid step in cron field %r" % field)
            step = int(step_s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            if not (x.isdigit() and y.isdigit()):
                raise ValueError("invalid range in cron field %r" % field)
            a, b = int(x), int(y)
        elif part.isdigit():
            a = int(part)
            b = hi if step > 1 else a
        else:
            raise ValueError("invalid cron field %r" % field)
        if a < lo or b > hi or a > b:
            raise ValueError("cron value out of range in %r (allowed %d-%d)" % (field, lo, hi))
        values.update(range(a, b + 1, step))
    return values


def _parse_cron(expr: str):
    fields = (expr or "").split()
    if len(fields) != 5:
        raise ValueError("cron needs 5 fields: minute hour day-of-month month day-of-week")
    minutes = _parse_field(fields[0], 0, 59)
    hours = _parse_field(fields[1], 0, 23)
    doms = _parse_field(fields[2], 1, 31)
    months = _parse_field(fields[3], 1, 12)
    dows = {d % 7 for d in _parse_field(fields[4], 0, 7)}
    return minutes, hours, doms, months, dows, fields[2] != "*", fields[4] != "*"


def cron_next(expr: str, after: datetime.datetime) -> datetime.datetime:
    minutes, hours, doms, months, dows, dom_restricted, dow_restricted = _parse_cron(expr)
    start = after.replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)
    day = start.date()
    for _ in range(366 * 9):
        cron_dow = (day.weekday() + 1) % 7
        dom_ok, dow_ok = day.day in doms, cron_dow in dows
        day_ok = (dom_ok or dow_ok) if (dom_restricted and dow_restricted) else (dom_ok and dow_ok)
        if day.month in months and day_ok:
            for h in sorted(hours):
                if day == start.date() and h < start.hour:
                    continue
                for m in sorted(minutes):
                    if day == start.date() and h == start.hour and m < start.minute:
                        continue
                    return datetime.datetime(day.year, day.month, day.day, h, m)
        day += datetime.timedelta(days=1)
    raise ValueError("cron expression never matches: %r" % expr)


class Scheduler:
    def __init__(self, db: Database, jobs, source_repo, now=time.time):
        self.db, self.jobs, self.repo, self.now = db, jobs, source_repo, now
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._tick_lock = threading.Lock()

    # ---- helpers
    def _compute_next(self, kind: str, expr: str, from_ts: float, options=None) -> Optional[float]:
        if kind == "interval":
            return from_ts + parse_interval(expr)
        if kind == "manual":
            return None
        zone = (options or {}).get("timezone", "local")
        tz = None if zone == "local" else ZoneInfo(zone)
        wall = local_time(from_ts, zone).replace(tzinfo=None)
        # Skip wall-clock times lost at spring-forward and run once during a repeated hour.
        for _ in range(1500):
            wall = cron_next(expr, wall)
            candidate = wall.replace(tzinfo=tz, fold=0).timestamp()
            if candidate > from_ts and local_time(candidate, zone).replace(tzinfo=None) == wall:
                return candidate
        raise ValueError("cron never matches a valid local time")

    def _validate(self, data: dict) -> dict:
        name = (data.get("name") or "").strip()
        if not name:
            raise ValidationError("schedule name is required")
        kind = data.get("kind")
        if kind not in ("cron", "interval", "daily", "weekly", "manual"):
            raise ValidationError("choose daily, weekly, interval, cron or manual")
        options = {k: data[k] for k in OPTIONS if k in data}
        options.setdefault("timezone", "local")
        options.setdefault("max_run_minutes", 60)
        options.setdefault("max_documents", 500)
        options.setdefault("resume_mode", "all")
        expr = str(data.get("expr") or "")
        try:
            local_time(self.now(), options["timezone"])
            for field in ("allowed_window", "quiet_hours"):
                value = options.get(field)
                if value:
                    times = value.split("-")
                    if len(times) != 2 or times[0] == times[1] or not all(CLOCK.fullmatch(t) for t in times):
                        raise ValueError(f"{field} must use HH:MM-HH:MM")
            for field, limit in (("max_run_minutes", 1440), ("max_documents", 1_000_000),
                                 ("max_bytes", 10**14), ("max_chunks", 10**8)):
                value = options.get(field)
                if value is None and field != "max_run_minutes":
                    continue
                if type(value) is not int or not 1 <= value <= limit:
                    raise ValueError(f"{field} must be a positive integer no greater than {limit}")
            if options["resume_mode"] not in ("all", "failed"):
                raise ValueError("resume_mode must be all or failed")
            if kind in ("daily", "weekly"):
                start = options.get("start_at", "02:00")
                if not CLOCK.fullmatch(start):
                    raise ValueError("start_at must use HH:MM")
                options["start_at"] = start
                days = options.get("days", [])
                if kind == "weekly" and (not isinstance(days, list) or not days or any(type(d) is not int or d not in range(7) for d in days)):
                    raise ValueError("weekly schedules need at least one day (Sunday=0 to Saturday=6)")
                hour, minute = start.split(":")
                weekday = ",".join(map(str, sorted(set(days)))) if kind == "weekly" else "*"
                expr = f"{int(minute)} {int(hour)} * * {weekday}"
            self._compute_next(kind, expr, self.now(), options)
        except (ValueError, TypeError, AttributeError, ZoneInfoNotFoundError) as e:
            raise ValidationError(str(e)) from None
        sid = data.get("source_id")
        if sid and self.repo.get(sid) is None:
            raise ValidationError("source %s does not exist" % sid)
        return {"name": name, "kind": kind, "expr": expr, "source_id": sid or None,
                "enabled": bool(data.get("enabled", True)), "options": options}

    @staticmethod
    def _row(r) -> dict:
        return {"id": r["id"], "name": r["name"], "source_id": r["source_id"], "kind": r["kind"], "expr": r["expr"],
                "enabled": bool(r["enabled"]), "last_run": r["last_run"], "next_run": r["next_run"],
                "managed_by": r["managed_by"], "created_at": r["created_at"], **jload(r["options"], {})}

    # ---- CRUD
    def create(self, data: dict, managed_by: Optional[str] = None) -> dict:
        v = self._validate(data)
        sid = "sch_" + secrets.token_hex(4)
        now = self.now()
        self.db.execute("INSERT INTO schedules(id, name, source_id, kind, expr, enabled, last_run, next_run, managed_by, created_at, options) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (sid, v["name"], v["source_id"], v["kind"], v["expr"], 1 if v["enabled"] else 0, None,
                         self._compute_next(v["kind"], v["expr"], now, v["options"]), managed_by, now, jdump(v["options"])))
        return self.get(sid)

    def get(self, sid: str) -> Optional[dict]:
        r = self.db.query_one("SELECT * FROM schedules WHERE id=?", (sid,))
        return self._row(r) if r else None

    def list(self) -> List[dict]:
        return [self._row(r) for r in self.db.query("SELECT * FROM schedules ORDER BY created_at, id")]

    def update(self, sid: str, patch: dict) -> dict:
        cur = self.get(sid)
        if cur is None:
            raise KeyError(sid)
        merged = dict(cur)
        merged.update({k: v for k, v in patch.items() if k in ("name", "kind", "expr", "source_id", "enabled") + OPTIONS})
        v = self._validate(merged)
        next_run = cur["next_run"]
        if (v["kind"], v["expr"], v["options"]["timezone"]) != (cur["kind"], cur["expr"], cur.get("timezone", "local")) or (
                v["enabled"] and not cur["enabled"]):
            next_run = self._compute_next(v["kind"], v["expr"], self.now(), v["options"])
        self.db.execute("UPDATE schedules SET name=?, source_id=?, kind=?, expr=?, enabled=?, next_run=?, options=? WHERE id=?",
                        (v["name"], v["source_id"], v["kind"], v["expr"], 1 if v["enabled"] else 0,
                         next_run, jdump(v["options"]), sid))
        return self.get(sid)

    def delete(self, sid: str) -> None:
        self.db.execute("DELETE FROM schedules WHERE id=?", (sid,))

    def sync_source(self, source: dict) -> Optional[dict]:
        """Keep one managed schedule row per source in line with source['schedule'] ({kind, expr})."""
        row = self.db.query_one("SELECT id FROM schedules WHERE managed_by='source' AND source_id=?", (source["id"],))
        sched = source.get("schedule")
        if not sched:
            if row:
                self.delete(row["id"])
            return None
        data = {"name": "source:%s" % source["name"], "kind": sched.get("kind"), "expr": sched.get("expr"),
                "source_id": source["id"], "enabled": sched.get("enabled", True) and source.get("enabled", True)}
        if row:
            return self.update(row["id"], data)
        return self.create(data, managed_by="source")

    # ---- execution
    def tick(self) -> List[dict]:
        with self._tick_lock:
            now = self.now()
            fired = []
            for r in self.db.query("SELECT * FROM schedules WHERE enabled=1 AND next_run IS NOT NULL AND next_run <= ? ORDER BY next_run", (now,)):
                options = jload(r["options"], {})
                next_run = self._compute_next(r["kind"], r["expr"], now, options)
                fired.append(self._run(self._row(r), now, next_run))
            return fired

    def run_now(self, schedule_id):
        with self._tick_lock:
            schedule = self.get(schedule_id)
            if not schedule:
                raise KeyError(schedule_id)
            return self._run(schedule, self.now(), schedule["next_run"])

    def _run(self, schedule, now, next_run):
        sid = schedule["id"]
        trigger = "schedule:" + sid
        options = {k: schedule[k] for k in OPTIONS if k in schedule}
        options.update(next_run=next_run, schedule_run=uuid.uuid4().hex)
        active = self.db.query_one("SELECT 1 FROM jobs WHERE trigger=? AND status IN ('queued','running')", (trigger,))
        jobs = []
        if not active and in_window(options, now):
            try:
                jobs = self.jobs.submit(schedule["source_id"], trigger=trigger, options=options)
            except KeyError:
                pass
        self.db.execute("UPDATE schedules SET last_run=CASE WHEN ? THEN ? ELSE last_run END, next_run=? WHERE id=?",
                        (bool(jobs), now, next_run, sid))
        return {"schedule_id": sid, "name": schedule["name"], "job_ids": [j["id"] for j in jobs],
                "skipped": not jobs, "next_run": next_run}

    def start(self, poll_seconds: float = 30.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop():
            while not self._stop.wait(poll_seconds):
                try:
                    self.tick()
                except Exception:
                    pass
        self._thread = threading.Thread(target=loop, name="lrh-scheduler", daemon=True)
        self._thread.start()

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
