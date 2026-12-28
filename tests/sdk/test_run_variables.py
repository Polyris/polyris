"""What a run is started with replaces the pipeline's own variables of the same name, for that run (ADR #133)."""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

import pytest
from sfn_jsonata import evaluate

from polyris import DAG, task
from polyris.generators import JSONATA_DATE, generate_step_function_json

ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:user-load"
DAY = "2026-11-12"


def _states(variables: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    with DAG("orders", schedule="@daily", **({"variables": variables} if variables else {})) as dag:
        @task.sfn(arn=ARN)
        def load():
            pass
        load()
    states: Dict[str, Any] = json.loads(generate_step_function_json(dag))["States"]
    return states


def _handed_on(declared: Dict[str, Any], run_input: Dict[str, Any]) -> Dict[str, Any]:
    """The input every branch of the run gets: Define_Inputs, then Run_All_Tasks, as Step Functions runs them."""
    states = _states(declared)
    context = {"Execution": {"Input": run_input, "StartTime": f"{DAY}T06:00:00Z", "Name": "orders-run-1"}}
    defined = evaluate(states["Define_Inputs"]["Output"], input=run_input, context=context)
    handed: Dict[str, Any] = evaluate(states["Run_All_Tasks"]["Arguments"], input=defined, context=context)
    assert {k: v for k, v in handed.items() if k != "variables"} == \
        {k: v for k, v in defined.items() if k != "variables"}            # every other field is passed on
    return handed


def _console(**given: Any) -> Dict[str, Any]:
    """The input the console starts a run with (routes/pipelines_actions.py)."""
    return {"current_date": DAY, "PARTITION_ARG": DAY, "triggered_by": "console_run",
            "variables": {"current_date": DAY, "PARTITION_ARG": DAY, **given}}


DECLARED = {"batch_size": "500", "run_id": "{% $states.context.Execution.Name %}"}


@pytest.mark.parametrize("run_input, expected", [
    (_console(batch_size="50"), {"batch_size": "50", "run_id": "orders-run-1"}),
    (_console(run_id="mine"), {"batch_size": "500", "run_id": "mine"}),
    (_console(region="eu"), {"batch_size": "500", "run_id": "orders-run-1", "region": "eu"}),
    (_console(batch_size=0), {"batch_size": 0, "run_id": "orders-run-1"}),
    (_console(batch_size=None), {"batch_size": None, "run_id": "orders-run-1"}),
    (_console(), {"batch_size": "500", "run_id": "orders-run-1"}),
    ({"triggered_by": "schedule"}, {"batch_size": "500", "run_id": "orders-run-1"}),
    ({"variables": None}, {"batch_size": "500", "run_id": "orders-run-1"}),
], ids=["replaced", "expression replaced", "added", "zero", "null", "nothing given", "scheduled", "null variables"])
def test_the_values_a_run_is_started_with_replace_the_declared_ones(run_input, expected):
    assert _handed_on(DECLARED, run_input)["variables"] == expected


def test_a_declared_date_still_dates_the_run():
    """The console sends the date under variables in every run: it must not replace a date the pipeline declares."""
    handed = _handed_on({"current_date": "2026-11-01", "PARTITION_ARG": "eu"}, _console())
    assert handed["variables"] == {"current_date": "2026-11-01", "PARTITION_ARG": "eu"}
    assert evaluate(JSONATA_DATE, input=handed) == "2026-11-01"


def test_a_pipeline_without_variables_hands_its_input_on_as_it_is():
    states = _states(None)
    assert "Define_Inputs" not in states and "Arguments" not in states["Run_All_Tasks"]


def test_a_run_pays_for_no_state_more():
    """Step Functions bills each transition: the values are merged in a state every pipeline has."""
    assert set(_states(DECLARED)) - set(_states(None)) == {"Define_Inputs"}
