"""The sweeper (ADR #130 §8, ADR #137 §6, §7): lease, one full pass per due run, the move of the run row's due time,
lost-hint warnings, rows whose run row is missing, push retries, the catch-up and the self-check.

DynamoDB is moto with the tables of sam/template.yaml; Step Functions is the
FakeSfn of the test kit. The dispatcher runs for real, in-process, over runs
that Start_Run wrote.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest
from coordination_testkit import DATE, NOW, READINESS_1_3, RUN, TABLES, client_error, fact

import sweeper
from dispatcher import Dispatcher
from polyris.coordination import attention as att
from polyris.coordination import run_row, start_run, sweep, task_row
from polyris.coordination.times import format_utc
from failures import CoordinationTransient

RUN_KEY = run_row.key(RUN)
OTHER = "orders-run-2026-11-12-bbbb0002"
MACHINE = "arn:aws:states:us-east-1:123456789012:stateMachine:acme-dev-polyris-orders"
CHAIN = [{"task_id": "extract", "task_type": "sfn", "dependencies": [], "trigger_rule": "all_success"},
         {"task_id": "load", "task_type": "sfn", "dependencies": ["extract"], "trigger_rule": "all_success"}]


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW + timedelta(minutes=30))


MAPPING_UUID = "48529b7b-abda-4306-8550-8d3bbc1391c3"
DISPATCH_UUID = "7d0c1f52-2e5a-4bb1-9d5e-0b9f0e3c6a10"
MAPPING_CHANGED = datetime(2026, 11, 12, 5, 40, tzinfo=timezone.utc)


class FakeLambda:
    """The Lambda call of the self-check: each function's event source mappings, by name."""

    def __init__(self, state: Any = "Enabled", result: str = "OK", *, tasks: Any = "Enabled", tasks_result: str = "OK"):
        self.by_function = {"asset-fanout": (state, result, MAPPING_UUID), "reconcile": (tasks, tasks_result, DISPATCH_UUID)}

    def list_event_source_mappings(self, *, FunctionName: str) -> Dict[str, Any]:
        state, result, uuid = self.by_function[FunctionName]
        if state == "error":
            raise client_error("AccessDeniedException", "ListEventSourceMappings")
        mapping = {"State": state, "LastProcessingResult": result, "UUID": uuid, "LastModified": MAPPING_CHANGED}
        return {"EventSourceMappings": [] if state == "missing" else [mapping]}


@pytest.fixture
def make(ddb, sfn, clock, rows):
    dispatcher = Dispatcher(rows.client, sfn, resource=ddb, tokens_table=TABLES["TOKENS_TABLE"][1],
                            subscriptions_table=TABLES["SUBSCRIPTIONS_TABLE"][1], specs_table=TABLES["SPECS_TABLE"][1],
                            asset_events_table=TABLES["ASSET_EVENTS_TABLE"][1],
                            pipelines_table=TABLES["PIPELINES_TABLE"][1],
                            task_events_table=TABLES["TASK_EVENTS_TABLE"][1], run_task_arn="arn:run-task",
                            clock=clock, sleep=lambda _: None)

    def build(**kwargs: Any) -> sweeper.Sweeper:
        kwargs.setdefault("lambda_client", FakeLambda())
        kwargs.setdefault("fanout_function", "asset-fanout")
        kwargs.setdefault("dispatcher_function", "reconcile")
        return sweeper.Sweeper(dispatcher, owner="me", **kwargs)
    return build


@pytest.fixture
def run(rows, registry, sfn):
    """A 1.3 run of extract → load whose execution runs, as Start_Run wrote it: its run row due at once. With
    ``passed``, the pass its activation woke has run, and every run_task it started runs."""
    def start(execution: str = RUN, *, passed: bool = True) -> str:
        rows.start(CHAIN, execution=execution)
        registry.put_item(Item={"pipeline_name": "orders", "sfn_arn": MACHINE})
        sfn.executions[MACHINE.replace(":stateMachine:", ":execution:") + f":{execution}"] = "RUNNING"
        if passed:
            rows.dispatcher.full_pass(run_row.key(execution), source="stream", remaining_ms=lambda: 60_000)
            for started in sfn.started:
                sfn.executions[f"arn:run-task:{started['name']}"] = "RUNNING"
        return run_row.key(execution)
    return start


def _row(tokens, name: str) -> Dict[str, Any]:
    return tokens.get_item(Key={"execution_name": name}, ConsistentRead=True).get("Item")


def _key(task: str, execution: str = RUN) -> str:
    return task_row.key(task, DATE, execution)


def _set(tokens, name: str, **fields: Any) -> None:
    tokens.update_item(Key={"execution_name": name},
                       UpdateExpression="SET " + ", ".join(f"#f{i} = :v{i}" for i in range(len(fields))),
                       ExpressionAttributeNames={f"#f{i}": k for i, k in enumerate(fields)},
                       ExpressionAttributeValues={f":v{i}": v for i, v in enumerate(fields.values())})


def _warnings(tokens, kind: str) -> List[Dict[str, Any]]:
    return [i for i in tokens.scan()["Items"] if i["execution_name"].startswith(f"_notify_warn_{kind}_")]


# ── the lease ───────────────────────────────────────────────────────────


def test_a_run_without_the_lease_does_nothing(make, run, tokens, clock):
    tokens.put_item(Item={"execution_name": sweep.LEASE_KEY, "owner": "other",
                          "expires_at": format_utc(clock.now + timedelta(minutes=2))})
    run()

    assert make().run() == {"skipped": "lease held"}
    assert _row(tokens, RUN_KEY)[att.DUE] == format_utc(NOW)


def test_an_expired_lease_is_taken_and_released_after_the_run(make, tokens, clock):
    tokens.put_item(Item={"execution_name": sweep.LEASE_KEY, "owner": "crashed",
                          "expires_at": format_utc(clock.now - timedelta(seconds=1))})

    result = make().run()

    assert result["runs_checked"] == 0
    assert "Item" not in tokens.get_item(Key={"execution_name": sweep.LEASE_KEY})


def test_a_lease_taken_over_meanwhile_is_left_to_its_new_owner(make, tokens, clock, mocker):
    sweeper_run = make()
    real = sweeper_run.due_runs

    def steal(**kwargs: Any) -> Dict[str, Any]:
        tokens.put_item(Item={"execution_name": sweep.LEASE_KEY, "owner": "next", "expires_at": "x"})
        return real(**kwargs)

    mocker.patch.object(sweeper_run, "due_runs", side_effect=steal)
    sweeper_run.run()
    assert _row(tokens, sweep.LEASE_KEY)["owner"] == "next"


def test_the_lease_holder_takes_its_lease_again(make, clock):
    """botocore resends a put whose answer was lost; the resend must not fail its own condition."""
    sweeper_run = make()
    assert sweeper_run._take_lease(clock.now) and sweeper_run._take_lease(clock.now)


def test_a_lease_that_cannot_be_written_fails_the_run(make, mocker):
    sweeper_run = make()
    mocker.patch.object(sweeper_run.tasks, "put_item", side_effect=client_error("AccessDeniedException", "PutItem"))
    with pytest.raises(Exception, match="AccessDeniedException"):
        sweeper_run.run()          # a failed scheduled run is visible in its logs and the health check


# ── the runs that are due (ADR #137 §7) ─────────────────────────────────


