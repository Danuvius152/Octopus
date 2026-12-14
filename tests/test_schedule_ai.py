"""Unit tests for natural-language schedule parsing (server/schedule_ai.py).

The pure helpers are tested directly; the AI path is tested with an injected
fake runner so no real `claude` CLI is needed."""

from datetime import UTC, datetime

import pytest

from server.harness.profile import PARSER_TEXT
from server.schedule_ai import (
    ScheduleParseError,
    build_explicit_schedule,
    derive_name,
    describe_cron,
    extract_json,
    format_interval,
    interval_trigger,
    local_timezone,
    parse_interval_token,
    parse_rigid,
    parse_schedule_text,
    recurrence_label_for,
    resolve_timezone,
    validate_parsed,
)

# --- interval token + formatting ------------------------------------------- #


@pytest.mark.parametrize(
    "token,expected",
    [("30s", 30), ("15m", 900), ("2h", 7200), ("1d", 86400), ("5", 300), ("  2H ", 7200)],
)
def test_parse_interval_token_ok(token, expected):
    assert parse_interval_token(token) == expected


@pytest.mark.parametrize("token", ["soon", "m", "0", "1.5h", ""])
def test_parse_interval_token_rejects(token):
    assert parse_interval_token(token) is None


@pytest.mark.parametrize(
    "seconds,expected",
    [(86400, "1d"), (7200, "2h"), (2700, "45m"), (90, "90s")],
)
def test_format_interval(seconds, expected):
    assert format_interval(seconds) == expected


def test_derive_name():
    assert derive_name("Check email\nmore") == "Check email"
    assert derive_name("   ") == "Scheduled task"
    long = "a" * 80
    assert derive_name(long).endswith("…") and len(derive_name(long)) <= 48


def test_recurrence_label_for_fallbacks():
    assert recurrence_label_for({"interval_seconds": 600, "recurrence_label": "Midnight"}) == "Every 10m"
    assert recurrence_label_for({"interval_seconds": 2700, "cron": None}) == "Every 45m"
    assert recurrence_label_for({"cron": "0 9 * * *", "recurrence_label": "Noon"}) == "Every day at 09:00"
    assert recurrence_label_for({"cron": "0 9 * * 1,,3"}) == "Cron 0 9 * * 1,,3"
    assert recurrence_label_for({"run_at": "bad-time", "recurrence_label": "Noon"}) == "Once at bad-time"
    assert recurrence_label_for({"run_at": "2030-01-01T18:00Z", "timezone": "Bad/Zone"}) == "Once at 2030-01-01T18:00Z"
    assert recurrence_label_for({}) == "—"


# --- rigid fast path -------------------------------------------------------- #


def test_parse_rigid_interval():
    p = parse_rigid("45m e2e probe")
    assert p is not None
    assert p.interval_seconds == 2700
    assert p.cron is None
    assert p.prompt == "e2e probe"
    assert p.recurrence_label == "Every 45m"


def test_parse_rigid_non_interval_returns_none():
    # First token isn't an interval → defer to the AI path.
    assert parse_rigid("Check my email every morning") is None


def test_parse_rigid_too_short_raises():
    with pytest.raises(ScheduleParseError):
        parse_rigid("30s too fast")


def test_parse_rigid_interval_only_no_prompt():
    assert parse_rigid("30m") is None


# --- JSON extraction -------------------------------------------------------- #


def test_extract_json_fenced():
    obj = extract_json('```json\n{"a": 1}\n```')
    assert obj == {"a": 1}


def test_extract_json_with_prose():
    obj = extract_json('Here you go:\n{"a": 1, "b": "x"}\nHope that helps!')
    assert obj == {"a": 1, "b": "x"}


def test_extract_json_malformed_raises():
    with pytest.raises(ScheduleParseError):
        extract_json("not json at all")
    with pytest.raises(ScheduleParseError):
        extract_json("{not: valid}")


# --- validation ------------------------------------------------------------- #


def test_validate_interval():
    p = validate_parsed(
        {
            "name": "Ping",
            "prompt": "ping the API",
            "recurrence": {"kind": "interval", "interval_seconds": 1800},
        },
        default_tz="UTC",
        original_text="x",
    )
    assert p.interval_seconds == 1800
    assert p.recurrence_label == "Every 30m"
    assert p.run_at is None


