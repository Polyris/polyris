"""The anonymous daily ping a platform sends about itself (ADR #143).

The sweeper sends it once a UTC day while the setting in the ``_telemetry`` row
is ``enable``, and no earlier than 24 hours after the first ``enable``. The
console's Settings → Telemetry shows the last ping as it was sent and the next
one, which ``build`` makes for both. ``polyris-up`` and the console write the
setting with ``setting_update``.

``docs/reference/TELEMETRY.md`` lists every field of the ping;
``tests/docs/test_telemetry_doc.py`` keeps it equal to ``FIELDS`` and the keys
below. The receiver (``polyris-infra``) keeps only what its schema version 1
lists, and refuses the installation's second ping of a UTC day with 409.

The module is pure apart from ``send``, the one call to the receiver.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import statistics
import textwrap
import urllib.error
import urllib.request
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple, get_args

from . import __version__
from .constants import SCHEDULE_PRESETS, ExecutionStatus, TaskSpecKey, TaskTypeLiteral, TelemetryOutcome, TelemetrySetting
from .coordination import run_end, run_row
from .coordination.times import format_utc, parse_utc
from .granularity import infer_cron_cadence

# ── Where the ping goes (ADR #143 §7) ───────────────────────────────────────
#: The receiver. Only a release changes it: no stack parameter or setting does. The test receiver's address
#: until the project's domain exists; the release that ships the sender sets the domain.
RECEIVER_URL = "https://d2tfr3fn9jh9ai.cloudfront.net/"
#: "What we collect": a stable address on the project's domain that leads to docs/reference/TELEMETRY.md.
#: polyris-up and the console show it, so every release prints it for good.
LINK = "https://polyris.io/telemetry"
#: The receiver often meets a cold start; with less, a ping it stored may read as failed.
TIMEOUT_SECONDS = 10
#: The receiver refuses a larger body with 413.
MAX_BYTES = 4096
#: The reads a ping counts from may take this long in the sweeper, checked per pipeline (Principle #52); past it,
#: the day's ping is recorded as not built, and the engine's checks keep the rest of the sweep.
READ_BUDGET = timedelta(seconds=30)

# ── When (ADR #143 §1) ──────────────────────────────────────────────────────
#: The first ping goes no earlier than this long after the first ``enable``, the notice's time.
FIRST_PING_AFTER = timedelta(hours=24)

# ── The ``_telemetry`` row of ``pipeline-tokens`` (ADR #143 §2) ──────────────
#: Its key. ``_``-prefixed rows are internal: every console loop skips them (``should_skip_token_row``).
ROW_KEY = "_telemetry"
SETTING = "setting"                    # TelemetrySetting; absent: nothing is sent
INSTALLATION_ID = "installation_id"    # written once, with the first enable
INSTALLED_AT = "installed_at"          # YYYY-MM-DD, written once
ENABLED_AT = "enabled_at"              # the first enable, the notice's time: written once
FIRST_SUCCESS_AT = "first_success_at"  # YYYY-MM-DD, written once by the sweeper
LAST_PING = "last_ping"                # the last attempt: only the last is kept
#: The last ping's fields.
SENT_AT = "sent_at"
STATUS = "status"                      # the HTTP status, or None when no answer came
ANSWER = "answer"                      # the answer's text, cut to ANSWER_MAX characters
OUTCOME = "outcome"                    # TelemetryOutcome
BODY = "body"                          # the JSON as sent; empty when the ping could not be built
ANSWER_MAX = 500
#: The notice's lines, whatever the receiver's host: as wide as the other lines polyris-up prints.
NOTICE_WIDTH = 96


class RowError(ValueError):
    """The ``_telemetry`` row holds a value its readers cannot parse (Principle #51): the sweeper sends nothing and
    logs the cause at each sweep, and the console shows it in place of the next ping."""

# ── What the ping carries: schema version 1 (ADR #143 §8) ───────────────────
SCHEMA_VERSION = 1
FIELDS = ("schema_version", "installation_id", "version", "aws_region", "installed_at", "first_success_at",
          "pipelines", "tasks_per_pipeline", "schedules", "tasks_by_type", "runs_24h", "features")
TASKS_PER_PIPELINE = ("median", "max")
#: A pipeline's schedule: a cadence of ``infer_cron_cadence``, a push trigger (``event``), none (``manual``), or
#: any other (``other``, e.g. ``rate(6 hours)``), so the seven add up to ``pipelines``.
SCHEDULES = ("hourly", "daily", "weekly", "monthly", "event", "manual", "other")
TASK_TYPES: Tuple[str, ...] = get_args(TaskTypeLiteral)
RUN_STATUSES = (ExecutionStatus.RUNNING, ExecutionStatus.SUCCESS, ExecutionStatus.FAILED, ExecutionStatus.ABORTED)
FEATURES = ("assets", "wait_for", "push", "backfill")
#: The ``triggered_by`` of a run the ``bulk-backfill`` state machine starts (``features.backfill``);
#: ``tests/sdk/test_telemetry.py`` checks that the template passes it.
BACKFILL_TRIGGER = "backfill"


@dataclass(frozen=True)
class Pipeline:
    """What the ping counts of one pipeline: its registry entry and its tasks' spec fields."""

    schedule: str = ""
    #: The registry's ``asset_schedule``: JSON text whose ``assets`` a push trigger names.
    asset_schedule: str = ""
    task_count: int = 0
    tasks: Tuple[Mapping[str, Any], ...] = field(default_factory=tuple)


def is_pipeline(registry_item: Mapping[str, Any]) -> bool:
    """Whether a registry row is a pipeline: an internal row (``__global_settings__``) is not."""
    name = str(registry_item.get("pipeline_name") or "")
    return bool(name) and not name.startswith("_")


def pipeline(registry_item: Mapping[str, Any], tasks: Sequence[Mapping[str, Any]]) -> Pipeline:
    """A pipeline as the ping counts it, from its registry row and its tasks' spec fields (none before 1.3)."""
    try:
        count = int(registry_item.get("task_count") or 0)
    except (TypeError, ValueError):
        count = 0
    return Pipeline(schedule=str(registry_item.get("schedule") or ""),
                    asset_schedule=str(registry_item.get("asset_schedule") or ""),
                    task_count=count or len(tasks), tasks=tuple(tasks))


def schedule_kind(p: Pipeline) -> str:
    """The key of ``schedules`` that counts the pipeline. A preset that sets no schedule (``@once``) is ``manual``."""
    if _pushed(p):
        return "event"
    expression = p.schedule.strip()
    if not expression or (expression in SCHEDULE_PRESETS and SCHEDULE_PRESETS[expression] is None):
        return "manual"
    return infer_cron_cadence(expression) or "other"


def _pushed(p: Pipeline) -> bool:
    try:
        parsed = json.loads(p.asset_schedule) if p.asset_schedule else {}
    except ValueError:
        return False
    return isinstance(parsed, dict) and bool(parsed.get("assets"))


def run_status(run: Mapping[str, Any]) -> str:
    """A run's status as the console shows it, from its run row (ADR #137 §4)."""
    summary = run.get(run_row.SUMMARY)
    counts = {str(status): int(n) for status, n in summary.items()} if isinstance(summary, Mapping) else None
    return run_end.shown_status(counts, step_failed=bool(run.get(run_row.STEP_FAILURE)))


def first_success(row: Mapping[str, Any], runs: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """``first_success_at``: the day the row holds, else the day the earliest success of ``runs`` finished."""
    stored = row.get(FIRST_SUCCESS_AT)
    if stored:
        return str(stored)
    days = [str(run.get(run_row.FINISHED_AT) or run.get(run_row.STARTED_AT))[:10]
            for run in runs if run_status(run) == ExecutionStatus.SUCCESS]
    return min(days) if days else None


def build(*, row: Optional[Mapping[str, Any]], pipelines: Sequence[Pipeline], runs: Sequence[Mapping[str, Any]],
          now: datetime, region: str, version: str = __version__) -> Dict[str, Any]:
    """The ping, schema version 1, of a platform whose ``_telemetry`` row is ``row``.

    ``pipelines`` are its pipelines (``is_pipeline``), and ``runs`` its run rows of
    ``runs_day(now)``, as ``run-start-index`` projects them; any of another day is
    left out. A row without an installation id gives ``null``: the sweeper never
    sends such a ping (``due``), and the console shows it as is.
    """
    row = row or {}
    day = runs_day(now)
    window = [run for run in runs if str(run.get(run_row.STARTED_AT) or "")[:10] == day]
    counts = [p.task_count for p in pipelines]
    median = statistics.median(counts) if counts else 0
    types = Counter(str(task.get(TaskSpecKey.TASK_TYPE.value)) for p in pipelines for task in p.tasks)
    statuses = Counter(run_status(run) for run in window)
    kinds = Counter(schedule_kind(p) for p in pipelines)
    tasks = [task for p in pipelines for task in p.tasks]
    return {
        "schema_version": SCHEMA_VERSION,
        "installation_id": row.get(INSTALLATION_ID) or None,
        "version": version,
        "aws_region": region,
        "installed_at": row.get(INSTALLED_AT) or None,
        "first_success_at": first_success(row, window),
        "pipelines": len(pipelines),
        "tasks_per_pipeline": {"median": int(median) if float(median).is_integer() else median,
                               "max": max(counts, default=0)},
        "schedules": {kind: kinds[kind] for kind in SCHEDULES},
        "tasks_by_type": {kind: types[kind] for kind in TASK_TYPES},
        "runs_24h": {status: statuses[status] for status in RUN_STATUSES},
        "features": {
            "assets": any(task.get(TaskSpecKey.OUTLETS.value) for task in tasks),
            "wait_for": any(task.get(TaskSpecKey.WAIT_FOR.value) for task in tasks),
            "push": kinds["event"] > 0,
            "backfill": any(run.get(run_row.TRIGGERED_BY) == BACKFILL_TRIGGER for run in window),
        },
    }


def encode(ping: Mapping[str, Any]) -> bytes:
    """The body as sent: compact JSON, refused above ``MAX_BYTES`` (the receiver answers 413)."""
    body = json.dumps(ping, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_BYTES:
        raise ValueError(f"the ping is {len(body)} bytes, above the receiver's {MAX_BYTES}")
    return body


def headers(body: bytes) -> Dict[str, str]:
    """The receiver's CloudFront signs the request with the body's hash the sender gives; without it, 403."""
    return {"Content-Type": "application/json", "x-amz-content-sha256": hashlib.sha256(body).hexdigest()}


# ── When the ping is due ────────────────────────────────────────────────────


def _day(moment: datetime) -> str:
    return format_utc(moment)[:10]


def due(row: Optional[Mapping[str, Any]], now: datetime) -> bool:
    """Whether the sweeper sends a ping now: the setting is ``enable``, 24 hours have passed since the first
    ``enable``, and no ping was tried on this UTC day, whatever its answer (ADR #143 §1, §6)."""
    at = next_ping_at(row, now)
    return at is not None and at <= now


def next_ping_at(row: Optional[Mapping[str, Any]], now: datetime) -> Optional[datetime]:
    """The earliest time of the next ping, or None while none will go: the setting is not ``enable``, or the
    row lacks the installation id or the first enable's time, which every writer of ``enable`` writes."""
    row = row or {}
    if row.get(SETTING) != TelemetrySetting.ENABLE or not row.get(INSTALLATION_ID) or not row.get(ENABLED_AT):
        return None
    try:
        at = max(now, parse_utc(str(row[ENABLED_AT])) + FIRST_PING_AFTER)
    except ValueError as e:
        raise RowError(f"{ENABLED_AT} is not a UTC time: {row[ENABLED_AT]!r}") from e
    last = row.get(LAST_PING) or {}
    if not isinstance(last, Mapping):
        raise RowError(f"{LAST_PING} is not a map: {last!r}")
    sent = str(last.get(SENT_AT) or "")[:10]
    if sent and sent >= _day(at):
        try:
            at = datetime.fromisoformat(f"{sent}T00:00:00+00:00") + timedelta(days=1)
        except ValueError as e:
            raise RowError(f"{LAST_PING}.{SENT_AT} is not a UTC time: {last.get(SENT_AT)!r}") from e
    return at


def runs_day(now: datetime) -> str:
    """The start day (``run_row.START_DAY``) whose runs ``runs_24h`` counts: the whole UTC day before the ping's
    (ADR #143 §8). Pings go minutes after midnight, when a run of the default ``@daily`` schedule has just started:
    a window of the last 24 hours saw it running every day, and never saw it end."""
    return _day(now - timedelta(days=1))


# ── Sending and recording ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Answer:
    """The receiver's answer: its HTTP status, or None when none came (a timeout, a network error)."""

    status: Optional[int]
    text: str


def send(body: bytes, *, url: str = RECEIVER_URL, timeout: float = TIMEOUT_SECONDS) -> Answer:
    """POST the ping; every answer, and the lack of one, comes back as an ``Answer``."""
    request = urllib.request.Request(url, data=body, method="POST", headers=headers(body))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 — a constant https URL
            return Answer(int(response.status), _text(response))
    except urllib.error.HTTPError as e:
        return Answer(int(e.code), _text(e))
    except (OSError, http.client.HTTPException) as e:   # a timeout, a refused connection, a broken status line
        return Answer(None, f"{type(e).__name__}: {e}")


def _text(answer: Any) -> str:
    """The answer's text. A body cut off or stalled keeps the status, which alone decides the outcome."""
    try:
        raw = answer.read()
    except (OSError, http.client.HTTPException) as e:
        return f"The answer's text could not be read: {type(e).__name__}: {e}"[:ANSWER_MAX]
    return raw.decode("utf-8", errors="replace")[:ANSWER_MAX]


def outcome(status: Optional[int]) -> str:
    """What became of a ping, by the receiver's status (ADR #143 §6)."""
    if status in (202, 409):
        return TelemetryOutcome.DELIVERED
    if status in (400, 403, 405, 413):
        return TelemetryOutcome.REFUSED
    return TelemetryOutcome.FAILED


def last_ping(*, body: bytes, answer: Answer, now: datetime) -> Dict[str, Any]:
    """The row's record of a ping: the body as sent, the answer, and what became of it."""
    return {SENT_AT: format_utc(now), STATUS: answer.status, ANSWER: answer.text[:ANSWER_MAX],
            OUTCOME: outcome(answer.status), BODY: body.decode("utf-8")}


def not_built(*, error: str, now: datetime) -> Dict[str, Any]:
    """The row's record of a day whose ping could not be built: nothing was sent, and the next day tries again."""
    return {SENT_AT: format_utc(now), STATUS: None, ANSWER: f"Not sent: {error}"[:ANSWER_MAX],
            OUTCOME: TelemetryOutcome.FAILED, BODY: ""}


def record_update(ping: Mapping[str, Any], *, first_success_at: Optional[str]) -> Dict[str, Any]:
    """The ``update_item`` arguments, past ``Key``, that record the last ping, with ``first_success_at`` once
    (Principle #50)."""
    sets = ["#last = :last"]
    names = {"#last": LAST_PING}
    values: Dict[str, Any] = {":last": dict(ping)}
    if first_success_at:
        sets.append("#first = if_not_exists(#first, :first)")
        names["#first"] = FIRST_SUCCESS_AT
        values[":first"] = first_success_at
    return {"UpdateExpression": "SET " + ", ".join(sets), "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values}


# ── The setting (ADR #143 §2–§4) ────────────────────────────────────────────


def parse_setting(value: Any) -> str:
    """``enable`` or ``disable``; anything else is refused."""
    if value not in (TelemetrySetting.ENABLE, TelemetrySetting.DISABLE):
        raise ValueError(f"the telemetry setting is {TelemetrySetting.ENABLE!r} or {TelemetrySetting.DISABLE!r}, "
                         f"not {value!r}")
    return str(value)


def setting_update(setting: str, *, now: datetime, installed_at: Optional[str] = None,
                   only_if_unset: bool = False) -> Dict[str, Any]:
    """The ``update_item`` arguments, past ``Key``, that write the setting; the last write wins.

    ``enable`` also writes, once each, a new installation id, ``installed_at`` and the
    first enable's time (Principle #50), so no later write changes them. ``installed_at``
    is the day the caller knows the platform was installed: ``polyris-up`` gives the
    stack's creation day, also with ``disable``; the console gives today, with ``enable``
    alone. ``only_if_unset`` writes only into a row that holds no setting yet: what
    ``polyris-up`` without ``--telemetry`` does. ``ReturnValues=ALL_OLD`` tells the caller
    whether this was the first enable (``first_enable``).
    """
    parse_setting(setting)
    sets = ["#s = :s"]
    names = {"#s": SETTING}
    values: Dict[str, Any] = {":s": setting}
    if setting == TelemetrySetting.ENABLE:
        if not installed_at:
            installed_at = _day(now)
        sets += ["#id = if_not_exists(#id, :id)", "#on = if_not_exists(#on, :on)"]
        names.update({"#id": INSTALLATION_ID, "#on": ENABLED_AT})
        values.update({":id": str(uuid.uuid4()), ":on": format_utc(now)})
    if installed_at:
        sets.append("#inst = if_not_exists(#inst, :inst)")
        names["#inst"] = INSTALLED_AT
        values[":inst"] = installed_at
    update: Dict[str, Any] = {"UpdateExpression": "SET " + ", ".join(sets), "ExpressionAttributeNames": names,
                              "ExpressionAttributeValues": values, "ReturnValues": "ALL_OLD"}
    if only_if_unset:
        update["ConditionExpression"] = "attribute_not_exists(#s)"
    return update


def first_enable(setting: str, old: Optional[Mapping[str, Any]]) -> bool:
    """Whether a write of ``setting`` over the row's ``old`` values was the platform's first enable."""
    return setting == TelemetrySetting.ENABLE and not (old or {}).get(ENABLED_AT)


def install_day(created: datetime) -> str:
    """``installed_at`` of a platform whose stack was created at ``created``."""
    return _day(created if created.tzinfo else created.replace(tzinfo=timezone.utc))


def notice(mark: Callable[[str], str] = lambda text: text) -> Tuple[str, ...]:
    """What ``polyris-up`` prints when it first turns telemetry on (ADR #143 §4): it asks nothing. ``mark`` sets off
    what the reader acts on, the command that turns it off and the link, as the rest of the output shows commands."""
    host = RECEIVER_URL.split("//", 1)[-1].rstrip("/")
    what = (f"Telemetry is on: starting in 24 hours, once a day, this platform sends an anonymous ping to the "
            f"Polyris maintainers ({host}): the version, the AWS region, counts of pipelines, tasks, schedules and "
            "runs, and features used. Never names, ARNs, account ids or your data.")
    return (
        *textwrap.wrap(what, width=NOTICE_WIDTH, break_on_hyphens=False),
        "Why: to learn how many platforms run and what to improve. See each ping in Settings → Telemetry.",
        f"Turn it off there, or with {mark('polyris-up --telemetry disable')} (or DO_NOT_TRACK=1).",
        f"What we collect: {mark(LINK)}",
    )