def test_a_due_run_gets_one_full_pass_and_its_due_time_moves_by_the_backoff(make, run, tokens, sfn, clock):
    run()

    result = make().run()

    assert (result["runs_checked"], result["passes_failed"], result["lost_hint_runs"]) == (1, 0, 0)
    assert [s["input"]["task_name"] for s in sfn.started] == ["extract"]
    checked = _row(tokens, RUN_KEY)
    assert (checked[att.DUE], checked[run_row.CHECKS]) == (format_utc(clock.now + timedelta(minutes=10)), 1)
    clock.now += timedelta(minutes=10)
    make().run()
    assert _row(tokens, RUN_KEY)[att.DUE] == format_utc(clock.now + timedelta(minutes=20))   # the backoff goes on


def test_the_entries_of_one_run_make_one_pass(make, run, tokens, clock, sfn):
    """The run row and a task row of its run fall into one check (§6): extract's liveness check is due too."""
    run()
    assert make().run()["runs_checked"] == 1
    assert _row(tokens, _key("extract"))["checks"] == 1


def test_the_check_clears_left_at_and_finds_no_lost_hint_under_it(make, run, tokens, sfn, clock):
    run()
    make().run()
    _set(tokens, _key("extract"), status="success", finished_at=format_utc(NOW))
    _set(tokens, RUN_KEY, left_at=format_utc(NOW), **{att.DUE: format_utc(clock.now)})

    result = make().run()

    assert result["lost_hint_runs"] == 0 and _warnings(tokens, "sweeper") == []
    assert _row(tokens, _key("load"))["status"] == "deps_ready"
    assert run_row.LEFT_AT not in _row(tokens, RUN_KEY)


def test_a_rows_wait_ended_on_a_lost_hint_writes_one_warning_for_its_run(make, run, tokens, clock, lambda_env):
    run()
    make().run()
    _set(tokens, _key("extract"), status="success", finished_at=format_utc(clock.now - timedelta(minutes=20)))
    _set(tokens, RUN_KEY, **{att.DUE: format_utc(clock.now)})

    result = make().run()

    assert result["lost_hint_runs"] == 1
    [warning] = _warnings(tokens, "sweeper")
    assert warning["pipeline_execution"] == RUN and warning["pipeline_name"] == "orders"
    assert warning["error"].startswith("The periodic check found 1 task of this run that could have been decided "
                                       "earlier: load.")
    health = _row(tokens, sweep.HEALTH_KEY)
    assert health["lost_hint_runs"] == 1
    assert [f["title"] for f in sweep.engine_findings(health, clock.now)] == ["Runs missed their wake-ups"]


def test_a_finished_run_is_closed_and_the_move_does_not_make_it_due_again(make, run, tokens, sfn, clock):
    run()
    make().run()
    for task in ("extract", "load"):
        _set(tokens, _key(task), status="success", finished_at=format_utc(NOW))
    _set(tokens, RUN_KEY, **{att.DUE: format_utc(clock.now)})

    make().run()

    assert sfn.succeeded and att.DUE not in _row(tokens, RUN_KEY)


def test_a_move_after_a_write_that_raised_run_version_is_refused_and_puts_back_no_due_time(make, run, tokens, sfn,
                                                                                           clock):
    """The check's pass answers the run and carries out its pending request, and both raise run_version; the
    sweeper's move after it, made on the version it read before, is refused, so the closed run row stays closed
    (§3)."""
    run()
    make().run()
    for task in ("extract", "load"):
        _set(tokens, _key(task), status="success", finished_at=format_utc(NOW))
    due = format_utc(clock.now)
    _set(tokens, RUN_KEY, requests={run_row.POINTERS: {"by": "ops", "at": due}}, **{att.DUE: due})

    make().run()

    row = _row(tokens, RUN_KEY)
    assert sfn.succeeded and row[run_row.REQUESTS] == {} and att.DUE not in row


def test_a_failed_pass_moves_its_run_on_and_its_warning_replaces_itself(make, run, tokens, specs, clock):
    run()
    specs.delete_item(Key={"pk": _row(tokens, RUN_KEY)[run_row.SPEC_ID], "sk": "extract"})   # deleted by hand

    result = make().run()

    assert (result["runs_checked"], result["passes_failed"]) == (1, 1)
    assert _row(tokens, RUN_KEY)[att.DUE] == format_utc(clock.now + timedelta(minutes=10))
    clock.now += timedelta(minutes=10)
    make().run()
    [warning] = _warnings(tokens, "coordination")
    assert warning["execution_name"].endswith(f"{RUN_KEY}-pass") and "pass over the run failed" in warning["error"]
    assert _row(tokens, sweep.HEALTH_KEY)["failed_steps"] == []          # one broken run alone is not the engine


def test_a_broken_run_waits_for_its_backoff_not_every_sweep(make, run, tokens, specs, clock):
    """ADR #137 §7: a pass that failed for good leaves its run to its run row's backoff, though rows of it stay due
    (their checks would meet the same failure). Every sweep checked it first again, and two such runs in a quiet
    engine turned the System status red (the review of the branch, P-1). A check that passes clears the mark."""
    run()
    spec_key = {"pk": _row(tokens, RUN_KEY)[run_row.SPEC_ID], "sk": "extract"}
    saved = specs.get_item(Key=spec_key)["Item"]
    specs.delete_item(Key=spec_key)                                          # deleted by hand
    assert make().run()["passes_failed"] == 1

    failed = []
    for _ in range(3):                         # the run row is due again at +10 min, then at +30
        clock.now += timedelta(minutes=5)
        failed.append(make().run()["passes_failed"])
    assert failed == [0, 1, 0]
    assert run_row.CHECK_FAILED in _row(tokens, RUN_KEY)

    specs.put_item(Item=saved)
    clock.now += timedelta(minutes=15)
    assert make().run()["passes_failed"] == 0
    assert run_row.CHECK_FAILED not in _row(tokens, RUN_KEY)


def test_a_sweep_whose_passes_mostly_failed_reports_a_failed_step(make, run, tokens, specs, clock, lambda_env):
    for execution in (RUN, OTHER):
        run(execution)
    for item in specs.scan()["Items"]:
        if item["sk"] == "extract":
            specs.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})

    assert make().run()["healthy"] is False

    [failure] = _row(tokens, sweep.HEALTH_KEY)["failed_steps"]
    assert failure.startswith("due_runs: 2 of 2 passes over runs failed; the first: ")
    [finding] = sweep.engine_findings(_row(tokens, sweep.HEALTH_KEY), clock.now)
    assert finding["title"] == "The periodic re-check could not finish checking the runs that are due"


def test_a_pass_that_failed_transiently_counts_and_its_run_still_moves(make, run, tokens, clock, mocker):
    run()
    sweeper_run = make()
    mocker.patch.object(sweeper_run.dispatcher, "full_pass", side_effect=CoordinationTransient("throttled"))

    result = sweeper_run.run()

    assert result["passes_failed"] == 1 and _warnings(tokens, "coordination") == []
    assert _row(tokens, RUN_KEY)[att.DUE] == format_utc(clock.now + timedelta(minutes=10))


def test_a_run_row_that_cannot_be_read_counts_as_a_failed_pass(make, run, tokens, mocker):
    run()
    sweeper_run = make()
    mocker.patch.object(sweeper_run.tasks, "get_item", side_effect=client_error("InternalServerError", "GetItem"))
    assert sweeper_run.due_runs(deadline=1e9)["passes_failed"] == 1


