"""Natural-language schedule parsing for the `/schedule` command.

Two-tier parse, both harness-agnostic so there's a single source of truth:

  1. Deterministic *rigid* fast path — `<interval> <prompt>` (e.g.
     "30m check email"). No AI, no network, instant. Covers explicit forms.
  2. AI path — a one-shot model call (`harness.run_oneshot`) that turns free
     text like "summarize my gmail unreads every morning 9am" into a structured
     recurrence (cron, interval or one-time) and a task prompt. Runs on the
     agent's own harness (claude-code or codex) with its resolved credential —
     no hardcoded binary.

The pure helpers (rigid parse, JSON extraction, validation, label
formatting) are unit-tested directly; the one-shot call goes through the
harness, so route/unit tests pass a fake harness (or `runner`).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

if TYPE_CHECKING:
    from .harness import HarnessCredential

logger = logging.getLogger(__name__)

MIN_INTERVAL_SECONDS = 60

USAGE = (
    "Tell me what to run and when — e.g. "
    '"/schedule summarize my unread email every morning at 9am" or '
    '"/schedule 30m check the build".'
)


class ScheduleParseError(Exception):
    """Raised when text can't be turned into a valid schedule. The message is
    user-facing (surfaced in the chat as a notice / 422 detail)."""


@dataclass
class ParsedSchedule:
    name: str
    prompt: str
    interval_seconds: int | None
    cron: str | None
    timezone: str | None
    recurrence_label: str
    run_at: str | None = None  # ISO datetime for one-time schedules


# --------------------------------------------------------------------------- #
# Formatting / labels
# --------------------------------------------------------------------------- #


def format_interval(seconds: int) -> str:
    """Compact interval like "45m" / "2h" / "1d" (mirrors the old web helper)."""
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def stored_run_at(run_at: str) -> datetime:
    """Legacy timestamps without an offset represent UTC in the runner."""
    when = datetime.fromisoformat(run_at)
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _once_label(run_at: str, zone: str) -> str:
    local = stored_run_at(run_at).astimezone(ZoneInfo(zone))
    return "Once on " + local.isoformat().replace("T", " at ")


def recurrence_label_for(row: dict) -> str:
    """Derive display text from the definition, including quarantined rows."""
    if (raw := row.get("run_at")) is not None:
        try:
            return _once_label(raw, row.get("timezone") or "UTC")
        except (ValueError, OverflowError, ZoneInfoNotFoundError):
            return f"Once at {raw}"
    if cron := row.get("cron"):
        try:
            return describe_cron(cron) or f"Cron {cron}"
        except ValueError:
            return f"Cron {cron}"
    interval = row.get("interval_seconds")
    if interval:
        return f"Every {format_interval(int(interval))}"
    return "—"


def derive_name(prompt: str) -> str:
    """A short schedule name from its prompt: first line, trimmed, capped."""
    first_line = prompt.split("\n", 1)[0].strip()
    if not first_line:
        return "Scheduled task"
    if len(first_line) <= 48:
        return first_line
    return first_line[:47].rstrip() + "…"


# --------------------------------------------------------------------------- #
# Explicit (structured) recurrence — the agent-facing path
# --------------------------------------------------------------------------- #


def local_timezone() -> str:
    """The host's IANA timezone name.

    The browser supplies its timezone for `/schedule`. Structured tool calls
    without an explicit timezone use the host's IANA configuration, falling
    back to UTC when no valid host setting can be resolved.
    """
    candidates: list[str] = [(os.environ.get("TZ") or "").strip()]
    try:
        candidates.append(Path("/etc/timezone").read_text().strip())
    except OSError:
        pass
    try:
        link = os.path.realpath("/etc/localtime")
        if "/zoneinfo/" in link:
            candidates.append(link.split("/zoneinfo/", 1)[1])
    except OSError:
        pass
    for name in candidates:
        if not name:
            continue
        try:
            ZoneInfo(name)
            return name
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            continue
    return "UTC"


def resolve_timezone(tz: str | None) -> str:
    """Validate an explicitly-given IANA zone, or fall back to the host's.

    A name passed deliberately and not recognised is an error: silently
    substituting UTC would move every fire without saying so.
    """
    if not tz or not tz.strip():
        return local_timezone()
    tz = tz.strip()
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise ScheduleParseError(
            f"Unknown timezone {tz!r} — use an IANA name like "
            "'America/Los_Angeles' or 'Asia/Shanghai'."
        )
    return tz


_DOW_NAMES = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")

# APScheduler's own day-of-week vocabulary, indexed by the crontab number.
_APS_DOW = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_DOW_ALIASES = {name: i for i, name in enumerate(_APS_DOW)}


def _weekday_numbers(field: str) -> list[int]:
    """Expand crontab weekdays once for both scheduling and display.

    This exists because `CronTrigger.from_crontab` is not a crontab parser in
    the part that matters: its `day_of_week` counts 0 = **Monday**, while
    crontab — and every source a user or a model will quote — counts
    0 = Sunday. `0 9 * * 1-5` therefore fired Tue-Sat, and `0 9 * * 0` fired
    Monday. Naming the days removes the ambiguity entirely; APScheduler reads
    `mon-fri` the way everyone means it.

    Every form is reduced to the set of days it matches, so
    ranges, lists, steps, `7` for Sunday and three-letter names all
    land in one place. Raises ValueError on anything it cannot read, which the
    callers surface as "not a valid crontab expression".
    """
    def one(token: str) -> int:
        token = token.strip().lower()
        if token in _DOW_ALIASES:
            return _DOW_ALIASES[token]
        value = int(token)
        if not 0 <= value <= 7:
            raise ValueError(f"day-of-week out of range: {token}")
        return value  # Keep 7 distinct until a numeric range's step is applied.

    days: set[int] = set()
    for part in field.split(","):
        step = 1
        if "/" in part:
            part, _, raw_step = part.partition("/")
            step = int(raw_step)
            if step < 1:
                raise ValueError("day-of-week step must be positive")
        if not part.strip():
            raise ValueError("empty day-of-week list item or step base")
        if part.strip() == "*":
            span = list(range(7))
        elif "-" in part.strip().lstrip("-"):
            lo_raw, _, hi_raw = part.partition("-")
            lo, hi = one(lo_raw), one(hi_raw)
            if lo_raw.strip().isdigit() and hi_raw.strip().isdigit() and lo <= hi:
                # Ordinary numeric ranges use the written 0..7 domain. In
                # particular 0-7/2 selects 0,2,4,6 before Sunday aliases merge.
                span = list(range(lo, hi + 1))
            else:
                # Named and wrapping ranges use the seven-day ring, with no
                # second Sunday; 7-0 therefore selects just that one day.
                lo, hi = lo % 7, hi % 7
                span = list(range(lo, hi + 1)) if lo <= hi else list(range(lo, 7)) + list(range(hi + 1))
        else:
            span = [one(part)]
        days.update(day % 7 for i, day in enumerate(span) if i % step == 0)
    if not days:
        raise ValueError("day-of-week matched no days")
    return sorted(days)


def _crontab_dow_field(field: str) -> str:
    if field in ("*", "?"):
        return "*"
    return ",".join(_APS_DOW[d] for d in _weekday_numbers(field))


def cron_trigger(expr: str, tz: str | None = None) -> BaseTrigger:
    """Build the trigger for the supported five-field cron dialect.

    The one place a cron string becomes a schedule, so the day-of-week
    translation above cannot be forgotten by one caller — the validator, the
    runner and the tests all come through here.
    """
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError("a crontab expression has five fields")
    minute, hour, day, month, dow = fields
    # Vixie records the leading star before parsing lists/steps. A complete
    # set of days cannot recover this flag (1,*/2 differs from */2,1).
    day_star = day.startswith("*")
    dow_star = dow.startswith("*") or dow == "?"  # Existing DOW-only wildcard alias.
    weekday = _crontab_dow_field(dow)
    common = dict(minute=minute, hour=hour, month=month, timezone=ZoneInfo(tz) if tz else None)
    if day_star or dow_star:
        return CronTrigger(day=day, day_of_week=weekday, **common)
    return OrTrigger([
        CronTrigger(day=day, day_of_week="*", **common),
        CronTrigger(day="*", day_of_week=weekday, **common),
    ])


def describe_cron(cron: str) -> str | None:
    """A crontab expression in words, for the common shapes — or None when it
    is one we'd only paraphrase badly.

    The label is what the sidebar and the Schedules page show; "0 9 * * 1-5"
    printed twice (once as the cron, once as its own label) tells the user
    nothing they didn't already see.
    """
    parts = cron.split()
    if len(parts) != 5:
        return None
    minute, hour, dom, month, dow = parts
    if month != "*" or (dom != "*" and dow != "*"):
        return None

    if dom == "*" and dow == "*":
        if hour == "*" and minute.startswith("*/") and minute[2:].isdigit():
            step = int(minute[2:])
            return f"Every {step} minutes" if step and 60 % step == 0 else None
        if minute.isdigit() and hour.startswith("*/") and hour[2:].isdigit():
            step = int(hour[2:])
            if not step or 24 % step:
                return None
            every = f"Every {step} hours"
            return every if int(minute) == 0 else f"{every} at :{int(minute):02d}"

    if not (minute.isdigit() and hour.isdigit()):
        return None
    at = f"{int(hour):02d}:{int(minute):02d}"
    if dom != "*":
        return f"Monthly on day {int(dom)} at {at}" if dom.isdigit() else None
    if dow == "*":
        return f"Every day at {at}"
    if not re.fullmatch(r"[0-9,-]+", dow):
        return None
    try:
        days = _weekday_numbers(dow)
    except ValueError:
        return None
    if days == [1, 2, 3, 4, 5]:
        return f"Weekdays at {at}"
    if days == [0, 6]:
        return f"Weekends at {at}"
    return f"Every {', '.join(_DOW_NAMES[d] for d in days)} at {at}"


def build_explicit_schedule(
    *,
    prompt: str,
    name: str | None = None,
    cron: str | None = None,
    interval_seconds: int | None = None,
    run_at: str | None = None,
    tz: str | None = None,
    now: datetime | None = None,
    require_future: bool = True,
) -> ParsedSchedule:
    """Validate a recurrence that was stated outright, with no AI in the loop.

    `/schedule` accepts natural language through the parsing model. The agent
    tool supplies recurrence fields directly, using the same `validate_parsed`
    checks without another model call.
    """
    prompt = (prompt or "").strip()
    if not prompt:
        raise ScheduleParseError("`prompt` is required — say what should run.")

    given = [
        key
        for key, value in (
            ("cron", cron),
            ("interval_seconds", interval_seconds),
            ("run_at", run_at),
        )
        if value not in (None, "")
    ]
    if len(given) != 1:
        raise ScheduleParseError(
            "Pass exactly one of `cron`, `interval_seconds` or `run_at` "
            f"(got: {', '.join(given) or 'none'})."
        )
    label = (name or "").strip() or derive_name(prompt)

    if given == ["interval_seconds"]:
        seconds = _coerce_int(interval_seconds)
        # Intervals have no wall-clock zone. Use the same host zone as the
        # Runner, rather than validating in a browser zone we do not retain.
        interval_trigger(seconds, now=now or datetime.now(UTC), tz=local_timezone())
        assert seconds is not None
        return ParsedSchedule(
            name=label,
            prompt=prompt,
            interval_seconds=seconds,
            cron=None,
            timezone=None,
            recurrence_label=f"Every {format_interval(seconds)}",
        )

    zone = resolve_timezone(tz)

    if given == ["cron"]:
        expr = str(cron).strip()
        if len(expr.split()) != 5:
            raise ScheduleParseError(
                "`cron` must be a 5-field crontab expression: "
                "'<minute> <hour> <day-of-month> <month> <day-of-week>' "
                "(e.g. '0 9 * * 1-5' for weekdays at 9am)."
            )
        try:
            cron_trigger(expr, zone)
        except (ValueError, ZoneInfoNotFoundError) as e:
            raise ScheduleParseError(f"`cron` isn't a valid crontab expression: {e}")
        return ParsedSchedule(
            name=label,
            prompt=prompt,
            interval_seconds=None,
            cron=expr,
            timezone=zone,
            recurrence_label=recurrence_label_for({"cron": expr}),
        )

    # Delivery and request IDs include the exact stored spelling, even for
    # equivalent timestamps. Only new input uses the schedule's local zone.
    raw = str(run_at)
    if require_future:
        raw = validate_run_at(raw, tz=zone, now=now).isoformat()
    try:
        once_label = _once_label(raw, zone)
    except (ValueError, OverflowError) as exc:
        raise ScheduleParseError("Invalid one-time schedule timestamp.") from exc
    return ParsedSchedule(
        name=label,
        prompt=prompt,
        interval_seconds=None,
        cron=None,
        timezone=zone,
        recurrence_label=once_label,
        run_at=raw,
    )


def interval_trigger(seconds: object, *, now: datetime, tz: str) -> IntervalTrigger:
    """Validate storage and the actual trigger's first fire, then return it."""
    value = _coerce_int(seconds)
    if value is None or value < MIN_INTERVAL_SECONDS:
        raise ScheduleParseError(f"`interval_seconds` must be a whole number of seconds, at least {MIN_INTERVAL_SECONDS}.")
    if value > 2**63 - 1:
        raise ScheduleParseError("`interval_seconds` is outside the SQLite signed 64-bit range.")
    zone = ZoneInfo(resolve_timezone(tz))
    try:
        reference = (now if now.tzinfo else now.replace(tzinfo=zone)).astimezone(UTC)
        trigger = IntervalTrigger(seconds=value, start_date=reference + timedelta(seconds=value), timezone=zone)
        if trigger.get_next_fire_time(None, reference) is None:
            raise ValueError("no first fire")
    except (OverflowError, OSError, ValueError) as exc:
        raise ScheduleParseError(f"`interval_seconds` cannot produce a representable first fire in {tz}: {exc}") from exc
    return trigger


