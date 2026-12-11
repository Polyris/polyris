"""The shipped example pipelines must generate valid ASL.

These examples are documentation *and* a regression net for the DSL (task types,
dependencies, xcom data-passing). If one stops compiling, this fails.
"""
import importlib.util
import json
from pathlib import Path

import pytest

from polyris import DAG
from polyris.generators import generate_step_function_json, validate_asl

_EXAMPLES = sorted((Path(__file__).resolve().parents[2] / "examples").glob("*/dag.py"))


@pytest.mark.parametrize("dag_file", _EXAMPLES, ids=lambda p: p.parent.name)
def test_example_generates_valid_asl(dag_file):
    spec = importlib.util.spec_from_file_location(f"ex_{dag_file.parent.name}", dag_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # A file may define one DAG (the common case, a module-level `dag`) or
    # several (polyris-deploy deploys every DAG object found in a file, per
    # its own _load_dag_from_file) — discover all of them the same way,
    # rather than assuming a single variable literally named `dag`.
    dags = [obj for obj in module.__dict__.values() if isinstance(obj, DAG)]
    assert dags, f"{dag_file.parent.name}: no DAG instances found in module"

    for dag in dags:
        asl = generate_step_function_json(dag)
        if isinstance(asl, str):
            asl = json.loads(asl)

        valid, errors, _warnings = validate_asl(asl)
        assert valid, f"{dag_file.parent.name}::{dag.dag_id} produced invalid ASL: {errors}"


def test_all_examples_discovered():
    # Guard against the glob silently matching nothing.
    assert len(_EXAMPLES) >= 5


def test_example_17_deploys_its_glue_tasks_where_polyris_imports():
    """A Glue Python Shell job runs Python 3.9 and cannot import polyris, which needs 3.11 or newer: example 17's
    aggregate task ran on one (the review of the code defects). Each Glue task of the example has its script, named
    after the task, which names the task's job and deploys it as a Spark ETL job on Glue 5.0."""
    example = _EXAMPLES[0].parents[1] / "17_all_task_types_xcom"
    spec = importlib.util.spec_from_file_location("ex_17_glue", example / "dag.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    glue = [t for t in module.dag.tasks if t.task_type == "glue"]
    scripts = {p.stem: p.read_text() for p in (example / "glue_scripts").glob("*.py")}
    assert sorted(scripts) == sorted(t.task_id for t in glue)
    for task in glue:
        script = scripts[task.task_id]
        assert f"``{task.job_name}``" in script, task.task_id
        assert "Name: glueetl" in script and 'GlueVersion: "5.0"' in script, task.task_id
        assert "from polyris import xcom" in script, task.task_id