def test_the_engine_stops_a_run_whose_execution_ended_before_its_answer(make, run, sfn, tokens):
    run()
    sfn.executions[MACHINE.replace(":stateMachine:", ":execution:") + f":{RUN}"] = "ABORTED"

    make().run()

    stopped = _row(tokens, RUN_KEY)
    assert stopped["stop"]["by"] == "the engine" and "ended ABORTED" in stopped["stop"]["reason"]
    assert {_row(tokens, _key(t))["status"] for t in ("extract", "load")} == {"stopped"}
    assert sfn.failed and att.DUE not in stopped


def test_the_engine_stops_a_run_still_creating_after_start_runs_retry_window(make, run, sfn, tokens, clock):
    run(passed=False)
    _set(tokens, RUN_KEY, status="creating")
    clock.now = NOW + start_run.retry_window()             # Start_Run wrote the run row at NOW

    make().run()

    assert _row(tokens, RUN_KEY)["stop"]["reason"].startswith("Start_Run did not make the run active")
    assert sfn.started == [] and sfn.failed


def test_rows_of_a_run_whose_run_row_is_missing_are_stopped_with_the_cause(make, tokens, clock):
    """Rows whose run row is missing: each due one is stopped with the cause (invariant 11)."""
    for task in ("extract", "load"):
        name = f"{task}-{DATE}{RUN[-20:]}"
        tokens.put_item(Item={"execution_name": name, "task_name": task, "status": "waiting", "generation": 1,
                              "readiness": READINESS_1_3, "pipeline_execution": RUN, att.KEY: att.attention(att.WAITING, name),
                              att.DUE: format_utc(clock.now - timedelta(minutes=1))})

    result = make().run()

    assert (result["runs_checked"], result["orphans_stopped"]) == (1, 2)
    stopped = [i for i in tokens.scan()["Items"] if i.get("task_name") in ("extract", "load")]
    assert {(i["status"], i["error"]) for i in stopped} == {("stopped", "its run row is missing")}


