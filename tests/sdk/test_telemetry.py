"""The daily telemetry ping: what it carries, when it is due, and how an answer is recorded (ADR #143)."""

import hashlib
import http.client
import io
import json
import re
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from polyris import __version__, telemetry
from polyris.constants import TelemetryOutcome, TelemetrySetting
from polyris.coordination import run_row
from polyris.coordination.times import format_utc

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
ROW = {telemetry.SETTING: TelemetrySetting.ENABLE, telemetry.INSTALLATION_ID: "3f2c1a4e-8b7d-4c6e-9a1f-2d3b4c5e6f70",
       telemetry.INSTALLED_AT: "2026-11-20", telemetry.ENABLED_AT: "2026-11-20T09:00:00.000Z"}
REPO = Path(__file__).resolve().parents[2]


def run(started: datetime, *, summary=None, step_failure=None, triggered_by="schedule", finished=None):
    item = {run_row.TABLE_KEY: f"_run_p-run-{format_utc(started)}", run_row.STARTED_AT: format_utc(started),
            run_row.TRIGGERED_BY: triggered_by}
    if summary is not None:
        item[run_row.SUMMARY] = summary
    if step_failure:
        item[run_row.STEP_FAILURE] = step_failure
    if finished:
        item[run_row.FINISHED_AT] = format_utc(finished)
    return item


def task(task_type="lambda", **fields):
    return {"task_id": f"t-{task_type}", "task_type": task_type, **fields}


# ── build ───────────────────────────────────────────────────────────────────


def test_a_ping_counts_pipelines_tasks_schedules_runs_and_features():
    pipelines = [
        telemetry.Pipeline(schedule="@daily", task_count=3,
                           tasks=(task("lambda"), task("glue", outlets=["s3://b/x"]), task("lambda"))),
        telemetry.Pipeline(schedule="cron(0 * * * ? *)", task_count=1, tasks=(task("sfn", wait_for=["ns/x"]),)),
        telemetry.Pipeline(asset_schedule=json.dumps({"operator": "AND", "assets": ["ns/x"]}), task_count=4),
        telemetry.Pipeline(schedule="rate(6 hours)", task_count=6),
        telemetry.Pipeline(task_count=2),
    ]
    runs = [run(NOW - timedelta(hours=13), summary={"success": 2}, finished=NOW - timedelta(hours=12, minutes=50)),
            run(NOW - timedelta(hours=14), summary={"failed": 1, "success": 1}),
            run(NOW - timedelta(hours=15), summary={"success": 1}, step_failure={"step": "s"}),
            run(NOW - timedelta(hours=16), summary={"stopped": 1}),
            run(NOW - timedelta(hours=17)),
            run(NOW - timedelta(hours=18), summary={"running": 1, "success": 1}, triggered_by="backfill"),
            # Not of the UTC day before the ping: today's, and the day before that.
            run(NOW - timedelta(hours=1), summary={"success": 1}, triggered_by="backfill"),
            run(NOW - timedelta(hours=37), summary={"success": 1}, triggered_by="backfill")]
    ping = telemetry.build(row=ROW, pipelines=pipelines, runs=runs, now=NOW, region="eu-central-1")
    assert list(ping) == list(telemetry.FIELDS)
    assert ping == {
        "schema_version": 1, "installation_id": ROW[telemetry.INSTALLATION_ID], "version": __version__,
        "aws_region": "eu-central-1", "installed_at": "2026-11-20", "first_success_at": "2026-12-09",
        "pipelines": 5, "tasks_per_pipeline": {"median": 3, "max": 6},
        "schedules": {"hourly": 1, "daily": 1, "weekly": 0, "monthly": 0, "event": 1, "manual": 1, "other": 1},
        "tasks_by_type": {"sfn": 1, "lambda": 2, "glue": 1, "ecs": 0, "athena": 0, "emr": 0, "batch": 0},
        "runs_24h": {"running": 2, "success": 1, "failed": 2, "aborted": 1},
        "features": {"assets": True, "wait_for": True, "push": True, "backfill": True},
    }
    assert sum(ping["schedules"].values()) == ping["pipelines"]


