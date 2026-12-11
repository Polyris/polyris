"""A run has one date, the same for every task (ADR #133, B-D1).

The date expressions are evaluated with jsonata-python, as the other template
tests do; the harness runs them end to end (tests/backend/coordination,
``test_a_scheduled_run_carries_the_day_it_was_scheduled_for``).
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

import jsonata
import pytest

from polyris import DAG, S3Task, task
from polyris.deploy import _generate_cfn_template
from polyris.generators import (
    JSONATA_DATE,
    JSONATA_PARTITION,
    RUN_DATE_STATE,
    SCHEDULED_TIME_FIELD,
    generate_step_function_json,
)

ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:user-load"
STARTED = "2026-11-14T00:01:00.123Z"           # the execution started just after midnight
FIRED_FOR = "2026-11-13T23:59:00Z"             # the time its schedule fired it for


def _evaluate(expression: str, run_input: Dict[str, Any]) -> Any:
    body = expression[2:-2].strip() if expression.startswith("{%") else expression
    query = jsonata.Jsonata(body)
    query.assign("states", {"input": run_input, "context": {"Execution": {"StartTime": STARTED}}})
    return query.evaluate({})


@pytest.mark.parametrize("run_input,expected", [
    ({"current_date": "2026-11-10"}, "2026-11-10"),                               # the console, a backfill
    ({"current_date": "2026-11-10", "variables": {"current_date": "2026-11-09"}}, "2026-11-09"),  # yours wins
    ({"triggered_by": "schedule", SCHEDULED_TIME_FIELD: FIRED_FOR}, "2026-11-13"),  # started late: still its day
    ({"current_date": None, SCHEDULED_TIME_FIELD: FIRED_FOR}, "2026-11-13"),         # a null is no date
    ({}, "2026-11-14"),                                                            # a bare start: the day it started
], ids=["given", "variable", "scheduled", "null", "bare"])
def test_the_run_date(run_input, expected):
    assert _evaluate(JSONATA_DATE, run_input) == expected


def test_the_partition_falls_back_to_the_run_date():
    assert _evaluate(JSONATA_PARTITION, {"PARTITION_ARG": "2026-W46"}) == "2026-W46"
    assert _evaluate(JSONATA_PARTITION, {"PARTITION_ARG": None, SCHEDULED_TIME_FIELD: FIRED_FOR}) == "2026-11-13"


def _nightly() -> DAG:
    with DAG("nightly-load", schedule="cron(59 23 * * ? *)", variables={"region": "eu"}) as dag:
        @task.sfn(arn=ARN)
        def load():
            pass
        load()
    return dag


def _define_inputs() -> Dict[str, Any]:
    asl = json.loads(generate_step_function_json(
        _nightly(), start_run_function_arn=ARN, registry_table="registry", tokens_table="tokens",
        asset_subscriptions_table="asset-subs"))
    output: Dict[str, Any] = asl["States"]["Define_Inputs"]["Output"]
    return output


#: Each starter's run input, as it builds it, and the date the run must get.
STARTERS = {
    "schedule": ({"triggered_by": "schedule", SCHEDULED_TIME_FIELD: FIRED_FOR}, "2026-11-13"),
    "asset push": ({"triggered_by": "asset", "current_date": "2026-11-05", "PARTITION_ARG": "2026-11-05",
                    "variables": {"current_date": "2026-11-05", "PARTITION_ARG": "2026-11-05"}}, "2026-11-05"),
    "asset push before 1.2": ({"triggered_by": "asset",
                               "variables": {"current_date": "2026-11-05", "PARTITION_ARG": "2026-11-05"}}, "2026-11-05"),
    "console": ({"triggered_by": "console_run", "current_date": "2026-11-07", "PARTITION_ARG": "2026-11-07",
                 "variables": {"current_date": "2026-11-07", "PARTITION_ARG": "2026-11-07"}}, "2026-11-07"),
}


@pytest.mark.parametrize("starter", sorted(STARTERS))
def test_define_inputs_gives_each_starters_run_its_date(starter):
    """Its Output replaces the whole input, the declared variables included: a field it drops is lost
    for every task (B-D1). sam/lambdas/coordination/asset_fanout.py and routes/pipelines_actions.py
    build the push and console inputs; deploy.py the schedule's."""
    run_input, expected = STARTERS[starter]
    output = _define_inputs()
    assert _evaluate(output["current_date"], run_input) == expected
    assert _evaluate(output["PARTITION_ARG"], run_input) == expected
    assert _evaluate(output["triggered_by"], run_input) == run_input["triggered_by"]


