"""An ECS task's container overrides take Step Functions' PascalCase keys.

run_task's Run_Task_ECS adds the POLYRIS_* variables (the run's date, the task's name, the tokens table for
xcom) to each entry of ``ContainerOverrides`` and sends any other overrides as they are. So
``polyris-validate``, and ``polyris-deploy`` through it, refuses the camelCase keys of ECS's own API, which
would reach Step Functions without the variables, and warns (``polyris-deploy``, ``polyris-validate -v``) when
no container is named under ``ContainerOverrides``: its containers would run without a run date and without xcom.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from polyris import DAG, ECSTask, task
from polyris.limits import PLATFORM_ENV
from polyris.validation import validate_asl_from_dag

REPO_ROOT = Path(__file__).resolve().parents[2]
SUBNETS = ["subnet-0a1b2c3d"]


def _ecs(overrides: Optional[Dict[str, Any]]) -> DAG:
    with DAG("feature-build", schedule=None) as dag:
        @task.ecs_task(cluster="ml-cluster", task_definition="build-features", subnets=SUBNETS,
                       container_overrides=overrides)
        def build():
            pass
        build()
    return dag


@pytest.mark.parametrize("overrides, named", [
    ({"containerOverrides": [{"name": "main", "command": ["python", "job.py"]}]}, "containerOverrides"),
    ({"ContainerOverrides": [{"name": "main"}]}, "ContainerOverrides[0].name"),
    ({"ContainerOverrides": [{"Name": "main", "command": ["python", "job.py"]}]}, "ContainerOverrides[0].command"),
    ({"ContainerOverrides": [{"Name": "main", "environment": [{"name": "MODE", "value": "full"}]}]},
     "ContainerOverrides[0].environment"),
    ({"ContainerOverrides": [{"Name": "main"}, {"name": "sidecar"}]}, "ContainerOverrides[1].name"),
])
def test_validate_refuses_ecs_camel_case_keys_and_names_the_fix(overrides, named):
    valid, errors, warnings = validate_asl_from_dag(_ecs(overrides))
    assert not valid
    [error] = errors
    assert error.startswith(f"Task 'build': its container overrides use camelCase keys ({named}")
    assert "Step Functions' PascalCase keys (ContainerOverrides, Name, Command, Environment)" in error
    assert "POLYRIS_* variables to each container listed under ContainerOverrides" in error
    assert not [w for w in warnings if "Task 'build'" in w], "a refused task is not warned about too"


def test_a_camel_case_key_beside_its_pascal_case_form_is_not_refused():
    overrides = {"ContainerOverrides": [{"Name": "main", "name": "main", "Command": ["run"], "command": ["run"]}]}
    assert validate_asl_from_dag(_ecs(overrides))[0]


@pytest.mark.parametrize("overrides", [
    None,
    {},
    {"Cpu": "1024", "Memory": "2048"},
    {"ContainerOverrides": []},
    {"ContainerOverrides": [{"Command": ["python", "job.py"]}]},
])
def test_validate_warns_when_no_container_is_named_and_still_passes(overrides):
    valid, errors, warnings = validate_asl_from_dag(_ecs(overrides))
    assert valid and errors == []
    assert warnings == [
        "Task 'build': its container overrides name no container under ContainerOverrides, so its containers "
        "get no POLYRIS_* variables (no run date, no xcom). Name the container, e.g. "
        'container_overrides={"ContainerOverrides": [{"Name": "main"}]}']


def test_a_named_container_passes_without_a_word():
    valid, errors, warnings = validate_asl_from_dag(_ecs({"ContainerOverrides": [{"Name": "main"}]}))
    assert valid and errors == [] and warnings == []


def test_an_ecs_step_is_checked_as_an_ecs_task():
    """``ECSTask`` runs as a task row with the same Run_Task_ECS: its ``overrides=`` are the same field."""
    with DAG("feature-build", schedule=None) as dag:
        ECSTask(step_id="build", cluster="ml-cluster", task_definition="build-features", subnets=SUBNETS,
                overrides={"containerOverrides": [{"name": "main"}]})
    valid, errors, _ = validate_asl_from_dag(dag)
    assert not valid and errors[0].startswith("Task 'build': its container overrides use camelCase keys")


def test_other_task_types_are_not_checked():
    with DAG("orders-etl", schedule=None) as dag:
        @task.sfn(arn="arn:aws:states:us-east-1:123456789012:stateMachine:my-etl-job")
        def load():
            pass
        load()
    assert validate_asl_from_dag(dag) == (True, [], [])


def test_run_task_adds_the_variables_only_to_the_entries_of_pascal_case_container_overrides():
    """Principle #28: the key the check holds overrides to is the one the template reads, and the variables
    the message promises are the ones the template adds (limits.PLATFORM_ENV, which a parity test compares)."""
    template = (REPO_ROOT / "sam" / "sfn_templates" / "helpers" / "run_task" / "sfn.tpl.json").read_text()
    arguments = json.loads(re.sub(r"\$\{\w+\}", "0", template))["States"]["Run_Task_ECS"]["Arguments"]
    assert "$exists($ov.ContainerOverrides)" in arguments
    assert "$map($ov.ContainerOverrides, function($co)" in arguments
    assert "$co.Environment" in arguments
    assert all(name.startswith("POLYRIS_") and f"'Name': '{name}'" in arguments for name in PLATFORM_ENV)