def test_a_platform_without_pipelines_or_runs_sends_zeros():
    ping = telemetry.build(row=None, pipelines=[], runs=[], now=NOW, region="us-east-1", version="1.5.0")
    assert ping["installation_id"] is None and ping["installed_at"] is None and ping["first_success_at"] is None
    assert ping["tasks_per_pipeline"] == {"median": 0, "max": 0}
    assert set(ping["features"].values()) == {False} and set(ping["runs_24h"].values()) == {0}


def test_an_even_number_of_pipelines_may_have_a_fractional_median():
    ping = telemetry.build(row=ROW, pipelines=[telemetry.Pipeline(task_count=n) for n in (1, 2)], runs=[], now=NOW,
                           region="us-east-1")
    assert ping["tasks_per_pipeline"] == {"median": 1.5, "max": 2}


def test_the_stored_first_success_wins_over_the_window():
    row = {**ROW, telemetry.FIRST_SUCCESS_AT: "2026-11-21"}
    runs = [run(NOW - timedelta(hours=1), summary={"success": 1})]
    assert telemetry.build(row=row, pipelines=[], runs=runs, now=NOW, region="x")["first_success_at"] == "2026-11-21"
    # Without a finish, the day of the start.
    assert telemetry.first_success(ROW, runs) == format_utc(NOW - timedelta(hours=1))[:10]


@pytest.mark.parametrize("schedule,asset_schedule,kind", [
    ("@hourly", "", "hourly"), ("@weekly", "", "weekly"), ("@monthly", "", "monthly"), ("  ", "", "manual"),
    ("", '{"assets": []}', "manual"), ("", "not json", "manual"), ("", '["a"]', "manual"),
    ("@daily", '{"assets": ["ns/a"]}', "event"), ("rate(6 hours)", "", "other"), ("@once", "", "manual"),
])
def test_each_pipeline_counts_under_one_schedule(schedule, asset_schedule, kind):
    assert telemetry.schedule_kind(telemetry.Pipeline(schedule=schedule, asset_schedule=asset_schedule)) == kind


def test_a_pipeline_is_read_from_its_registry_row():
    from decimal import Decimal

    item = {"pipeline_name": "orders", "schedule": "@daily", "asset_schedule": "{}", "task_count": Decimal(2)}
    assert telemetry.pipeline(item, [task()]) == telemetry.Pipeline("@daily", "{}", 2, (task(),))
    # Before 1.3 a row may name no count: its tasks count, or none.
    assert telemetry.pipeline({"pipeline_name": "old", "task_count": "?"}, [task(), task()]).task_count == 2
    assert telemetry.pipeline({"pipeline_name": "old"}, []).task_count == 0


@pytest.mark.parametrize("name,counted", [("orders", True), ("__global_settings__", False), ("", False)])
def test_the_registrys_internal_rows_are_no_pipelines(name, counted):
    assert telemetry.is_pipeline({"pipeline_name": name}) is counted


def test_the_ping_takes_every_task_type_the_sdk_knows():
    from typing import get_args

    from polyris.constants import TaskTypeLiteral

    ping = telemetry.build(row=ROW, pipelines=[], runs=[], now=NOW, region="x")
    assert tuple(ping["tasks_by_type"]) == get_args(TaskTypeLiteral)


def test_the_ping_is_what_the_receivers_schema_1_keeps():
    """The receiver (polyris-infra, lambdas/telemetry/src/schema.py) drops any other field, key or shape."""
    ping = telemetry.build(row=ROW, pipelines=[telemetry.Pipeline(task_count=3)], runs=[], now=NOW,
                           region="eu-central-1", version="1.5.0rc1")
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                        ping["installation_id"])
    assert re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", ping["installed_at"])
    assert set(ping["runs_24h"]) == {"running", "success", "failed", "aborted"}
    assert set(ping["features"]) == {"assets", "wait_for", "push", "backfill"}
    assert set(ping["schedules"]) == {"hourly", "daily", "weekly", "monthly", "event", "manual", "other"}
    assert all(re.fullmatch(r"[a-z][a-z0-9_]{0,23}", kind) for kind in ping["tasks_by_type"])
    assert len(telemetry.encode(ping)) < telemetry.MAX_BYTES


# ── encode, headers, send ───────────────────────────────────────────────────