def validate_run_at(
    run_at: str, *, tz: str | None, now: datetime | None = None,
) -> datetime:
    """Normalize a once candidate; new definitions need server time + 5s.

    Candidate parsing and the final definition write use this same rule.
    Existing values use stored_run_at instead.
    """
    zone = resolve_timezone(tz)
    try:
        when = datetime.fromisoformat(run_at.strip())
    except ValueError:
        raise ScheduleParseError(
            "`run_at` must be an ISO datetime like '2026-09-22T15:00' "
            "(local to the schedule's timezone unless it carries an offset)."
        )
    if when.tzinfo is None:
        when = when.replace(tzinfo=ZoneInfo(zone))
    reference = now or datetime.now(UTC)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=ZoneInfo(zone))
    if when <= reference + timedelta(seconds=5):
        raise ScheduleParseError(
            f"`run_at` is in the past or too close ({when.isoformat()}); "
            "a one-time schedule has to be more than 5 seconds in the future."
        )
    return when


# --------------------------------------------------------------------------- #
# Rigid fast path: "<interval> <prompt>"
# --------------------------------------------------------------------------- #

_INTERVAL_RE = re.compile(r"^(\d+)(s|m|h|d)?$", re.IGNORECASE)
_RIGID_RE = re.compile(r"^(\S+)\s+([\s\S]+)$")
_UNIT_MULT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_interval_token(token: str) -> int | None:
    """`30s`/`15m`/`2h`/`1d`, or a bare number = minutes → seconds; else None."""
    m = _INTERVAL_RE.match(token.strip())
    if not m:
        return None
    try:
        n = int(m.group(1))
    except ValueError as exc:
        raise ScheduleParseError("Interval number is too large.") from exc
    if n <= 0:
        return None
    return n * _UNIT_MULT[(m.group(2) or "m").lower()]


