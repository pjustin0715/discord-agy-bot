"""Natural-language schedule parser and persistent job store for the Discord bridge."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


class ScheduleParseError(ValueError):
    """Raised when a schedule expression cannot be parsed into a time and task."""


@dataclass(frozen=True)
class ParsedSchedule:
    """Result of parsing a natural-language schedule request."""

    prompt: str
    run_at: float
    recurrence: str | None
    time_of_day: tuple[int, int] | None


@dataclass
class ScheduledJob:
    """Persistent scheduled task awaiting execution."""

    id: str
    prompt: str
    channel_id: int
    user_id: int
    run_at: float
    recurrence: str | None = None
    time_of_day: list[int] | None = None
    reply_context: dict[str, Any] | None = None
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScheduledJob:
        raw_tod = data.get("time_of_day")
        tod: list[int] | None = None
        if isinstance(raw_tod, list) and len(raw_tod) == 2:
            tod = [int(raw_tod[0]), int(raw_tod[1])]
        return cls(
            id=str(data["id"]),
            prompt=str(data["prompt"]),
            channel_id=int(data["channel_id"]),
            user_id=int(data["user_id"]),
            run_at=float(data["run_at"]),
            recurrence=str(data["recurrence"]) if data.get("recurrence") else None,
            time_of_day=tod,
            reply_context=(
                dict(data["reply_context"])
                if isinstance(data.get("reply_context"), dict)
                else None
            ),
            created_at=float(data.get("created_at", 0.0)),
        )


WEEKDAYS: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}
WEEKDAY_CODES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_TIME_CORE = r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?"
_CLOCK_OPT = r"\d{1,2}(?::\d{2})?(?:\s*(?:am|pm))?"
_CLOCK_AMPM = r"\d{1,2}(?::\d{2})?\s*(?:am|pm)"
_CLOCK_COLON = r"\d{1,2}:\d{2}(?:\s*(?:am|pm))?"
_WEEKDAY_PATTERN = (
    r"mon(?:day)?|tue(?:s|sday)?|wed(?:nesday)?|thu(?:r|rs|rsday)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?"
)
_DURATION_UNIT_RE = re.compile(
    r"(\d+)\s*(?:(seconds?|secs?|s)|(minutes?|mins?|m)|(hours?|hrs?|h)|(days?|d))\b",
    re.IGNORECASE,
)
_RELATIVE_CLAUSE_BODY = (
    r"in\s+(?:\d+\s*(?:seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d)"
    r"(?:\s*(?:,|and)?\s*\d+\s*(?:seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d))*)"
)
_RELATIVE_LEAD_RE = re.compile(
    rf"^(?P<clause>{_RELATIVE_CLAUSE_BODY})(?:[\s,:-]+(?P<rest>.+))?$",
    re.IGNORECASE,
)
_RELATIVE_TRAIL_RE = re.compile(
    rf"^(?P<rest>.+?)[\s,:-]+(?P<clause>{_RELATIVE_CLAUSE_BODY})\s*[.!?]*$",
    re.IGNORECASE,
)

_RECUR_BODY = (
    rf"(?:(?:every\s+day|daily|every\s+weekdays?|weekdays?|every\s+(?:{_WEEKDAY_PATTERN}))"
    rf"(?:\s+(?:at\s+)?{_TIME_CORE})?)"
)
_RECUR_LEAD_RE = re.compile(
    rf"^(?P<clause>{_RECUR_BODY})(?:[\s,:-]+(?P<rest>.+))?$",
    re.IGNORECASE,
)
_RECUR_TRAIL_RE = re.compile(
    rf"^(?P<rest>.+?)[\s,:-]+(?P<clause>{_RECUR_BODY})\s*[.!?]*$",
    re.IGNORECASE,
)
_RECUR_PARSE_RE = re.compile(
    rf"^(?P<cadence>every\s+day|daily|every\s+weekdays?|weekdays?|"
    rf"every\s+(?P<weekday>{_WEEKDAY_PATTERN}))"
    rf"(?:\s+(?:at\s+)?{_TIME_CORE})?$",
    re.IGNORECASE,
)

_ONESHOT_PREFIX = rf"(?:(?:today|tomorrow)\s+(?:at\s+)?{_CLOCK_OPT})|(?:at\s+{_CLOCK_OPT})"
_ONESHOT_LEAD_RE = re.compile(
    rf"^(?P<clause>{_ONESHOT_PREFIX}|(?:{_CLOCK_COLON})|(?:{_CLOCK_AMPM}))(?:[\s,:-]+(?P<rest>.+))?$",
    re.IGNORECASE,
)
_ONESHOT_TRAIL_RE = re.compile(
    rf"^(?P<rest>.+?)[\s,:-]+(?P<clause>{_ONESHOT_PREFIX}|(?:{_CLOCK_AMPM}))\s*[.!?]*$",
    re.IGNORECASE,
)
_ONESHOT_PARSE_RE = re.compile(
    rf"^(?:(?P<day>today|tomorrow)\s+)?(?:at\s+)?{_TIME_CORE}$",
    re.IGNORECASE,
)


def _clean_prompt(raw_prompt: str | None) -> str:
    if not raw_prompt:
        return ""
    cleaned = raw_prompt.strip(" \t\r\n,:-")
    return cleaned.strip()


def _resolve_clock(
    hour_str: str,
    minute_str: str | None,
    ampm_str: str | None,
    now: datetime,
    *,
    allow_nearest_12h: bool = True,
) -> tuple[int, int]:
    hour = int(hour_str)
    minute = int(minute_str) if minute_str is not None else 0
    if minute < 0 or minute > 59:
        raise ScheduleParseError(f"Invalid minute value: {minute}")

    if ampm_str:
        meridiem = ampm_str.lower()
        if hour < 1 or hour > 12:
            raise ScheduleParseError(f"Invalid 12-hour clock hour: {hour}")
        if meridiem == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
        return hour, minute

    if hour < 0 or hour > 23:
        raise ScheduleParseError(f"Invalid hour value: {hour}")

    # For "at 8" without am/pm when hour is 1..12, pick the next upcoming AM/PM slot
    if allow_nearest_12h and 1 <= hour <= 12:
        am_hour = 0 if hour == 12 else hour
        pm_hour = 12 if hour == 12 else hour + 12
        am_dt = now.replace(hour=am_hour, minute=minute, second=0, microsecond=0)
        pm_dt = now.replace(hour=pm_hour, minute=minute, second=0, microsecond=0)
        if am_dt > now:
            return am_hour, minute
        if pm_dt > now:
            return pm_hour, minute
        return am_hour, minute

    return hour, minute


def compute_next_recurrence(
    recurrence: str,
    time_of_day: tuple[int, int] | list[int],
    after: datetime,
) -> datetime:
    """Compute the next local run datetime strictly after `after`."""
    hour, minute = int(time_of_day[0]), int(time_of_day[1])
    candidate = after.replace(hour=hour, minute=minute, second=0, microsecond=0)

    if recurrence == "daily":
        if candidate <= after:
            candidate += timedelta(days=1)
        return candidate

    if recurrence == "weekdays":
        if candidate <= after:
            candidate += timedelta(days=1)
        while candidate.weekday() >= 5:
            candidate += timedelta(days=1)
        return candidate

    if recurrence.startswith("weekly:"):
        code = recurrence.split(":", 1)[1].lower()
        target_weekday = WEEKDAYS[code]
        days_ahead = (target_weekday - candidate.weekday()) % 7
        candidate += timedelta(days=days_ahead)
        if candidate <= after:
            candidate += timedelta(days=7)
        return candidate

    raise ScheduleParseError(f"Unsupported recurrence: {recurrence}")


def _parse_relative_clause(clause: str, now: datetime) -> datetime:
    total_seconds = 0
    for match in _DURATION_UNIT_RE.finditer(clause):
        qty = int(match.group(1))
        if match.group(2):
            total_seconds += qty
        elif match.group(3):
            total_seconds += qty * 60
        elif match.group(4):
            total_seconds += qty * 3600
        elif match.group(5):
            total_seconds += qty * 86400
    if total_seconds <= 0:
        raise ScheduleParseError("Delay must be greater than 0 seconds.")
    return now + timedelta(seconds=total_seconds)


def _parse_recur_clause(
    clause: str, now: datetime
) -> tuple[datetime, str, tuple[int, int]]:
    m = _RECUR_PARSE_RE.match(clause.strip())
    if not m:
        raise ScheduleParseError(f"Could not understand recurring schedule: {clause}")

    cadence = m.group("cadence").lower()
    weekday_raw = m.group("weekday")
    if weekday_raw:
        recurrence = f"weekly:{WEEKDAY_CODES[WEEKDAYS[weekday_raw.lower()]]}"
    elif "weekday" in cadence:
        recurrence = "weekdays"
    else:
        recurrence = "daily"

    if m.group("hour") is not None:
        hour, minute = _resolve_clock(
            m.group("hour"),
            m.group("minute"),
            m.group("ampm"),
            now,
            allow_nearest_12h=False,
        )
    else:
        hour, minute = 9, 0

    next_dt = compute_next_recurrence(recurrence, (hour, minute), now)
    return next_dt, recurrence, (hour, minute)


def _parse_oneshot_clause(clause: str, now: datetime) -> datetime:
    m = _ONESHOT_PARSE_RE.match(clause.strip())
    if not m:
        raise ScheduleParseError(f"Could not understand time: {clause}")

    day_kw = (m.group("day") or "").lower()
    hour, minute = _resolve_clock(
        m.group("hour"),
        m.group("minute"),
        m.group("ampm"),
        now,
        allow_nearest_12h=(day_kw != "tomorrow"),
    )

    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if day_kw == "tomorrow":
        target += timedelta(days=1)
    elif day_kw == "today":
        if target <= now:
            raise ScheduleParseError("That time today has already passed.")
    elif target <= now:
        target += timedelta(days=1)

    return target


def parse_schedule_request(
    text: str, now: datetime | None = None
) -> ParsedSchedule:
    """Parse a natural-language schedule string into a prompt and target timestamp."""
    cleaned = text.strip()
    if not cleaned:
        raise ScheduleParseError("Provide both a time and a task.")

    current = now if now is not None else datetime.now().astimezone()

    # 1. Relative delays ("in 30m ...", "... in 1h 30m")
    for regex in (_RELATIVE_LEAD_RE, _RELATIVE_TRAIL_RE):
        m = regex.match(cleaned)
        if m:
            prompt = _clean_prompt(m.group("rest"))
            if not prompt:
                raise ScheduleParseError("What task should I run at that time?")
            target = _parse_relative_clause(m.group("clause"), current)
            return ParsedSchedule(
                prompt=prompt,
                run_at=target.timestamp(),
                recurrence=None,
                time_of_day=None,
            )

    # 2. Recurring schedules ("every day at 8am ...", "... every weekday at 9am")
    for regex in (_RECUR_LEAD_RE, _RECUR_TRAIL_RE):
        m = regex.match(cleaned)
        if m:
            prompt = _clean_prompt(m.group("rest"))
            if not prompt:
                raise ScheduleParseError("What task should I run on that schedule?")
            target, recurrence, tod = _parse_recur_clause(m.group("clause"), current)
            return ParsedSchedule(
                prompt=prompt,
                run_at=target.timestamp(),
                recurrence=recurrence,
                time_of_day=tod,
            )

    # 3. One-shot clock times ("play this yt video at 8am", "8am play jazz", "tomorrow at 8:30pm ...")
    for regex in (_ONESHOT_LEAD_RE, _ONESHOT_TRAIL_RE):
        m = regex.match(cleaned)
        if m:
            prompt = _clean_prompt(m.group("rest"))
            if not prompt:
                raise ScheduleParseError("What task should I run at that time?")
            target = _parse_oneshot_clause(m.group("clause"), current)
            return ParsedSchedule(
                prompt=prompt,
                run_at=target.timestamp(),
                recurrence=None,
                time_of_day=None,
            )

    raise ScheduleParseError(
        "Could not find a schedule time. Try e.g. `play this yt video at 8am`, "
        "`in 30m check inbox`, or `every day at 8am check calendar`."
    )


def format_job_time(run_at: float, now: datetime | None = None) -> str:
    """Format a scheduled Unix timestamp as local wall-clock time + relative countdown."""
    current = now if now is not None else datetime.now().astimezone()
    dt = datetime.fromtimestamp(run_at, tz=current.tzinfo)
    hour_12 = dt.strftime("%I").lstrip("0") or "12"
    date_part = f"{dt.strftime('%a %b')} {dt.day}, {hour_12}:{dt.strftime('%M %p')}"

    diff = max(0, int(run_at - current.timestamp()))
    if diff < 60:
        rel = f"in {diff}s"
    elif diff < 3600:
        rel = f"in {diff // 60}m"
    elif diff < 86400:
        hrs, rem = divmod(diff, 3600)
        mins = rem // 60
        rel = f"in {hrs}h {mins}m" if mins else f"in {hrs}h"
    else:
        days, rem = divmod(diff, 86400)
        hrs = rem // 3600
        rel = f"in {days}d {hrs}h" if hrs else f"in {days}d"

    return f"{date_part} ({rel})"


def format_recurrence(recurrence: str | None) -> str:
    if not recurrence:
        return "one-shot"
    if recurrence == "daily":
        return "daily"
    if recurrence == "weekdays":
        return "weekdays"
    if recurrence.startswith("weekly:"):
        return f"every {recurrence.split(':', 1)[1].capitalize()}"
    return recurrence


class ScheduleStore:
    """JSON-backed persistent store for scheduled Discord jobs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._jobs: dict[str, ScheduledJob] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self._jobs = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._jobs = {}
            return
        if not isinstance(raw, list):
            self._jobs = {}
            return
        loaded: dict[str, ScheduledJob] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                job = ScheduledJob.from_dict(item)
            except (KeyError, TypeError, ValueError):
                continue
            loaded[job.id] = job
        self._jobs = loaded

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = [job.to_dict() for job in self.list_jobs()]
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def add(
        self,
        *,
        prompt: str,
        channel_id: int,
        user_id: int,
        run_at: float,
        recurrence: str | None = None,
        time_of_day: tuple[int, int] | None = None,
        reply_context: dict[str, Any] | None = None,
        created_at: float | None = None,
    ) -> ScheduledJob:
        job_id = uuid.uuid4().hex[:4]
        while job_id in self._jobs:
            job_id = uuid.uuid4().hex[:4]

        job = ScheduledJob(
            id=job_id,
            prompt=prompt,
            channel_id=channel_id,
            user_id=user_id,
            run_at=run_at,
            recurrence=recurrence,
            time_of_day=list(time_of_day) if time_of_day else None,
            reply_context=reply_context,
            created_at=created_at if created_at is not None else datetime.now().timestamp(),
        )
        self._jobs[job.id] = job
        self._save()
        return job

    def list_jobs(self) -> list[ScheduledJob]:
        return sorted(self._jobs.values(), key=lambda j: j.run_at)

    def cancel(self, job_id: str) -> ScheduledJob | None:
        target_id = job_id.strip().lower()
        for existing_id in list(self._jobs):
            if existing_id.lower() == target_id:
                removed = self._jobs.pop(existing_id)
                self._save()
                return removed
        return None

    def cancel_all(self) -> int:
        count = len(self._jobs)
        if count:
            self._jobs.clear()
            self._save()
        return count

    def pop_due(self, now_ts: float) -> list[ScheduledJob]:
        """Return all due jobs, removing one-shots and advancing recurring schedules."""
        due = [job for job in self.list_jobs() if job.run_at <= now_ts]
        if not due:
            return []

        now_dt = datetime.fromtimestamp(now_ts).astimezone()
        for job in due:
            if job.recurrence and job.time_of_day:
                next_dt = compute_next_recurrence(job.recurrence, job.time_of_day, now_dt)
                job.run_at = next_dt.timestamp()
            else:
                self._jobs.pop(job.id, None)

        self._save()
        return due

    def reconcile_on_startup(
        self, now_ts: float, grace_seconds: int = 300
    ) -> list[ScheduledJob]:
        """Advance overdue recurring jobs and prune stale one-shot jobs on startup."""
        dropped: list[ScheduledJob] = []
        changed = False
        now_dt = datetime.fromtimestamp(now_ts).astimezone()

        for job in list(self._jobs.values()):
            if job.run_at > now_ts:
                continue
            if job.recurrence and job.time_of_day:
                next_dt = compute_next_recurrence(job.recurrence, job.time_of_day, now_dt)
                job.run_at = next_dt.timestamp()
                changed = True
            elif (now_ts - job.run_at) > grace_seconds:
                self._jobs.pop(job.id, None)
                dropped.append(job)
                changed = True

        if changed:
            self._save()
        return dropped