def test_a_further_orphan_that_cannot_be_stopped_stays_due(make, tokens, clock, mocker):
    names = [f"{task}-{DATE}{RUN[-20:]}" for task in ("extract", "load")]
    for task, name in zip(("extract", "load"), names):
        tokens.put_item(Item={"execution_name": name, "task_name": task, "status": "waiting", "generation": 1,
                              "readiness": READINESS_1_3, "pipeline_execution": RUN, att.KEY: att.attention(att.WAITING, name),
                              att.DUE: format_utc(clock.now - timedelta(minutes=1))})
    sweeper_run = make()
    _index_lags(sweeper_run.dispatcher.client, shows=names[:1])
    real = sweeper_run.dispatcher.stop_orphans
    calls: List[int] = []

    def flaky(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        calls.append(1)
        if len(calls) > 1:
            raise CoordinationTransient("throttled")
        return real(*args, **kwargs)

    mocker.patch.object(sweeper_run.dispatcher, "stop_orphans", side_effect=flaky)
    assert sweeper_run.due_runs(deadline=1e9)["orphans_stopped"] == 1


def _index_lags(client: Any, *, shows: List[str]) -> None:
    """The index of a run's rows is read eventually (task_row.RUN_ROWS_INDEX): its query answers with `shows` only,
    at the boto3 boundary, as an index that has not caught up yet."""
    from polyris.coordination import task_row

    def remember(params: Dict[str, Any], context: Dict[str, Any], **_: Any) -> None:
        context["index"] = params.get("IndexName")

    def lag(parsed: Dict[str, Any], context: Dict[str, Any], **_: Any) -> None:
        if context.get("index") == task_row.RUN_ROWS_INDEX:
            parsed["Items"] = [i for i in parsed.get("Items", []) if i[task_row.TABLE_KEY]["S"] in shows]

    client.meta.events.register("before-parameter-build.dynamodb.Query", remember)
    client.meta.events.register("after-call.dynamodb.Query", lag)


def test_an_entry_that_names_no_run_is_skipped(make, tokens, clock):
    tokens.put_item(Item={"execution_name": "stray", "status": "waiting", att.KEY: att.attention(att.WAITING, "stray"),
                          att.DUE: format_utc(clock.now - timedelta(minutes=1))})
    assert make().run()["runs_checked"] == 0


def test_the_budget_stops_the_checks_and_leaves_the_rest_due(make, run, tokens, sfn):
    run(passed=False)
    ticks = iter([0.0, 10_000.0])

    result = make(monotonic=lambda: next(ticks, 10_000.0)).run()

    assert result["budget_reached"] and result["runs_checked"] == 0 and sfn.started == []
    assert _row(tokens, RUN_KEY)[att.DUE] == format_utc(NOW)


def test_every_page_of_due_entries_is_read(make, run, tokens, mocker):
    run()
    run(OTHER)
    sweeper_run = make()
    real = sweeper_run.tasks.query
    mocker.patch.object(sweeper_run.tasks, "query", side_effect=lambda **kw: real(**kw, Limit=1)
                        if "Limit" not in kw and "Select" not in kw else real(**kw))
    assert sweeper_run.due_runs(deadline=1e9)["runs_checked"] == 2


def test_a_move_that_fails_leaves_the_run_due_for_the_next_sweep(make, run, tokens, mocker):
    run()
    sweeper_run = make()
    real = sweeper_run.dispatcher.client.update_item

    def update(**kwargs: Any) -> Dict[str, Any]:
        if "#checks" in kwargs.get("ExpressionAttributeNames", {}):
            raise client_error("InternalServerError", "UpdateItem")
        return real(**kwargs)

    mocker.patch.object(sweeper_run.dispatcher.client, "update_item", side_effect=update)
    sweeper_run.due_runs(deadline=1e9)
    assert _row(tokens, RUN_KEY)[att.DUE] == format_utc(NOW)


def test_a_lost_hint_warning_that_cannot_be_written_is_logged(make, run, tokens, clock, mocker):
    run()
    make().run()
    _set(tokens, _key("extract"), status="success", finished_at=format_utc(clock.now - timedelta(minutes=20)))
    _set(tokens, RUN_KEY, **{att.DUE: format_utc(clock.now)})
    sweeper_run = make()
    real = sweeper_run.tasks.put_item
    mocker.patch.object(sweeper_run.tasks, "put_item", side_effect=lambda **kw: (
        (_ for _ in ()).throw(client_error("InternalServerError", "PutItem"))
        if kw["Item"]["execution_name"].startswith("_notify_warn_") else real(**kw)))
    assert sweeper_run.run()["lost_hint_runs"] == 1


# ── push retries ────────────────────────────────────────────────────────

PUSHED_ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:pushed"
RUN_NAME = "pushed-2026-11-12-and-0a1b2c3d"


def _retry_row(tokens, clock, *, failed_hours_ago: float = 1, attempts: int = 0) -> str:
    from polyris.coordination.records import push_retry_item

    item = push_retry_item(run_name=RUN_NAME, consumer="pushed", sfn_arn=PUSHED_ARN,
                           run_input='{"triggered_by": "asset"}', error="ThrottlingException",
                           now=clock.now - timedelta(hours=failed_hours_ago))
    item[att.DUE] = format_utc(clock.now - timedelta(minutes=1))
    item["attempts"] = attempts
    tokens.put_item(Item=item)
    return item["execution_name"]


def test_a_due_push_retry_starts_the_run_and_drops_its_row(make, tokens, sfn, clock):
    row = _retry_row(tokens, clock)

    result = make().run()

    assert (result["push_retried"], result["push_started"]) == (1, 1)
    assert sfn.started == [{"arn": PUSHED_ARN, "name": RUN_NAME, "input": {"triggered_by": "asset"}}]
    assert "Item" not in tokens.get_item(Key={"execution_name": row})


@pytest.mark.parametrize("broken", [{"run_name": None}, {"first_failed_at": "yesterday"}, {"sfn_arn": None},
                                    {"attempts": "many"}])
def test_an_unreadable_retry_row_is_dropped_with_a_warning_and_the_rest_go_on(make, tokens, sfn, clock, broken):
    """Principle #51: it was read first on every run, and its KeyError stopped every retry behind it."""
    from polyris.coordination.records import push_retry_item

    bad = push_retry_item(run_name="pushed-2026-11-11-and-00000000", consumer="pushed", sfn_arn=PUSHED_ARN,
                          run_input="{}", error="ThrottlingException", now=clock.now - timedelta(hours=1))
    bad[att.DUE] = format_utc(clock.now - timedelta(minutes=5))          # due before the good one
    for field, value in broken.items():
        if value is None:
            del bad[field]
        else:
            bad[field] = value
    tokens.put_item(Item=bad)
    good = _retry_row(tokens, clock)

    result = make().run()

    assert (result["push_retried"], result["push_started"], result["push_given_up"]) == (2, 1, 1)
    assert [s["name"] for s in sfn.started] == [RUN_NAME]
    assert "Item" not in tokens.get_item(Key={"execution_name": bad["execution_name"]})
    assert "Item" not in tokens.get_item(Key={"execution_name": good})
    [warning] = _warnings(tokens, "push")
    assert "cannot be read" in warning["error"]


def test_a_run_started_meanwhile_counts_as_started(make, tokens, sfn, clock):
    row = _retry_row(tokens, clock)
    sfn.started.append({"arn": PUSHED_ARN, "name": RUN_NAME, "input": {}})

    assert make().run()["push_started"] == 1
    assert "Item" not in tokens.get_item(Key={"execution_name": row})


def test_a_transient_start_failure_backs_off(make, tokens, sfn, clock):
    row = _retry_row(tokens, clock, attempts=2)
    sfn.errors["start_execution"] = client_error("ThrottlingException", "StartExecution")

    make().run()

    retry = _row(tokens, row)
    assert (retry["attempts"], retry[att.DUE]) == (3, format_utc(clock.now + timedelta(minutes=40)))
    assert "ThrottlingException" in retry["error"]


def test_a_permanent_start_failure_becomes_a_warning(make, tokens, sfn, clock):
    row = _retry_row(tokens, clock)
    sfn.errors["start_execution"] = client_error("StateMachineDoesNotExist", "StartExecution")

    make().run()

    assert "Item" not in tokens.get_item(Key={"execution_name": row})
    [warning] = _warnings(tokens, "push")
    assert warning["pipeline_name"] == "pushed" and "StateMachineDoesNotExist" in warning["error"]


def test_after_24_hours_the_sweeper_gives_up_with_a_warning(make, tokens, sfn, clock):
    row = _retry_row(tokens, clock, failed_hours_ago=24)

    assert make().run()["push_given_up"] == 1
    assert sfn.started == [] and "Item" not in tokens.get_item(Key={"execution_name": row})
    [warning] = _warnings(tokens, "push")
    assert "gave up" in warning["error"] and "ThrottlingException" in warning["error"]


def test_failed_retry_bookkeeping_leaves_the_row_for_the_next_run(make, tokens, sfn, clock, mocker):
    row = _retry_row(tokens, clock)
    sweeper_run = make()
    real_update, real_delete = sweeper_run.tasks.update_item, sweeper_run.tasks.delete_item
    sfn.errors["start_execution"] = client_error("ThrottlingException", "StartExecution")
    mocker.patch.object(sweeper_run.tasks, "update_item", side_effect=lambda **kw: (
        real_update(**kw) if kw["Key"]["execution_name"] == "_engine_health"
        else (_ for _ in ()).throw(client_error("InternalServerError", "UpdateItem"))))
    sweeper_run.run()
    assert _row(tokens, row)["attempts"] == 0                     # unchanged, still due

    del sfn.errors["start_execution"]
    mocker.patch.object(sweeper_run.tasks, "delete_item", side_effect=lambda **kw: (
        real_delete(**kw) if kw["Key"]["execution_name"] == sweep.LEASE_KEY
        else (_ for _ in ()).throw(client_error("InternalServerError", "DeleteItem"))))
    sweeper_run.run()
    assert _row(tokens, row)["run_name"] == RUN_NAME               # started, but the row stays to be dropped later


def test_a_retry_row_dropped_meanwhile_is_skipped(make, tokens, sfn, clock, mocker):
    row = _retry_row(tokens, clock)
    sweeper_run = make()
    mocker.patch.object(sweeper_run.tasks, "get_item", return_value={})

    assert sweeper_run.push_retries(deadline=float("inf"))["push_retried"] == 0
    assert sfn.started == [] and _row(tokens, row)


def test_a_push_warning_that_cannot_be_written_still_drops_the_row(make, tokens, sfn, clock, mocker):
    row = _retry_row(tokens, clock, failed_hours_ago=24)
    sweeper_run = make()
    real = sweeper_run.tasks.put_item
    mocker.patch.object(sweeper_run.tasks, "put_item", side_effect=lambda **kw: (
        (_ for _ in ()).throw(client_error("AccessDeniedException", "PutItem"))
        if kw["Item"]["execution_name"].startswith("_notify_warn_") else real(**kw)))

    assert sweeper_run.run()["push_given_up"] == 1
    assert "Item" not in tokens.get_item(Key={"execution_name": row})


def test_the_budget_stops_push_retries_too(make, tokens, sfn, clock):
    _retry_row(tokens, clock)
    ticks = iter([0.0, 10_000.0])

    result = make(monotonic=lambda: next(ticks, 10_000.0)).run()

    assert result["push_retried"] == 0 and sfn.started == []


# ── the catch-up ────────────────────────────────────────────────────────


@pytest.fixture
def pushed(consumers, registry):
    import json

    registry.put_item(Item={"pipeline_name": "pushed", "asset_schedule": json.dumps({"operator": "AND", "assets": ["ns/a"]})})
    consumers.put_item(Item={"asset_name": "ns/a", "pipeline_name": "pushed", "sfn_arn": PUSHED_ARN})


def test_the_catch_up_starts_a_run_whose_stream_record_was_lost(make, tokens, asset_events, pushed, sfn, clock):
    asset_events.put_item(Item=fact("ns/a", "2026-11-12", event_time="2026-11-12T05:00:00.000Z"))

    result = make().run()

    assert (result["catch_up"], result["facts_replayed"]) == ("done", 1)
    [started] = sfn.started
    assert started["name"].startswith("pushed-2026-11-12-and-")
    assert _row(tokens, sweep.HEALTH_KEY)["catchup_at"] == format_utc(clock.now)


def test_the_catch_up_skips_an_unreadable_fact_without_a_warning_per_consumer(make, tokens, asset_events, pushed,
                                                                             sfn):
    """The stream reported it once when it was recorded; the hourly replay must not repeat that per consumer."""
    asset_events.put_item(Item={**fact("ns/a", "2026-11-12", event_time="2026-11-12T05:00:00.000Z"),
                                "partition_date": "20261112"})
    asset_events.put_item(Item=fact("ns/a", "2026-11-12", event_time="2026-11-12T05:10:00.000Z"))

    result = make().run()

    assert result["catch_up"] == "done"
    assert len(sfn.started) == 1                    # the readable fact's run; the other starts nothing
    assert not [i for i in tokens.scan()["Items"] if i["execution_name"].startswith("_notify_warn_")]


def test_the_catch_up_runs_hourly_and_never_starts_a_run_twice(make, tokens, asset_events, pushed, sfn, clock):
    asset_events.put_item(Item=fact("ns/a", "2026-11-12", event_time="2026-11-12T05:00:00.000Z"))
    make().run()
    clock.now += timedelta(minutes=30)
    assert make().run()["catch_up"] == "not due"
    clock.now += timedelta(minutes=30)
    assert make().run()["catch_up"] == "done"
    assert len(sfn.started) == 1


def test_the_catch_up_replays_only_the_facts_of_the_last_48_hours(make, asset_events, pushed, sfn, clock):
    asset_events.put_item(Item=fact("ns/a", "2026-11-09", event_time="2026-11-09T05:00:00.000Z"))

    assert make().run()["facts_replayed"] == 0
    assert sfn.started == []


def test_a_catch_up_cut_short_by_the_budget_goes_on_from_its_cursor(make, tokens, consumers, asset_events,
                                                                     pushed, sfn, clock):
    consumers.put_item(Item={"asset_name": "ns/b", "pipeline_name": "other", "sfn_arn": PUSHED_ARN})
    ticks = iter([0.0, 0.0, 10_000.0])          # the run's deadline, ns/a, then ns/b past it

    first = make(monotonic=lambda: next(ticks, 10_000.0)).run()

    assert first["catch_up"] == "partial"
    assert _row(tokens, sweep.HEALTH_KEY)["catchup_cursor"] == "ns/a"
    assert make().run()["catch_up"] == "done"                     # a cursor makes it due at once
    assert "catchup_cursor" not in _row(tokens, sweep.HEALTH_KEY)


def test_a_catch_up_cut_short_inside_one_asset_goes_on_after_its_last_replayed_fact(
        make, tokens, asset_events, pushed, sfn, clock, registry):
    """An asset with more facts than one run can replay still finishes, over several runs."""
    import json

    registry.put_item(Item={"pipeline_name": "pushed", "asset_schedule": json.dumps({"operator": "OR", "assets": ["ns/a"]})})
    times = [f"2026-11-12T0{h}:00:00.000Z" for h in (3, 4, 5)]
    for event_time in times:
        asset_events.put_item(Item=fact("ns/a", "2026-11-12", event_time=event_time))
    ticks = iter([0.0, 0.0, 0.0, 0.0, 10_000.0])     # the run's deadline, the asset, two facts, the third past it

    first = make(monotonic=lambda: next(ticks, 10_000.0)).run()

    assert (first["catch_up"], first["facts_replayed"]) == ("partial", 2)
    assert _row(tokens, sweep.HEALTH_KEY)["catchup_within"] == {"asset": "ns/a", "after": times[1]}
    second = make().run()
    assert (second["catch_up"], second["facts_replayed"]) == ("done", 1)
    assert "catchup_within" not in _row(tokens, sweep.HEALTH_KEY)
    assert len(sfn.started) == 3                    # one OR run per fact, none twice


def test_failed_catch_up_bookkeeping_only_means_starting_over(make, tokens, pushed, mocker):
    sweeper_run = make()
    mocker.patch.object(sweeper_run.tasks, "update_item", side_effect=client_error("InternalServerError", "UpdateItem"))

    assert sweeper_run.run()["catch_up"] == "done"
    assert _row(tokens, sweep.HEALTH_KEY) is None


def test_every_page_of_subscriptions_and_facts_is_read(make, consumers, asset_events, pushed, sfn, mocker):
    asset_events.put_item(Item=fact("ns/a", "2026-11-12", event_time="2026-11-12T05:00:00.000Z"))
    asset_events.put_item(Item=fact("ns/a", "2026-11-12", event_time="2026-11-12T05:30:00.000Z"))
    consumers.put_item(Item={"asset_name": "ns/z", "pipeline_name": "other", "sfn_arn": PUSHED_ARN})
    sweeper_run = make()
    scan, query = sweeper_run.consumers.scan, sweeper_run.facts.query
    mocker.patch.object(sweeper_run.consumers, "scan", side_effect=lambda **kw: scan(**kw, Limit=1))
    mocker.patch.object(sweeper_run.facts, "query", side_effect=lambda **kw: query(**kw, Limit=1))

    assert sweeper_run.run()["facts_replayed"] == 2


# ── the self-check ──────────────────────────────────────────────────────


@pytest.fixture
def lambda_env(monkeypatch):
    """What the Lambda runtime sets for the sweeper: its own name and its region."""
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "acme-dev-polyris-sweeper")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")