def parse_rigid(text: str) -> ParsedSchedule | None:
    """Parse the explicit `<interval> <prompt>` form. Returns None when the
    first token isn't an interval (so the caller falls through to AI). Raises
    ScheduleParseError when it *is* an interval but invalid (too short)."""
    m = _RIGID_RE.match(text.strip())
    if not m:
        return None
    seconds = parse_interval_token(m.group(1))
    if seconds is None:
        return None  # not the rigid form → let the AI path handle it
    if seconds < MIN_INTERVAL_SECONDS:
        raise ScheduleParseError("Minimum interval is 1m (60s).")
    prompt = m.group(2).strip()
    if not prompt:
        return None
    return build_explicit_schedule(prompt=prompt, interval_seconds=seconds)


# --------------------------------------------------------------------------- #
# AI path
# --------------------------------------------------------------------------- #


def build_parse_prompt(text: str, now_iso: str, tz: str) -> str:
    return (
        "You convert a natural-language scheduling request into a JSON object.\n\n"
        f"Current local time: {now_iso}\n"
        f"Local timezone: {tz}\n\n"
        "Return ONLY a JSON object (no prose, no markdown fences) with keys:\n"
        '- "name": a short label (max ~6 words) for the schedule.\n'
        '- "prompt": the task to run, as a clear instruction with the '
        "timing/recurrence words removed.\n"
        '- "recurrence": exactly one of:\n'
        '    {"kind":"once","run_at_iso":"<YYYY-MM-DDTHH:MM:SS>"} — for a '
        "single one-time run at a specific date/time (\"at 3pm tomorrow\", "
        "\"next Monday at 2pm\"). The datetime is in the LOCAL timezone above. "
        "Use this ONLY when the user clearly wants a single execution.\n"
        '    {"kind":"cron","cron":"<min> <hour> <day-of-month> <month> '
        '<day-of-week>"} — for recurring clock-time / day-of-week schedules '
        "(every morning, weekdays 9am, every Monday). Standard 5-field crontab "
        "interpreted in the LOCAL timezone above; day-of-week 0=Sunday..6="
        "Saturday.\n"
        '    {"kind":"interval","interval_seconds":<int>} — for "every N '
        'minutes/hours" with no specific clock time. Minimum 60.\n\n'
        f"Request: {text}"
    )