def test_validate_cron():
    p = validate_parsed(
        {
            "name": "Gmail",
            "prompt": "summarize unread email",
            "recurrence": {"kind": "cron", "cron": "0 9 * * *"},
            "recurrence_label": "Only Sundays at noon",
        },
        default_tz="America/Los_Angeles",
        original_text="x",
    )
    assert p.cron == "0 9 * * *"
    assert p.timezone == "America/Los_Angeles"
    assert p.recurrence_label == "Every day at 09:00"
    assert p.interval_seconds is None
    assert p.run_at is None


def test_validate_once_naive_datetime():
    """kind=once with a naive datetime gets the default_tz applied."""
    p = validate_parsed(
        {
            "name": "Remind me",
            "prompt": "send reminder",
            "recurrence": {"kind": "once", "run_at_iso": "2030-06-15T15:00:00"},
            "recurrence_label": "Once on June 15 at 3:00 PM",
        },
        default_tz="America/New_York",
        original_text="remind me at 3pm on June 15",
    )
    assert p.run_at is not None
    assert "2030-06-15" in p.run_at
    assert "15:00:00" in p.run_at
    assert p.interval_seconds is None
    assert p.cron is None
    assert p.recurrence_label == "Once on 2030-06-15 at 15:00:00-04:00"


def test_validate_once_aware_datetime():
    """kind=once with a timezone-aware ISO string is preserved as-is."""
    p = validate_parsed(
        {
            "name": "One-time task",
            "prompt": "do the thing",
            "recurrence": {"kind": "once", "run_at_iso": "2030-07-04T10:00:00+05:30"},
        },
        default_tz="UTC",
        original_text="do the thing at 10am IST on July 4",
    )
    assert p.run_at is not None
    assert "2030-07-04" in p.run_at
    assert "10:00:00" in p.run_at
    assert p.recurrence_label == "Once on 2030-07-04 at 04:30:00+00:00"


def test_validate_once_missing_run_at_raises():
    """kind=once without run_at_iso raises ScheduleParseError."""
    with pytest.raises(ScheduleParseError):
        validate_parsed(
            {"prompt": "x", "recurrence": {"kind": "once"}},
            default_tz="UTC",
            original_text="x",
        )


def test_validate_once_invalid_datetime_raises():
    """kind=once with an unparseable datetime raises ScheduleParseError."""
    with pytest.raises(ScheduleParseError):
        validate_parsed(
            {"prompt": "x", "recurrence": {"kind": "once", "run_at_iso": "not-a-date"}},
            default_tz="UTC",
            original_text="x",
        )


@pytest.mark.parametrize(
    "obj",
    [
        {"prompt": "", "recurrence": {"kind": "interval", "interval_seconds": 60}},
        {"prompt": "x", "recurrence": {"kind": "interval", "interval_seconds": 30}},
        {"prompt": "x", "recurrence": {"kind": "cron", "cron": "nonsense"}},
        {"prompt": "x", "recurrence": {"kind": "cron", "cron": "99 99 * * *"}},
        {"prompt": "x", "recurrence": {"kind": "once"}},
        {"prompt": "x", "recurrence": {"kind": "once", "run_at_iso": "not-a-date"}},
        {"prompt": "x", "recurrence": {"kind": "weekly"}},
        {"prompt": "x"},
    ],
)
def test_validate_rejects(obj):
    with pytest.raises(ScheduleParseError):
        validate_parsed(obj, default_tz="UTC", original_text="x")


def test_validate_derives_name_when_missing():
    p = validate_parsed(
        {"prompt": "do the thing", "recurrence": {"kind": "interval", "interval_seconds": 60}},
        default_tz="UTC",
        original_text="x",
    )
    assert p.name == "do the thing"


# --- orchestration (rigid vs AI) ------------------------------------------- #


@pytest.mark.asyncio
async def test_parse_schedule_text_rigid_skips_ai():
    called = False

    async def fake_runner(*a, **k):
        nonlocal called
        called = True
        return "{}"

    p = await parse_schedule_text("30m check build", runner=fake_runner)
    assert p.interval_seconds == 1800
    assert called is False  # rigid path took it, no AI call


@pytest.mark.asyncio
async def test_parse_schedule_text_ai_cron():
    async def fake_runner(ctx):
        # The prompt should carry the timezone we passed.
        assert "America/Los_Angeles" in ctx.prompt
        assert ctx.accepted_isolations == PARSER_TEXT
        return (
            '```json\n{"name":"Gmail","prompt":"summarize unread email",'
            '"recurrence":{"kind":"cron","cron":"0 9 * * *"},'
            '"recurrence_label":"Every day at 9:00 AM"}\n```'
        )

    p = await parse_schedule_text(
        "summarize my unread email every morning 9am",
        timezone="America/Los_Angeles",
        now_iso="2026-05-21T14:00:00",
        runner=fake_runner,
    )
    assert p.cron == "0 9 * * *"
    assert p.timezone == "America/Los_Angeles"
    assert p.prompt == "summarize unread email"