def test_the_self_check_reports_what_the_console_reads(make, tokens, clock, lambda_env):
    from polyris.coordination.records import push_retry_item

    tokens.put_item(Item=push_retry_item(run_name="r", consumer="c", sfn_arn="arn", run_input="{}",
                                         error="x", now=clock.now))

    assert make().run()["healthy"] is True

    health = _row(tokens, sweep.HEALTH_KEY)
    assert (health["checked_at"], health["fanout_mapping"], health["stream"]) == (format_utc(clock.now), "Enabled", "ENABLED")
    assert (health["dispatch_mapping"], health["dispatch_result"], health["tasks_stream"]) == ("Enabled", "OK", "ENABLED")
    assert (health["fanout_result"], health["failed_steps"], health["lost_hint_runs"]) == ("OK", [], 0)
    assert (health["oldest_overdue"], health["push_retry_backlog"]) == ("", 1)
    assert sweep.engine_findings(health, clock.now) == []
    # The names the console's findings put in their text and commands, and when AWS last changed each mapping:
    # a string, because DynamoDB rejects a datetime and with it the whole health row.
    assert (health["fanout_mapping_uuid"], health["fanout_mapping_changed_at"]) == (MAPPING_UUID, format_utc(MAPPING_CHANGED))
    assert (health["dispatch_mapping_uuid"], health["dispatch_mapping_changed_at"]) == (DISPATCH_UUID,
                                                                                         format_utc(MAPPING_CHANGED))
    assert (health["fanout_function"], health["events_table"]) == ("asset-fanout", TABLES["ASSET_EVENTS_TABLE"][1])
    assert (health["dispatcher_function"], health["tasks_table"]) == ("reconcile", TABLES["TOKENS_TABLE"][1])
    assert (health["sweeper_function"], health["region"]) == ("acme-dev-polyris-sweeper", "eu-west-1")


def test_an_unhealthy_engine_logs_the_titles_of_its_findings(make, tokens, clock, lambda_env, capsys):
    import json

    assert make(lambda_client=FakeLambda(result="PROBLEM: Function call failed")).run()["healthy"] is False

    [finding] = sweep.engine_findings(_row(tokens, sweep.HEALTH_KEY), clock.now)
    assert (finding["title"], finding["resource"]) == (
        "Asset event delivery is failing",
        "The last call of the stream mapping of asset-fanout failed: PROBLEM: Function call failed.")
    assert finding["command"] == "aws logs tail /aws/lambda/asset-fanout --region eu-west-1 --since 1h"
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    [logged] = [line for line in lines if line["msg"] == "the coordination engine is unhealthy"]
    assert (logged["level"], logged["findings"]) == ("ERROR", ["Asset event delivery is failing"])