def test_the_body_is_compact_json_with_its_hash_in_a_header():
    body = telemetry.encode({"schema_version": 1, "a": [1, 2]})
    assert body == b'{"schema_version":1,"a":[1,2]}'
    assert telemetry.headers(body) == {"Content-Type": "application/json",
                                       "x-amz-content-sha256": hashlib.sha256(body).hexdigest()}


def test_a_body_above_the_receivers_limit_is_refused():
    with pytest.raises(ValueError, match="above the receiver's 4096"):
        telemetry.encode({"x": "y" * telemetry.MAX_BYTES})


class _Response(io.BytesIO):
    def __init__(self, status: int, body: bytes):
        super().__init__(body)
        self.status = status


def test_a_ping_posts_its_body_and_headers_to_the_receiver(mocker):
    urlopen = mocker.patch("urllib.request.urlopen", return_value=_Response(202, b'{"result": "stored"}'))
    body = telemetry.encode({"schema_version": 1})
    assert telemetry.send(body) == telemetry.Answer(202, '{"result": "stored"}')
    request = urlopen.call_args.args[0]
    assert (request.full_url, request.get_method(), request.data) == (telemetry.RECEIVER_URL, "POST", body)
    assert request.get_header("X-amz-content-sha256") == hashlib.sha256(body).hexdigest()
    assert urlopen.call_args.kwargs == {"timeout": telemetry.TIMEOUT_SECONDS}


def test_an_error_status_is_an_answer(mocker):
    error = urllib.error.HTTPError(telemetry.RECEIVER_URL, 409, "Conflict", {}, io.BytesIO(b'{"result": "duplicate"}'))
    mocker.patch("urllib.request.urlopen", side_effect=error)
    assert telemetry.send(b"{}") == telemetry.Answer(409, '{"result": "duplicate"}')


class _BrokenBody(_Response):
    """An answer whose body is cut off or stalls after its status line."""

    def __init__(self, status: int, error: Exception):
        super().__init__(status, b"")
        self.error = error

    def read(self, *_: object) -> bytes:
        raise self.error


@pytest.mark.parametrize("error", [http.client.IncompleteRead(b"{"), TimeoutError("timed out")])
def test_a_body_that_cannot_be_read_keeps_the_answers_status(mocker, error):
    """The status alone decides the outcome; a body that breaks never reaches the sweeper as an error."""
    mocker.patch("urllib.request.urlopen", return_value=_BrokenBody(202, error))
    answer = telemetry.send(b"{}")
    assert answer.status == 202 and f"could not be read: {type(error).__name__}" in answer.text

    stalled = urllib.error.HTTPError(telemetry.RECEIVER_URL, 503, "Unavailable", {}, _BrokenBody(503, error))
    mocker.patch("urllib.request.urlopen", side_effect=stalled)
    answer = telemetry.send(b"{}")
    assert answer.status == 503 and f"could not be read: {type(error).__name__}" in answer.text


@pytest.mark.parametrize("error", [TimeoutError("timed out"), urllib.error.URLError("no route"),
                                   http.client.BadStatusLine("garbage"), http.client.LineTooLong("header line")])
def test_no_answer_is_an_answer_without_a_status(mocker, error):
    mocker.patch("urllib.request.urlopen", side_effect=error)
    answer = telemetry.send(b"{}")
    assert answer.status is None and type(error).__name__ in answer.text


@pytest.mark.parametrize("status,outcome", [
    (202, TelemetryOutcome.DELIVERED), (409, TelemetryOutcome.DELIVERED),
    (400, TelemetryOutcome.REFUSED), (403, TelemetryOutcome.REFUSED), (405, TelemetryOutcome.REFUSED),
    (413, TelemetryOutcome.REFUSED),
    (429, TelemetryOutcome.FAILED), (502, TelemetryOutcome.FAILED), (503, TelemetryOutcome.FAILED),
    (504, TelemetryOutcome.FAILED), (None, TelemetryOutcome.FAILED),
])
def test_each_answer_has_its_outcome(status, outcome):
    assert telemetry.outcome(status) == outcome


