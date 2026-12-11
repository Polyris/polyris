"""A DAG's ``default_args``: the keys polyris applies to every task, and a warning for any other.

``task.DEFAULT_ARGS`` is the one list of the keys: ``_create_task`` applies each of them to a task that does
not set its own, and validation warns (``polyris-deploy``, ``polyris-validate -v``) about a key outside it
(Airflow's ``owner``, ``email``), which would otherwise do nothing without a word. ``role`` joined the list: it was ignored, and every task
ran as the platform's default task role while docs/features/DSL.md said default_args sets it.
"""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Dict

import pytest

from polyris import DAG, task
from polyris.constants import TaskSpecKey
from polyris.generators import build_spec_version
from polyris.task import DEFAULT_ARGS, CommonTaskKwargs
from polyris.validation import validate_asl_from_dag

ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:my-etl-job"
ROLE = "arn:aws:iam::222222222222:role/etl-writer"

#: A value other than the fallback for each key that default_args applies.
SET_BY_DAG: Dict[str, Any] = {
    "retries": 2,
    "retry_delay": timedelta(minutes=1),
    "retry_exponential_backoff": True,
    "retry_jitter": True,
    "max_retry_delay": timedelta(minutes=20),
    "execution_timeout": timedelta(hours=1),
    "orchestration_timeout": timedelta(hours=2),
    "trigger_rule": "all_done",
    "wait_before": 30,
    "skip_on_backfill": True,
    "role": ROLE,
}


def _one_task(default_args: Dict[str, Any], **own: Any) -> Any:
    with DAG("orders-etl", schedule=None, default_args=default_args) as dag:
        @task.sfn(arn=ARN, **own)
        def load():
            pass
        load()
    return dag


def test_every_key_default_args_applies_has_a_value_here():
    assert set(SET_BY_DAG) == set(DEFAULT_ARGS)


def test_the_keys_are_the_common_parameters_a_dag_can_share():
    """Every common parameter but the task's own id and its assets: a new common parameter is either applied
    from default_args or named here."""
    assert set(DEFAULT_ARGS) == set(CommonTaskKwargs.__annotations__) - {"task_id", "outlets", "inlets", "wait_for"}


@pytest.mark.parametrize("key", sorted(DEFAULT_ARGS))
def test_default_args_sets_each_key_for_a_task_that_does_not_set_its_own(key):
    assert getattr(_one_task({key: SET_BY_DAG[key]}).tasks[0], key) == SET_BY_DAG[key]


@pytest.mark.parametrize("key", sorted(DEFAULT_ARGS))
def test_a_tasks_own_value_wins_over_default_args_even_the_fallback(key):
    """The fallback itself, falsy ones included (0, False, 'same'); None means the task sets nothing, so a key
    whose fallback is None takes another value of its own."""
    own = DEFAULT_ARGS[key] if DEFAULT_ARGS[key] is not None else timedelta(minutes=3)
    assert getattr(_one_task({key: SET_BY_DAG[key]}, **{key: own}).tasks[0], key) == own


@pytest.mark.parametrize("key", sorted(DEFAULT_ARGS))
def test_without_either_a_task_gets_the_fallback(key):
    assert getattr(_one_task({}).tasks[0], key) == DEFAULT_ARGS[key]


def test_a_role_from_default_args_is_the_role_the_tasks_work_starts_as():
    dag = _one_task({"role": ROLE})
    [text] = build_spec_version(dag).texts.values()
    assert json.loads(text)[TaskSpecKey.CROSS_ACCOUNT_ROLE.value] == ROLE


def test_validate_warns_about_each_key_polyris_does_not_apply_and_still_passes():
    valid, errors, warnings = validate_asl_from_dag(
        _one_task({"retries": 1, "owner": "data-team", "email": ["oncall@example.com"]}))
    assert valid and errors == []
    ignored = [w for w in warnings if "default_args" in w]
    assert len(ignored) == 2
    assert "'owner'" in ignored[0] and "'email'" in ignored[1]
    assert all("does not apply" in w and "retries" in w and "role" in w for w in ignored)


def test_validate_says_nothing_about_the_keys_it_applies():
    _, _, warnings = validate_asl_from_dag(_one_task(dict(SET_BY_DAG, role="same")))
    assert not [w for w in warnings if "default_args" in w]