def extract_json(model_text: str) -> dict:
    """Pull the JSON object out of the model's reply (tolerates ```json fences
    and surrounding prose)."""
    s = model_text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s).strip()
    start = s.find("{")
    end = s.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ScheduleParseError("The AI returned an unexpected response. Try rephrasing.")
    try:
        obj = json.loads(s[start : end + 1])
    except json.JSONDecodeError:
        raise ScheduleParseError("The AI returned malformed JSON. Try rephrasing.")
    if not isinstance(obj, dict):
        raise ScheduleParseError("The AI returned an unexpected response. Try rephrasing.")
    return obj


def _coerce_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str) and value.strip().isdigit():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def validate_parsed(obj: dict, *, default_tz: str, original_text: str) -> ParsedSchedule:
    prompt = str(obj.get("prompt") or "").strip()
    if not prompt:
        raise ScheduleParseError("Couldn't work out the task to run. Try rephrasing.")
    name = str(obj.get("name") or "").strip() or derive_name(prompt or original_text)

    rec = obj.get("recurrence")
    if not isinstance(rec, dict):
        raise ScheduleParseError("Couldn't work out the timing. Try e.g. \"every day at 9am\".")
    kind = rec.get("kind")

    field = {"interval": "interval_seconds", "once": "run_at_iso", "cron": "cron"}.get(kind) if isinstance(kind, str) else None
    if field is None or rec.get(field) in (None, ""):
        raise ScheduleParseError("Couldn't work out the timing. Try e.g. \"every day at 9am\".")

    # The model supplies a candidate, not an already-valid definition. Pass
    # all recurrence fields so an extra conflicting field is rejected too.
    return build_explicit_schedule(
        prompt=prompt, name=name, cron=rec.get("cron"),
        interval_seconds=rec.get("interval_seconds"), run_at=rec.get("run_at_iso"),
        tz=default_tz,
    )