def test_every_step_of_a_run_is_a_method():
    assert all(callable(getattr(sweeper.Sweeper, step, None)) for step in sweep.STEPS)


def test_a_failing_step_skips_neither_the_others_nor_the_self_check(make, tokens, clock, mocker):
    """Principle #38: the failure reaches the console's findings, and the next run tries the step again."""
    sweeper_run = make()
    mocker.patch.object(sweeper_run, "due_runs", side_effect=client_error("ThrottlingException", "Query"))
    catch_up = mocker.spy(sweeper_run, "catch_up")

    result = sweeper_run.run()

    assert catch_up.call_count == 1 and result["healthy"] is False
    health = _row(tokens, sweep.HEALTH_KEY)
    assert health["checked_at"] == format_utc(clock.now)
    assert [s.split(": ")[0] for s in health["failed_steps"]] == ["due_runs"]
    [finding] = sweep.engine_findings(health, clock.now)
    assert finding["title"] == "The periodic re-check could not finish checking the runs that are due"
    assert finding["resource"].startswith("ClientError:") and "ThrottlingException" in finding["resource"]
    assert "Item" not in tokens.get_item(Key={"execution_name": sweep.LEASE_KEY})     # released


@pytest.mark.parametrize("kind", [att.WAITING, att.DECISION])
def test_an_overdue_entry_is_reported(make, tokens, clock, mocker, kind):
    sweeper_run = make()
    mocker.patch.object(sweeper_run, "due_runs", return_value={})            # a run that never got to it
    name = f"load-{DATE}{RUN[-20:]}"
    tokens.put_item(Item={"execution_name": name, att.KEY: att.attention(kind, name),
                          att.DUE: format_utc(clock.now - timedelta(minutes=50))})

    assert sweeper_run.run()["healthy"] is False
    assert _row(tokens, sweep.HEALTH_KEY)["oldest_overdue"] == format_utc(clock.now - timedelta(minutes=50))


@pytest.mark.parametrize("state,shown,title", [
    ("Disabled", "Disabled", "Asset event delivery is off"),
    ("missing", "missing", "Asset event delivery is not set up"),
    ("error", "unknown (AccessDeniedException)", "Asset event delivery could not be checked"),
    (None, "unknown (no State)", "Asset event delivery could not be checked"),     # a listing without a State
])
def test_a_mapping_that_does_not_deliver_facts_is_reported(make, tokens, clock, state, shown, title):
    """The state the sweeper writes is the one the findings tell apart."""
    assert make(lambda_client=FakeLambda(state)).run()["healthy"] is False
    health = _row(tokens, sweep.HEALTH_KEY)
    assert health["fanout_mapping"] == shown
    assert [f["title"] for f in sweep.engine_findings(health, clock.now)] == [title]


@pytest.mark.parametrize("state,result,title", [
    ("Disabled", "OK", "Task delivery is off"),
    ("missing", "OK", "Task delivery is not set up"),
    ("error", "OK", "Task delivery could not be checked"),
    ("Enabled", "PROBLEM: Function call failed", "Task delivery is failing"),
])
def test_a_mapping_that_does_not_deliver_task_changes_is_reported(make, tokens, clock, state, result, title):
    """ADR #137 §6: the tasks table's stream mapping, as the asset-events one."""
    assert make(lambda_client=FakeLambda(tasks=state, tasks_result=result)).run()["healthy"] is False
    assert [f["title"] for f in sweep.engine_findings(_row(tokens, sweep.HEALTH_KEY), clock.now)] == [title]


@pytest.mark.parametrize("table,field,title", [
    ("ASSET_EVENTS_TABLE", "stream", "Asset event recording could not be checked"),
    ("TOKENS_TABLE", "tasks_stream", "Task changes could not be checked"),
])
def test_a_stream_that_cannot_be_read_is_reported(make, tokens, clock, mocker, table, field, title):
    sweeper_run = make()
    real = sweeper_run.dispatcher.client.describe_table
    mocker.patch.object(sweeper_run.dispatcher.client, "describe_table", side_effect=lambda **kw: (
        (_ for _ in ()).throw(client_error("AccessDeniedException", "DescribeTable"))
        if kw["TableName"] == TABLES[table][1] else real(**kw)))
    assert sweeper_run.run()["healthy"] is False
    health = _row(tokens, sweep.HEALTH_KEY)
    assert health[field] == "unknown (AccessDeniedException)"
    assert [f["title"] for f in sweep.engine_findings(health, clock.now)] == [title]


def test_a_disabled_stream_is_reported(make, tokens, clock, mocker):
    sweeper_run = make()
    mocker.patch.object(sweeper_run.dispatcher.client, "describe_table",
                        return_value={"Table": {"StreamSpecification": {"StreamEnabled": False}}})
    sweeper_run.run()
    health = _row(tokens, sweep.HEALTH_KEY)
    assert (health["stream"], health["tasks_stream"]) == ("DISABLED", "DISABLED")
    assert [f["title"] for f in sweep.engine_findings(health, clock.now)] == [
        "Asset events are not recorded for delivery", "Task changes are not recorded for delivery"]


def test_a_health_row_that_cannot_be_written_does_not_fail_the_run(make, tokens, mocker):
    sweeper_run = make()
    real = sweeper_run.tasks.update_item
    mocker.patch.object(sweeper_run.tasks, "update_item", side_effect=lambda **kw: (
        (_ for _ in ()).throw(client_error("InternalServerError", "UpdateItem"))
        if kw["Key"]["execution_name"] == sweep.HEALTH_KEY else real(**kw)))

    assert "healthy" in sweeper_run.run()


def test_a_self_check_reading_that_fails_is_reported_and_the_row_still_written(make, tokens, clock, mocker):
    sweeper_run = make()
    real = sweeper_run.tasks.query

    def query(**kwargs: Any) -> Dict[str, Any]:
        if kwargs.get("Limit") == 1:                          # the oldest overdue row
            raise client_error("ProvisionedThroughputExceededException", "Query")
        return real(**kwargs)

    mocker.patch.object(sweeper_run.tasks, "query", side_effect=query)

    assert sweeper_run.run()["healthy"] is False
    [failure] = _row(tokens, sweep.HEALTH_KEY)["failed_steps"]
    assert failure.startswith("self_check: the oldest overdue task could not be read: ClientError")
    [finding] = sweep.engine_findings(_row(tokens, sweep.HEALTH_KEY), clock.now)
    assert finding["title"] == "The periodic re-check could not finish its self-check"
    assert finding["resource"].startswith("the oldest overdue task could not be read: ClientError")


def test_every_page_of_the_retry_backlog_is_counted(make, tokens, clock, mocker):
    from polyris.coordination.records import push_retry_item

    for i in range(3):
        item = push_retry_item(run_name=f"r{i}", consumer="c", sfn_arn="arn", run_input="{}", error="x", now=clock.now)
        item[att.KEY] = "retry#0"
        tokens.put_item(Item=item)
    sweeper_run = make()
    real = sweeper_run.tasks.query
    mocker.patch.object(sweeper_run.tasks, "query", side_effect=lambda **kw: real(**kw, Limit=1)
                        if kw.get("Select") == "COUNT" else real(**kw))
    assert sweeper_run._backlog() == 3


# ── the handler ─────────────────────────────────────────────────────────


def test_the_lambda_client_is_created_once(monkeypatch):
    import env

    monkeypatch.setattr(env, "_lambda", None)
    assert env.lambda_() is env.lambda_()