@pytest.mark.asyncio
async def test_parse_schedule_text_ai_error_propagates():
    async def fake_runner(*a, **k):
        return "the model rambled with no json"

    with pytest.raises(ScheduleParseError):
        await parse_schedule_text("do something clever sometime", runner=fake_runner)


@pytest.mark.asyncio
async def test_parse_schedule_text_empty_raises():
    with pytest.raises(ScheduleParseError):
        await parse_schedule_text("   ")


@pytest.mark.asyncio
async def test_harness_run_oneshot_is_the_default_runner():
    """With no explicit runner, the AI path calls harness.run_oneshot —
    backend-agnostic, the agent's own harness (claude-code or codex)."""

    class FakeHarness:
        called_with = None

        async def run_oneshot(self, ctx):
            FakeHarness.called_with = ctx
            return (
                '{"name":"X","prompt":"do it","recurrence":'
                '{"kind":"interval","interval_seconds":300},"recurrence_label":"every 5m"}'
            )

    p = await parse_schedule_text("something useful every 5 minutes", harness=FakeHarness())
    assert p.interval_seconds == 300
    assert FakeHarness.called_with.accepted_isolations == PARSER_TEXT


@pytest.mark.asyncio
async def test_parse_schedule_text_no_harness_no_runner_raises():
    """A free-text (non-rigid) parse with no harness and no runner is an
    explicit error, not a silent fallback to some hardcoded CLI."""
    with pytest.raises(ScheduleParseError):
        await parse_schedule_text("do something clever sometime")


# --- explicit (structured) recurrence: the agent-facing path ---------------- #
#
# `build_explicit_schedule` is what the schedule MCP tool lands in
# (schedule-tool.md §3): no AI, the caller states the recurrence outright.


def test_local_timezone_is_a_real_zone():
    """Whatever the host is set to, the answer has to load as a zone — the
    default for every agent-created cron depends on it."""
    from zoneinfo import ZoneInfo

    ZoneInfo(local_timezone())