def test_the_schedule_hands_each_run_the_time_it_fired_it_for():
    """Principle #28: deploy.py writes the field the run date reads; Scheduler fills in the placeholder."""
    template = _generate_cfn_template(
        _nightly(), namespace="acme", stage="prod", region="us-east-1",
        role_arn="arn:aws:iam::123456789012:role/x", start_run_function_arn=ARN,
        registry_table="registry", tokens_table="tokens", asset_subscriptions_table="asset-subs",
        schedule_role_export="acme-prod-polyris-schedule-role-arn")
    run_input = json.loads(template["Resources"]["PipelineSchedule"]["Properties"]["Target"]["Input"])
    assert run_input == {"triggered_by": "schedule", "schedule": "cron(59 23 * * ? *)",
                         SCHEDULED_TIME_FIELD: "<aws.scheduler.scheduled-time>"}


# ── Direct steps read the run's date from their input ─────────────────────────────────────────────────


def _with_steps(*, variables: Optional[Dict[str, Any]] = None, with_task: bool = True) -> Dict[str, Any]:
    """DSL.md's *Direct steps* example: a task beside an S3 put whose key holds the run's date."""
    with DAG("orders-daily", schedule="@daily", **({"variables": variables} if variables else {})) as dag:
        if with_task:
            @task.sfn(arn=ARN)
            def load():
                pass
            load()
        S3Task(step_id="write_marker", operation="put_object", bucket="acme-reports",
               key="{% 'markers/' & $states.input.current_date & '/started' %}",
               body="{% $string({'date': $states.input.current_date}) %}")
    asl: Dict[str, Any] = json.loads(generate_step_function_json(
        dag, start_run_function_arn=ARN, registry_table="registry", tokens_table="tokens",
        asset_subscriptions_table="asset-subs"))
    return asl


def _step_key(asl: Dict[str, Any], step_input: Dict[str, Any]) -> Any:
    [branch] = [b for b in asl["States"]["Run_All_Tasks"]["Branches"] if b["StartAt"] == "write_marker"]
    return _evaluate(branch["States"]["write_marker"]["Arguments"]["Key"], step_input)


@pytest.mark.parametrize("with_task", [True, False], ids=["with a task", "steps only"])
def test_a_pipeline_with_direct_steps_and_no_variables_adds_the_run_date_first(with_task):
    asl = _with_steps(with_task=with_task)
    assert asl["StartAt"] == RUN_DATE_STATE
    state = asl["States"][RUN_DATE_STATE]
    assert state["Type"] == "Pass" and state["Next"] == "Register_Pipeline"


@pytest.mark.parametrize("starter", sorted(STARTERS))
def test_the_added_date_keeps_the_whole_input_and_is_the_date_the_run_gets(starter):
    """The state adds current_date and PARTITION_ARG by Define_Inputs' chains and passes every other field on:
    the registration's register_only, Start_Run's skip_tasks, triggered_by and variables read them after it."""
    run_input, expected = STARTERS[starter]
    run_input = {**run_input, "skip_tasks": ["load"], "register_only": False}
    asl = _with_steps()
    output = _evaluate(asl["States"][RUN_DATE_STATE]["Output"], run_input)
    assert output == {**run_input, "current_date": expected, "PARTITION_ARG": expected}
    start_run = asl["States"]["Run_All_Tasks"]["Branches"][0]["States"]["Start_Run"]["Arguments"]["Payload"]
    assert _evaluate(start_run["date"], output) == _evaluate(start_run["date"], run_input) == expected
    assert _step_key(asl, output) == f"markers/{expected}/started"


@pytest.mark.parametrize("schedule, fired_for, day", [
    ("@daily", "2026-11-13T00:00:00Z", "2026-11-13"),
    ("@hourly", "2026-11-13T05:00:00Z", "2026-11-13"),
])
def test_a_scheduled_runs_step_gets_the_day_its_schedule_fired_it_for(schedule, fired_for, day):
    asl = _with_steps()
    run_input = {"triggered_by": "schedule", "schedule": schedule, SCHEDULED_TIME_FIELD: fired_for}
    assert _step_key(asl, _evaluate(asl["States"][RUN_DATE_STATE]["Output"], run_input)) == f"markers/{day}/started"


def test_the_date_is_added_by_the_chains_define_inputs_uses():
    """Principle #1: one chain for the run's date, whichever state computes it."""
    output = _with_steps()["States"][RUN_DATE_STATE]["Output"]
    assert f"'current_date': {JSONATA_DATE[2:-2].strip()}, " in output
    assert f"'PARTITION_ARG': ({JSONATA_PARTITION[2:-2].strip()})" in output


def test_a_pipeline_without_direct_steps_or_with_variables_starts_as_before():
    """Its definition is the one 1.4 generated: only a pipeline with direct steps and no variables changes."""
    with_variables = _with_steps(variables={"region": "eu"})
    assert with_variables["StartAt"] == "Define_Inputs" and RUN_DATE_STATE not in with_variables["States"]
    asl = json.loads(generate_step_function_json(_nightly()))
    assert RUN_DATE_STATE not in asl["States"]
    with DAG("tasks-only", schedule="@daily") as dag:
        @task.sfn(arn=ARN)
        def load():
            pass
        load()
    asl = json.loads(generate_step_function_json(dag))
    assert asl["StartAt"] == "Register_Pipeline" and RUN_DATE_STATE not in asl["States"]