def test_the_handler_runs_a_sweeper_over_the_environments_dispatcher(make, mocker, monkeypatch, rows):
    import dispatcher as dispatching

    sweep_run = mocker.patch.object(sweeper.Sweeper, "run", return_value={"runs_checked": 0})
    monkeypatch.setattr(dispatching, "_DISPATCHER", rows.dispatcher)

    class Context:
        aws_request_id = "request-1"

    assert sweeper.handler({}, Context()) == {"runs_checked": 0}
    sweep_run.assert_called_once()


# ── telemetry (ADR #143) ────────────────────────────────────────────────


class _Answer:
    """What urllib.request.urlopen returns: a status and a body, used as a context manager."""

    def __init__(self, status: int, body: bytes = b'{"result": "stored"}'):
        self.status, self.body = status, body

    def __enter__(self) -> "_Answer":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def read(self) -> bytes:
        return self.body


def _enabled(tokens, clock, **fields: Any) -> None:
    from polyris import telemetry

    tokens.put_item(Item={"execution_name": telemetry.ROW_KEY, "setting": "enable",
                          "installation_id": "3f2c1a4e-8b7d-4c6e-9a1f-2d3b4c5e6f70", "installed_at": "2026-11-01",
                          "enabled_at": format_utc(clock.now - timedelta(days=2)), **fields})


def _registry_with(mocker, ddb, *, scan: Any) -> None:
    """The registry table the sweeper opens, with its scan raising ``scan`` or wrapped by ``scan(real)``."""
    real_table = ddb.Table

    def table(name: str) -> Any:
        opened = real_table(name)
        if name == TABLES["PIPELINES_TABLE"][1]:
            effect = scan if isinstance(scan, Exception) else scan(opened.scan)
            mocker.patch.object(opened, "scan", side_effect=effect)
        return opened

    mocker.patch.object(ddb, "Table", side_effect=table)


@pytest.fixture
def receiver(mocker):
    return mocker.patch("urllib.request.urlopen", return_value=_Answer(202))


def test_no_ping_goes_from_a_platform_without_the_setting_or_with_it_disabled(make, tokens, clock, receiver):
    from polyris import telemetry

    assert make().run()["telemetry"] == "not due"
    _enabled(tokens, clock, setting="disable")
    assert make().run()["telemetry"] == "not due"
    receiver.assert_not_called()
    assert "last_ping" not in _row(tokens, telemetry.ROW_KEY)


def test_a_due_ping_counts_the_platform_and_is_recorded_as_sent(make, run, rows, registry, tokens, clock, receiver,
                                                                lambda_env):
    import hashlib
    import json

    from polyris import telemetry
    from polyris.coordination import task_spec

    version = task_spec.build_version("orders", CHAIN)
    run()
    registry.update_item(Key={"pipeline_name": "orders"},
                         UpdateExpression="SET spec_id = :s, task_count = :n, #sc = :sc",
                         ExpressionAttributeNames={"#sc": "schedule"},
                         ExpressionAttributeValues={":s": version.spec_id, ":n": 2, ":sc": "@daily"})
    registry.put_item(Item={"pipeline_name": "__global_settings__", "decision_timeout_seconds": 60})
    yesterday = format_utc(clock.now - timedelta(days=1))
    tokens.put_item(Item={"execution_name": "_run_orders-run-yesterday", run_row.START_DAY: yesterday[:10],
                          run_row.STARTED_AT: yesterday, run_row.SUMMARY: {"failed": 1}})
    _enabled(tokens, clock)

    result = make().run()

    assert result["telemetry"] == "delivered" and result["healthy"] is True
    request = receiver.call_args.args[0]
    ping = json.loads(request.data)
    assert request.full_url == telemetry.RECEIVER_URL
    assert request.get_header("X-amz-content-sha256") == hashlib.sha256(request.data).hexdigest()
    assert (ping["installation_id"], ping["aws_region"], ping["pipelines"]) == (
        "3f2c1a4e-8b7d-4c6e-9a1f-2d3b4c5e6f70", "eu-west-1", 1)
    assert ping["tasks_by_type"]["sfn"] == 2 and ping["schedules"]["daily"] == 1
    # The run of the UTC day before counts; today's, which run() started, does not (ADR #143 §8).
    assert ping["runs_24h"] == {"running": 0, "success": 0, "failed": 1, "aborted": 0}
    last = _row(tokens, telemetry.ROW_KEY)["last_ping"]
    assert (last["status"], last["outcome"], last["body"]) == (202, "delivered", request.data.decode())
    assert last["sent_at"] == format_utc(clock.now)
    # One ping a UTC day: the next sweep sends nothing.
    assert make().run()["telemetry"] == "not due" and receiver.call_count == 1


def test_a_failed_ping_is_recorded_and_raises_no_warning_and_no_failed_step(make, tokens, clock, mocker):
    import io
    import urllib.error

    from polyris import telemetry

    _enabled(tokens, clock)
    mocker.patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(
        telemetry.RECEIVER_URL, 503, "Unavailable", {}, io.BytesIO(b'{"result": "not stored"}')))

    result = make().run()

    assert result["telemetry"] == "failed" and result["healthy"] is True
    assert _row(tokens, sweep.HEALTH_KEY)["failed_steps"] == []
    assert [i for i in tokens.scan()["Items"] if i["execution_name"].startswith("_notify_warn_")] == []
    last = _row(tokens, telemetry.ROW_KEY)["last_ping"]
    assert (last["status"], last["outcome"], last["answer"]) == (503, "failed", '{"result": "not stored"}')


def test_a_ping_that_cannot_be_built_is_recorded_with_its_cause_and_not_sent(make, ddb, tokens, clock, receiver,
                                                                             mocker):
    from polyris import telemetry

    _enabled(tokens, clock)
    sweeper_run = make()
    _registry_with(mocker, ddb, scan=client_error("AccessDeniedException", "Scan"))

    result = sweeper_run.run()

    assert result["telemetry"] == "failed" and result["healthy"] is True
    receiver.assert_not_called()
    last = _row(tokens, telemetry.ROW_KEY)["last_ping"]
    assert last["body"] == "" and last["status"] is None and "AccessDeniedException" in last["answer"]
    assert make().run()["telemetry"] == "not due"            # the next UTC day tries again


def test_the_first_success_is_written_once_and_sent_from_then_on(make, tokens, clock, receiver):
    import json

    from polyris import telemetry

    started = format_utc(clock.now - timedelta(days=1))       # a run of the day before that ended
    tokens.put_item(Item={"execution_name": "_run_orders-run-done", run_row.START_DAY: started[:10],
                          run_row.STARTED_AT: started, run_row.SUMMARY: {"success": 2},
                          run_row.FINISHED_AT: "2026-11-11T05:20:00.000Z"})
    _enabled(tokens, clock)
    make().run()
    assert _row(tokens, telemetry.ROW_KEY)["first_success_at"] == "2026-11-11"
    assert json.loads(receiver.call_args.args[0].data)["first_success_at"] == "2026-11-11"

    clock.now += timedelta(days=3)                          # the run is out of the window, the day stays
    make().run()
    assert json.loads(receiver.call_args.args[0].data)["first_success_at"] == "2026-11-11"


