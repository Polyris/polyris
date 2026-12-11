"""AWS accepts the state machine of each example, and of a pipeline with each step as its docstring shows it.

polyris-validate checks a definition by rules of its own, and passed two steps that AWS refuses: a Succeed with an
End, and a Wait with a field of the other query language. A Lambda, Glue, Athena or ECS step runs as a row of the run,
so its pipeline's state machine holds no state of its own. ValidateStateMachineDefinition costs nothing, changes
nothing and needs no platform, but AWS credentials allowed states:ValidateStateMachineDefinition:

    POLYRIS_SMOKE_AWS=1 AWS_PROFILE=dev AWS_REGION=us-east-1 pytest tests/e2e/test_definitions.py -v

run_coordination_smoke.py runs it with the rest of the smoke; without POLYRIS_SMOKE_AWS it is skipped.
"""
import importlib.util
import os
import warnings
from pathlib import Path

import pytest

import polyris
from polyris import DAG
from polyris.generators import generate_step_function_json
from polyris.loader import load_pipeline

pytestmark = [
    pytest.mark.smoke,
    pytest.mark.skipif(not os.environ.get("POLYRIS_SMOKE_AWS"), reason="needs AWS credentials: set POLYRIS_SMOKE_AWS"),
]
warnings.filterwarnings("ignore", category=polyris.ExperimentalWarning)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = sorted(path.parent.name for path in (REPO_ROOT / "examples").glob("*/dag.py"))


def _step_examples():
    """The module that builds a pipeline from a step's docstring (tests/sdk/test_step_docstrings.py)."""
    spec = importlib.util.spec_from_file_location("step_docstrings", REPO_ROOT / "tests" / "sdk" / "test_step_docstrings.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STEPS = _step_examples()


@pytest.fixture(scope="module")
def step_functions():
    import boto3

    return boto3.client("stepfunctions")


def _refusals(step_functions, dag: DAG) -> list:
    """What AWS has against the pipeline's definition; the names in it need not exist."""
    definition = generate_step_function_json(
        dag, start_run_function_arn="arn:aws:lambda:us-east-1:123456789012:function:acme-dev-polyris-start-run",
        registry_table="registry", tokens_table="tokens", asset_subscriptions_table="asset-subscriptions")
    answer = step_functions.validate_state_machine_definition(definition=definition, type="STANDARD")
    return [f"{found['message']} ({found.get('location', 'no place given')})" for found in answer["diagnostics"]
            if found["severity"] == "ERROR"]


@pytest.mark.parametrize("folder", EXAMPLES)
def test_aws_accepts_the_example(step_functions, folder):
    dags = load_pipeline(str(REPO_ROOT / "examples" / folder / "dag.py")).dags
    assert dags
    for dag in dags:
        assert _refusals(step_functions, dag) == [], dag.dag_id


@pytest.mark.parametrize("name", STEPS.CLASSES)
def test_aws_accepts_the_step_of_the_docstring(step_functions, name):
    assert _refusals(step_functions, STEPS.example_pipeline(name)) == []