def test_local_timezone_prefers_tz_env(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    assert local_timezone() == "Asia/Shanghai"


def test_local_timezone_ignores_a_bogus_tz_env(monkeypatch):
    """A nonsense TZ falls through to the next source rather than crashing
    every schedule creation on the box."""
    monkeypatch.setenv("TZ", "Mars/Olympus_Mons")
    from zoneinfo import ZoneInfo

    ZoneInfo(local_timezone())


def test_resolve_timezone_rejects_an_unknown_name():
    """An unrecognised zone is never silently swapped for UTC."""
    with pytest.raises(ScheduleParseError) as e:
        resolve_timezone("PST")
    assert "IANA" in str(e.value)


def test_resolve_timezone_defaults_to_the_host():
    assert resolve_timezone(None) == local_timezone()
    assert resolve_timezone("  ") == local_timezone()


@pytest.mark.parametrize(
    "cron,expected",
    [
        ("0 9 * * *", "Every day at 09:00"),
        ("30 18 * * 1", "Every Mon at 18:30"),
        ("0 9 * * 1-5", "Weekdays at 09:00"),
        ("5 4 * * 0,6", "Weekends at 04:05"),
        ("*/15 * * * *", "Every 15 minutes"),
        ("0 */2 * * *", "Every 2 hours"),
        ("0 9 1 * *", "Monthly on day 1 at 09:00"),
    ],
)
def test_describe_cron_common_shapes(cron, expected):
    assert describe_cron(cron) == expected


@pytest.mark.parametrize("cron", ["0 9 1 * 1", "0 9 * 3 *", "0 9 * * MON", "nonsense"])
def test_describe_cron_declines_what_it_would_paraphrase_badly(cron):
    """None, not a wrong sentence: the caller falls back to printing the
    expression itself."""
    assert describe_cron(cron) is None


def test_build_explicit_requires_exactly_one_recurrence():
    with pytest.raises(ScheduleParseError) as e:
        build_explicit_schedule(prompt="x")
    assert "exactly one" in str(e.value)
    with pytest.raises(ScheduleParseError) as e:
        build_explicit_schedule(prompt="x", cron="0 9 * * *", interval_seconds=300)
    assert "cron" in str(e.value) and "interval_seconds" in str(e.value)


def test_build_explicit_requires_a_prompt():
    with pytest.raises(ScheduleParseError):
        build_explicit_schedule(prompt="   ", interval_seconds=300)


def test_build_explicit_interval():
    p = build_explicit_schedule(prompt="check the build", interval_seconds=1800)
    assert (p.interval_seconds, p.cron, p.run_at) == (1800, None, None)
    assert p.recurrence_label == "Every 30m"
    assert p.name == "check the build"
    # An interval has no clock time, so it carries no timezone.
    assert p.timezone is None


def test_build_explicit_interval_floor():
    with pytest.raises(ScheduleParseError) as e:
        build_explicit_schedule(prompt="x", interval_seconds=30)
    assert "60" in str(e.value)


@pytest.mark.parametrize("seconds", [2**40, 2**63 - 1, 2**63, 10**1000, 60.5, float("inf"), float("nan"), True])
def test_interval_validation_rejects_unstorable_or_untriggerable_values(seconds):
    with pytest.raises(ScheduleParseError):
        build_explicit_schedule(prompt="Check status", interval_seconds=seconds, now=datetime(2026, 1, 1, tzinfo=UTC))


@pytest.mark.parametrize("seconds", [60, 60.0, "60", 1_000_000_000, 100_000_000_000])
def test_representable_intervals_keep_the_existing_range(seconds):
    parsed = build_explicit_schedule(prompt="Check status", interval_seconds=seconds, now=datetime(2026, 1, 1, tzinfo=UTC))
    assert parsed.interval_seconds == int(seconds)


def test_interval_validates_first_fire_including_timestamp_rounding_and_zone_boundary():
    trigger = interval_trigger(60, now=datetime(9999, 12, 31, 23, 58, 59, tzinfo=UTC), tz="UTC")
    assert trigger.get_next_fire_time(None, datetime(9999, 12, 31, 23, 58, 59, tzinfo=UTC)) == datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
    # Adding the interval is representable; converting the first fire through
    # APScheduler's float timestamp rounds it into year 10000.
    with pytest.raises(ScheduleParseError, match="first fire"):
        interval_trigger(60, now=datetime(9999, 12, 31, 23, 58, 59, 999999, tzinfo=UTC), tz="UTC")
    with pytest.raises(ScheduleParseError, match="Pacific/Kiritimati"):
        interval_trigger(60, now=datetime(9999, 12, 31, 9, 59, tzinfo=UTC), tz="Pacific/Kiritimati")


@pytest.mark.parametrize("source", ["rigid", "ai"])
def test_text_schedule_paths_share_interval_validation(source):
    with pytest.raises(ScheduleParseError):
        if source == "rigid":
            parse_rigid(f"{2**40}s Check status")
        else:
            validate_parsed({"prompt": "Check status", "recurrence": {"kind": "interval", "interval_seconds": 2**40}},
                            default_tz="UTC", original_text="a very long interval")


def test_build_explicit_cron_keeps_the_expression_and_labels_it():
    p = build_explicit_schedule(
        prompt="summarize the week",
        name="Weekly wrap",
        cron="0 17 * * 5",
        tz="Asia/Shanghai",
    )
    assert p.cron == "0 17 * * 5"
    assert p.timezone == "Asia/Shanghai"
    assert p.recurrence_label == "Every Fri at 17:00"
    assert p.name == "Weekly wrap"


def test_build_explicit_cron_must_have_five_fields():
    with pytest.raises(ScheduleParseError) as e:
        build_explicit_schedule(prompt="x", cron="0 9 * *")
    assert "5-field" in str(e.value)


def test_build_explicit_cron_must_be_valid():
    with pytest.raises(ScheduleParseError):
        build_explicit_schedule(prompt="x", cron="99 99 * * *")


def test_build_explicit_run_at_attaches_the_zone_and_must_be_future():
    from datetime import datetime, timedelta

    soon = datetime.now(UTC) + timedelta(hours=3)
    p = build_explicit_schedule(
        prompt="ping me", run_at=soon.isoformat(), tz="America/Los_Angeles"
    )
    assert p.run_at is not None and p.cron is None and p.interval_seconds is None
    assert p.recurrence_label.startswith("Once on ")

    past = datetime.now(UTC) - timedelta(minutes=1)
    with pytest.raises(ScheduleParseError) as e:
        build_explicit_schedule(prompt="ping me", run_at=past.isoformat())
    assert "past" in str(e.value)


def test_build_explicit_run_at_naive_is_read_in_the_schedule_zone():
    """A wall-clock time with no offset means that time *there* — the whole
    point of carrying a zone."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    local = datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(days=1)
    p = build_explicit_schedule(
        prompt="ping", run_at=local.replace(tzinfo=None).isoformat(), tz="Asia/Shanghai"
    )
    assert datetime.fromisoformat(p.run_at).utcoffset() == local.utcoffset()


def test_build_explicit_run_at_rejects_nonsense():
    with pytest.raises(ScheduleParseError) as e:
        build_explicit_schedule(prompt="x", run_at="tomorrow afternoon")
    assert "ISO" in str(e.value)


def test_build_explicit_can_skip_the_future_check_for_a_stored_value():
    """Re-reading an existing one-time schedule (a timezone edit, say) must
    not fail on the value it already has."""
    p = build_explicit_schedule(
        prompt="x", run_at="2020-01-01T09:00", require_future=False
    )
    assert p.run_at.startswith("2020-01-01T09:00")


# --- crontab day-of-week: 0 is Sunday -------------------------------------- #
#
# `CronTrigger.from_crontab` counts day-of-week from Monday while crontab counts
# from Sunday, so every cron with a day-of-week field fired a day late:
# "weekdays at 9" ran Tue-Sat, and "Sundays at 9" ran on Monday. Found by the
# real-CLI test — the model wrote `0 9 * * 1-5` correctly and the tool answered
# "next Saturday".


def test_dow_field_is_read_as_crontab_reads_it():
    from server.schedule_ai import _crontab_dow_field

    assert _crontab_dow_field("*") == "*"
    assert _crontab_dow_field("0") == "sun"
    assert _crontab_dow_field("6") == "sat"
    # crontab allows 7 for Sunday as well as 0.
    assert _crontab_dow_field("7") == "sun"
    assert _crontab_dow_field("1-5") == "mon,tue,wed,thu,fri"
    assert _crontab_dow_field("0,6") == "sun,sat"
    # A range that wraps the week is legal.
    assert _crontab_dow_field("5-1") == "sun,mon,fri,sat"
    assert _crontab_dow_field("*/2") == "sun,tue,thu,sat"
    # Names, in either case, mean what they say.
    assert _crontab_dow_field("MON-FRI") == "mon,tue,wed,thu,fri"


def test_dow_field_rejects_nonsense():
    from server.schedule_ai import _crontab_dow_field

    for field in ("8", "-1", "mon-funday", "1-", "*/0"):
        with pytest.raises(ValueError):
            _crontab_dow_field(field)


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("0 9 * * 1-5", "Mon 2026-09-28 09:00"),
        ("0 9 * * 0", "Sun 2026-09-27 09:00"),
        ("0 9 * * 6", "Sat 2026-09-26 09:00"),
        ("30 18 * * 1", "Mon 2026-09-28 18:30"),
        ("0 9 * * *", "Sat 2026-09-26 09:00"),
        ("*/15 * * * *", "Fri 2026-09-25 20:45"),
    ],
)
def test_cron_trigger_fires_on_the_day_the_expression_names(expr, expected):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from server.schedule_ai import cron_trigger

    zone = ZoneInfo("America/Los_Angeles")
    friday_evening = datetime(2026, 9, 25, 20, 31, tzinfo=zone)
    fire = cron_trigger(expr, "America/Los_Angeles").get_next_fire_time(
        None, friday_evening
    )
    assert fire is not None
    assert fire.strftime("%a %Y-%m-%d %H:%M") == expected


def test_cron_trigger_disagrees_with_from_crontab_on_purpose():
    """The regression guard: if APScheduler ever fixes its own reading, this
    test fails and says so, rather than the translation silently doubling up."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from apscheduler.triggers.cron import CronTrigger

    from server.schedule_ai import cron_trigger

    zone = ZoneInfo("America/Los_Angeles")
    friday_evening = datetime(2026, 9, 25, 20, 31, tzinfo=zone)
    theirs = CronTrigger.from_crontab("0 9 * * 1-5", timezone=zone)
    ours = cron_trigger("0 9 * * 1-5", "America/Los_Angeles")
    assert theirs.get_next_fire_time(None, friday_evening).weekday() == 5  # Saturday
    assert ours.get_next_fire_time(None, friday_evening).weekday() == 0  # Monday


def test_cron_trigger_needs_five_fields():
    from server.schedule_ai import cron_trigger

    with pytest.raises(ValueError):
        cron_trigger("0 9 * *")