# Map a harness one-shot failure code to a user-facing schedule message.
_ONESHOT_ERROR_MESSAGES = {
    "unsupported": (
        "This engine doesn't support natural-language scheduling. "
        'Use the explicit form, e.g. "/schedule 30m check the build".'
    ),
    "isolation_unavailable": (
        "Natural-language scheduling is unavailable because this engine has no verified launch isolation. "
        'Use the explicit form, e.g. "/schedule 30m check the build".'
    ),
    "auth_required": (
        "Sign in with agy as the account running the Octopus service, "
        'or use the explicit form, e.g. "/schedule 30m check the build".'
    ),
    "auth_probe_unavailable": (
        "Couldn't verify the engine's sign-in status. "
        'Try again or use the explicit form, e.g. "/schedule 30m check the build".'
    ),
    "not_found": (
        "Natural-language scheduling needs the agent's CLI installed. Use the "
        'explicit form instead, e.g. "/schedule 30m check the build".'
    ),
    "timeout": 'The AI took too long to read that. Try rephrasing or use "30m …".',
    "exit_unconfirmed": 'We could not confirm that the text helper stopped. Use the explicit "30m …" form.',
    "failed": 'Couldn\'t reach the AI to read that. Try the explicit "30m …" form.',
    "bad_output": "The AI returned an unexpected response. Try rephrasing.",
    "empty": "The AI returned an empty response. Try rephrasing.",
}