def test_a_pipeline_whose_specs_cannot_be_read_counts_no_task(make, registry, tokens, clock, receiver, capsys):
    import json

    registry.put_item(Item={"pipeline_name": "broken", "spec_id": "broken#ffff", "task_count": 3})
    registry.put_item(Item={"pipeline_name": "old"})                       # deployed before 1.3: no specs
    _enabled(tokens, clock)

    make().run()

    ping = json.loads(receiver.call_args.args[0].data)
    assert ping["pipelines"] == 2 and sum(ping["tasks_by_type"].values()) == 0
    assert ping["tasks_per_pipeline"] == {"median": 1.5, "max": 3}
    assert "a pipeline's task specs cannot be read" in capsys.readouterr().out


def test_every_page_of_the_registry_and_of_the_runs_is_read(make, ddb, tokens, clock, receiver, mocker):
    import json

    registry = ddb.Table(TABLES["PIPELINES_TABLE"][1])
    for name in ("a", "b", "c"):
        registry.put_item(Item={"pipeline_name": name})
    for minutes in (10, 20, 30):
        started = format_utc(clock.now - timedelta(days=1, minutes=minutes))
        tokens.put_item(Item={"execution_name": f"_run_r{minutes}", run_row.START_DAY: started[:10],
                              run_row.STARTED_AT: started})
    _enabled(tokens, clock)
    sweeper_run = make()
    real_query = sweeper_run.tasks.query
    mocker.patch.object(sweeper_run.tasks, "query", side_effect=lambda **kw: real_query(**{"Limit": 1, **kw}))
    _registry_with(mocker, ddb, scan=lambda real: lambda **kw: real(**{"Limit": 1, **kw}))

    sweeper_run.run()

    ping = json.loads(receiver.call_args.args[0].data)
    assert ping["pipelines"] == 3 and ping["runs_24h"]["running"] == 3


def test_a_telemetry_row_that_cannot_be_read_or_written_never_fails_the_sweep(make, tokens, clock, receiver, mocker):
    sweeper_run = make()
    real_get, real_update = sweeper_run.tasks.get_item, sweeper_run.tasks.update_item

    def get(**kwargs: Any) -> Dict[str, Any]:
        if kwargs["Key"]["execution_name"] == "_telemetry":
            raise client_error("ProvisionedThroughputExceededException", "GetItem")
        return real_get(**kwargs)

    mocker.patch.object(sweeper_run.tasks, "get_item", side_effect=get)
    assert sweeper_run.run()["telemetry"] == "unread"

    _enabled(tokens, clock)
    sweeper_run = make()

    def update(**kwargs: Any) -> Dict[str, Any]:
        if kwargs["Key"]["execution_name"] == "_telemetry":
            raise client_error("InternalServerError", "UpdateItem")
        return real_update(**kwargs)

    mocker.patch.object(sweeper_run.tasks, "update_item", side_effect=update)
    result = sweeper_run.run()
    assert result["telemetry"] == "delivered" and result["healthy"] is True


@pytest.mark.parametrize("fault", ["row", "receiver"])
def test_a_ping_that_raises_leaves_the_engines_steps_and_self_check_whole(make, tokens, clock, mocker, fault):
    """ADR #143 §1: the ping runs last and apart; a row it cannot parse, or any error of its own, is logged and the
    sweep's work stands (Principle #51, #52)."""
    if fault == "row":
        _enabled(tokens, clock, enabled_at="yesterday")
        mocker.patch("urllib.request.urlopen", return_value=_Answer(202))
    else:
        _enabled(tokens, clock)
        mocker.patch("urllib.request.urlopen", side_effect=RuntimeError("a fault send does not foresee"))

    result = make().run()

    assert result["telemetry"] == "error" and result["healthy"] is True
    assert _row(tokens, sweep.HEALTH_KEY)["failed_steps"] == []
    assert "last_ping" not in _row(tokens, "_telemetry")


def test_the_ping_goes_after_the_self_check(make, tokens, clock, mocker):
    """ADR #143 §1: the engine's steps and its self-check are written before the receiver is called."""
    _enabled(tokens, clock)
    seen = []

    def urlopen(request: Any, timeout: float) -> _Answer:
        seen.append(_row(tokens, sweep.HEALTH_KEY))
        return _Answer(202)

    mocker.patch("urllib.request.urlopen", side_effect=urlopen)
    assert make().run()["telemetry"] == "delivered"
    assert seen and seen[0] is not None and seen[0]["failed_steps"] == []


def test_a_disable_written_during_the_reads_stops_the_ping(make, ddb, tokens, clock, receiver, mocker):
    """ADR #143 §2: the setting is read again right before the request; nothing is sent, and nothing recorded."""
    from polyris import telemetry

    _enabled(tokens, clock)
    sweeper_run = make()

    def scan(real: Any) -> Any:
        def disable_then_scan(**kwargs: Any) -> Any:
            tokens.update_item(Key={"execution_name": telemetry.ROW_KEY}, UpdateExpression="SET setting = :d",
                               ExpressionAttributeValues={":d": "disable"})
            return real(**kwargs)
        return disable_then_scan

    _registry_with(mocker, ddb, scan=scan)

    assert sweeper_run.run()["telemetry"] == "turned off"
    receiver.assert_not_called()
    assert "last_ping" not in _row(tokens, telemetry.ROW_KEY)


def test_a_setting_that_cannot_be_read_again_sends_nothing_and_the_next_sweep_tries_again(make, tokens, clock,
                                                                                         receiver, mocker):
    from polyris import telemetry

    _enabled(tokens, clock)
    sweeper_run = make()
    real_get = sweeper_run.tasks.get_item

    def get(**kwargs: Any) -> Dict[str, Any]:
        if "ProjectionExpression" in kwargs and kwargs["Key"]["execution_name"] == telemetry.ROW_KEY:
            raise client_error("ProvisionedThroughputExceededException", "GetItem")
        return real_get(**kwargs)

    mocker.patch.object(sweeper_run.tasks, "get_item", side_effect=get)

    assert sweeper_run.run()["telemetry"] == "unread"
    receiver.assert_not_called()
    assert "last_ping" not in _row(tokens, telemetry.ROW_KEY)
    assert make().run()["telemetry"] == "delivered"          # still due: the next sweep sends it


@pytest.mark.parametrize("left", [35.0, -1.0])
def test_a_ping_waits_for_a_sweep_with_time_for_its_request(make, tokens, clock, receiver, left):
    """The steps go first; a sweep whose steps left less than its reads and its request sends it at a later one."""
    from polyris import telemetry

    _enabled(tokens, clock)
    later = sweep.BUDGET.total_seconds() - left
    assert telemetry.TIMEOUT_SECONDS + telemetry.READ_BUDGET.total_seconds() > left
    ticks = iter([0.0])                                # the deadline is set, then the steps spend the rest
    assert make(monotonic=lambda: next(ticks, later)).run()["telemetry"] == "no time"
    receiver.assert_not_called()
    assert "last_ping" not in _row(tokens, telemetry.ROW_KEY)


def test_reads_that_outlast_their_budget_record_the_ping_as_not_built(make, registry, tokens, clock, receiver):
    """Principle #52: the reads are checked per pipeline, and the engine's checks keep the rest of the sweep."""
    from polyris import telemetry

    for name in ("a", "b"):
        registry.put_item(Item={"pipeline_name": name})
    _enabled(tokens, clock)
    ticks = iter([0.0, 0.0, 0.0])                   # the deadline, the check before the reads, their end; then late

    result = make(monotonic=lambda: next(ticks, telemetry.READ_BUDGET.total_seconds() + 1)).run()

    assert result["telemetry"] == "failed"
    receiver.assert_not_called()
    assert "took longer than 30 s" in _row(tokens, telemetry.ROW_KEY)["last_ping"]["answer"]