def test_the_last_ping_keeps_the_body_as_sent_and_the_answer_cut_short():
    record = telemetry.last_ping(body=b'{"a":1}', answer=telemetry.Answer(503, "x" * 900), now=NOW)
    assert record == {"sent_at": "2026-12-10T12:00:00.000Z", "status": 503, "answer": "x" * telemetry.ANSWER_MAX,
                      "outcome": "failed", "body": '{"a":1}'}
    assert telemetry.not_built(error="AccessDeniedException: no", now=NOW) == {
        "sent_at": "2026-12-10T12:00:00.000Z", "status": None, "answer": "Not sent: AccessDeniedException: no",
        "outcome": "failed", "body": ""}


def test_recording_a_ping_writes_the_first_success_once():
    assert telemetry.record_update({"a": 1}, first_success_at=None) == {
        "UpdateExpression": "SET #last = :last", "ExpressionAttributeNames": {"#last": "last_ping"},
        "ExpressionAttributeValues": {":last": {"a": 1}}}
    update = telemetry.record_update({"a": 1}, first_success_at="2026-12-10")
    assert update["UpdateExpression"] == "SET #last = :last, #first = if_not_exists(#first, :first)"
    assert update["ExpressionAttributeValues"][":first"] == "2026-12-10"


# ── due ─────────────────────────────────────────────────────────────────────


def _sent(at: datetime) -> dict:
    return {telemetry.LAST_PING: {telemetry.SENT_AT: format_utc(at)}}


@pytest.mark.parametrize("row", [
    None, {}, {**ROW, telemetry.SETTING: TelemetrySetting.DISABLE}, {**ROW, telemetry.SETTING: None},
    {k: v for k, v in ROW.items() if k != telemetry.INSTALLATION_ID},
    {k: v for k, v in ROW.items() if k != telemetry.ENABLED_AT},
])
def test_nothing_is_sent_without_an_enabled_setting_an_id_and_the_notices_time(row):
    assert telemetry.next_ping_at(row, NOW) is None and not telemetry.due(row, NOW)


@pytest.mark.parametrize("fields", [{telemetry.ENABLED_AT: "yesterday"}, {telemetry.LAST_PING: "sent"},
                                    {telemetry.LAST_PING: {telemetry.SENT_AT: "9999-99-99T00:00:00.000Z"}}])
def test_a_row_that_cannot_be_parsed_raises_a_row_error(fields):
    """Principle #51: its readers say so, and the sweeper's steps never meet it (``Sweeper.run``)."""
    with pytest.raises(telemetry.RowError):
        telemetry.next_ping_at({**ROW, **fields}, NOW)


def test_the_runs_a_ping_counts_are_those_of_the_utc_day_before_it():
    assert telemetry.runs_day(NOW) == "2026-12-09"
    assert telemetry.runs_day(datetime(2026, 12, 10, 0, 5, tzinfo=timezone.utc)) == "2026-12-09"


def test_a_daily_run_that_starts_at_midnight_is_counted_by_the_next_days_ping():
    """ADR #143 §8: pings go minutes after midnight, when a run of the default @daily schedule has just started. A
    window of the last 24 hours saw it running every day, and first_success_at stayed null (review of PR #69)."""
    midnight = datetime(2026, 12, 9, 0, 0, 2, tzinfo=timezone.utc)
    runs = [run(midnight, summary={"success": 3}, finished=midnight + timedelta(minutes=40)),
            run(midnight + timedelta(days=1))]                          # today's, still running
    ping = telemetry.build(row=ROW, pipelines=[], runs=runs, now=midnight + timedelta(days=1, minutes=5), region="x")
    assert ping["runs_24h"] == {"running": 0, "success": 1, "failed": 0, "aborted": 0}
    assert ping["first_success_at"] == "2026-12-09"


def test_the_first_ping_waits_24_hours_after_the_first_enable():
    row = {**ROW, telemetry.ENABLED_AT: format_utc(NOW - timedelta(hours=23))}
    assert telemetry.next_ping_at(row, NOW) == NOW + timedelta(hours=1) and not telemetry.due(row, NOW)
    assert telemetry.due(row, NOW + timedelta(hours=1))


def test_one_ping_a_utc_day_whatever_its_answer():
    assert telemetry.due(ROW, NOW)
    today = {**ROW, **_sent(NOW - timedelta(hours=11))}
    assert telemetry.next_ping_at(today, NOW) == datetime(2026, 12, 11, tzinfo=timezone.utc)
    assert not telemetry.due(today, NOW)
    assert telemetry.due({**ROW, **_sent(NOW - timedelta(hours=13))}, NOW)     # yesterday, 23:00