async def parse_schedule_text(
    text: str,
    *,
    harness=None,
    timezone: str | None = None,
    now_iso: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    credential: HarnessCredential | None = None,
    working_dir: str | None = None,
    runner=None,
) -> ParsedSchedule:
    """Turn free text into a ParsedSchedule. Tries the rigid form first (no
    AI), then the AI path via `harness.run_oneshot`. `runner` (an async
    callable taking an OneShotContext) defaults to `harness.run_oneshot`, so
    tests can pass a fake runner or a fake harness instead of a real CLI."""
    text = (text or "").strip()
    if not text:
        raise ScheduleParseError(USAGE)

    rigid = parse_rigid(text)
    if rigid is not None:
        return rigid

    run = runner or (harness.run_oneshot if harness is not None else None)
    if run is None:
        raise ScheduleParseError(
            "Natural-language scheduling isn't available for this agent's harness. "
            'Use the explicit form, e.g. "/schedule 30m check the build".'
        )
    from .harness import HarnessOneshotError, OneShotContext
    from .harness.profile import PARSER_TEXT

    tz = resolve_timezone(timezone)
    now = now_iso or datetime.now(ZoneInfo(tz)).isoformat(timespec="minutes")
    prompt = build_parse_prompt(text, now, tz)
    ctx = OneShotContext(
        prompt=prompt, model=model, credential=credential, working_dir=working_dir,
        reasoning_effort=reasoning_effort,
        service_tier=service_tier,
        accepted_isolations=PARSER_TEXT,
    )
    try:
        model_text = await run(ctx)
    except HarnessOneshotError as e:
        raise ScheduleParseError(
            str(e) if e.code in {"configuration", "unauthorized"} else _ONESHOT_ERROR_MESSAGES.get(e.code, _ONESHOT_ERROR_MESSAGES["failed"])
        )
    return validate_parsed(extract_json(model_text), default_tz=tz, original_text=text)