# ── the setting ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", ["on", "", None, "ENABLE", True])
def test_only_enable_or_disable_is_a_setting(value):
    with pytest.raises(ValueError, match="'enable' or 'disable'"):
        telemetry.parse_setting(value)


def test_enable_writes_the_id_install_day_and_notice_time_once(mocker):
    mocker.patch("uuid.uuid4", return_value="3f2c1a4e-8b7d-4c6e-9a1f-2d3b4c5e6f70")
    update = telemetry.setting_update(TelemetrySetting.ENABLE, now=NOW, installed_at="2026-01-05")
    assert update == {
        "UpdateExpression": "SET #s = :s, #id = if_not_exists(#id, :id), #on = if_not_exists(#on, :on), "
                            "#inst = if_not_exists(#inst, :inst)",
        "ExpressionAttributeNames": {"#s": "setting", "#id": "installation_id", "#on": "enabled_at",
                                     "#inst": "installed_at"},
        "ExpressionAttributeValues": {":s": "enable", ":id": "3f2c1a4e-8b7d-4c6e-9a1f-2d3b4c5e6f70",
                                      ":on": "2026-12-10T12:00:00.000Z", ":inst": "2026-01-05"},
        "ReturnValues": "ALL_OLD"}
    # The console, which knows no stack, writes today.
    assert telemetry.setting_update("enable", now=NOW)["ExpressionAttributeValues"][":inst"] == "2026-12-10"


def test_disable_writes_the_setting_and_only_the_install_day_it_is_given():
    assert telemetry.setting_update("disable", now=NOW)["UpdateExpression"] == "SET #s = :s"
    update = telemetry.setting_update("disable", now=NOW, installed_at="2026-01-05", only_if_unset=True)
    assert update["UpdateExpression"] == "SET #s = :s, #inst = if_not_exists(#inst, :inst)"
    assert update["ConditionExpression"] == "attribute_not_exists(#s)"


def test_a_setting_update_refuses_another_value():
    with pytest.raises(ValueError):
        telemetry.setting_update("off", now=NOW)


def test_the_first_enable_is_the_one_over_a_row_without_the_notices_time():
    assert telemetry.first_enable("enable", None) and telemetry.first_enable("enable", {"setting": "disable"})
    assert not telemetry.first_enable("enable", {telemetry.ENABLED_AT: "2026-01-01T00:00:00.000Z"})
    assert not telemetry.first_enable("disable", None)


def test_the_install_day_is_the_stacks_creation_day_in_utc():
    assert telemetry.install_day(datetime(2026, 1, 5, 23, 30, tzinfo=timezone(timedelta(hours=-2)))) == "2026-01-06"
    assert telemetry.install_day(datetime(2026, 1, 5, 23, 30)) == "2026-01-05"


def test_the_notice_says_what_where_why_how_to_turn_it_off_and_links_the_page():
    lines = telemetry.notice()
    assert len(lines) <= 7 and all(len(line) <= telemetry.NOTICE_WIDTH for line in lines)
    text = " ".join(lines)
    host = str(urllib.parse.urlparse(telemetry.RECEIVER_URL).hostname)     # where it goes: whatever the release sets
    for part in ("once a day", host, "Why:", "polyris-up --telemetry disable",
                 "DO_NOT_TRACK=1", "Settings → Telemetry", telemetry.LINK):
        assert part in text
    assert "`" not in text      # plain terminal text (polyris/CLAUDE.md, CLI color output)
    marked = " ".join(telemetry.notice(mark=lambda part: f"<{part}>"))
    assert "<polyris-up --telemetry disable>" in marked and f"<{telemetry.LINK}>" in marked
    assert marked.replace("<", "").replace(">", "") == text      # the mark adds nothing but itself


def test_the_bulk_backfill_state_machine_starts_its_runs_as_a_backfill():
    """features.backfill reads the run row's triggered_by, which Start_Run takes from the run's input (Principle #28)."""
    text = (REPO / "sam/sfn_templates/bulk_backfill/sfn.tpl.json").read_text()
    assert f'"triggered_by": "{telemetry.BACKFILL_TRIGGER}"' in text
