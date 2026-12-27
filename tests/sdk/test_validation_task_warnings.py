"""Two mistakes that a valid pipeline file can hold, the warning for each, and where the warnings show.

``inlets`` orders nothing: a task that reads an asset another task of the pipeline writes starts together with it
unless something connects the two. And nothing passes an argument to a task's function: ``transform(extract())`` with
``def transform(rows)`` only orders the tasks. ``polyris-validate`` said "Valid" to both, and without ``-v`` it hid
every other warning too.
"""
from __future__ import annotations

import functools
import json
import sys
from typing import Any, Callable, List

import pytest

from polyris import DAG, Asset, task, validation
from polyris.deploy import deploy_pipeline
from polyris.local import run
from polyris.steps import GlueTask
from polyris.task import Task
from polyris.validation import _upstreams, main, validate_asl_from_dag

ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:my-etl-job"

orders = Asset("s3://acme-lake/orders/")
customers = Asset("s3://acme-lake/customers/")


def _warnings(dag: DAG) -> List[str]:
    """What validation warns about in ``dag``, which stays valid."""
    valid, errors, warnings = validate_asl_from_dag(dag)
    assert valid and errors == []
    return warnings


# ── a task that reads what another task writes ──────────────────────────────

def _reader_and_writer(connect: Callable[..., Any] = lambda produce, consume: None, **reads: Any) -> DAG:
    """``produce`` writes orders, ``consume`` reads them (or as ``reads`` says), and ``connect`` orders the two."""
    with DAG("orders-etl", schedule="@daily") as dag:
        @task.sfn(arn=ARN, outlets=[orders])
        def produce(): ...

        @task.sfn(arn=ARN, **(reads or {"inlets": [orders]}))
        def consume(): ...

        connect(produce, consume)
    return dag


def test_a_reader_that_nothing_orders_against_the_writer_is_a_warning_with_the_fix():
    [warning] = _warnings(_reader_and_writer())
    assert warning.startswith("Task 'consume'")
    assert "'acme-lake/orders'" in warning and "'produce'" in warning
    assert "produce >> consume" in warning


def _through_a_task(produce, consume):
    @task.sfn(arn=ARN)
    def between(): ...

    produce >> between >> consume


def _through_a_step(produce, consume):
    produce >> GlueTask("between", job_name="my-glue-job") >> consume


def _after_a_task_that_waits(produce, consume):
    @task.sfn(arn=ARN, wait_for=[orders])
    def gate(): ...

    gate >> consume


@pytest.mark.parametrize("connect", [
    lambda produce, consume: produce >> consume,
    lambda produce, consume: consume(produce()),
    _through_a_task,
    _through_a_step,
    _after_a_task_that_waits,
    lambda produce, consume: consume >> produce,  # it reads what the last run left, before this run's write
], ids=["after", "called with it", "after, through a task", "after, through a step", "after a task that waits", "before"])
def test_a_reader_ordered_against_the_writer_is_no_warning(connect):
    assert _warnings(_reader_and_writer(connect)) == []


@pytest.mark.parametrize("wait_for", [
    [orders], [orders.within(hours=24)], [orders.consecutive(days=7)], [orders & customers], [orders | customers],
], ids=["asset", "within", "consecutive", "all of", "any of"])
def test_a_reader_that_waits_for_the_asset_is_no_warning(wait_for):
    assert _warnings(_reader_and_writer(inlets=[orders], wait_for=wait_for)) == []


def test_waiting_for_another_asset_does_not_order_the_reader():
    assert len(_warnings(_reader_and_writer(inlets=[orders], wait_for=[customers]))) == 1


def test_an_asset_that_no_other_task_of_the_pipeline_writes_is_no_warning():
    """One from outside the pipeline, and one the task updates itself."""
    assert _warnings(_reader_and_writer(inlets=[customers], outlets=[customers])) == []


def test_an_asset_written_under_its_plain_name_is_the_same_asset():
    """``outlets`` takes a name too, and a check that read ``.name`` off it would refuse a valid pipeline."""
    with DAG("orders-etl", schedule="@daily") as dag:
        @task.sfn(arn=ARN, outlets=["acme-lake/orders"])
        def produce(): ...

        @task.sfn(arn=ARN, inlets=[orders])
        def consume(): ...

        produce()
        consume()
    assert len(_warnings(dag)) == 1


def _load(task_id: str, **assets: Any) -> Any:
    return task.sfn(arn=ARN, task_id=task_id, **assets)(lambda: None)


@pytest.mark.parametrize("count, writers", [
    (1, "written by 'load_0', but"),
    (3, "written by 'load_0', 'load_1', 'load_2', but"),
    (50, "written by 'load_0', 'load_1', 'load_2' and 47 more, but"),
])
def test_one_warning_names_the_writers_that_nothing_orders(count, writers):
    """Never one for each: 50 tasks that load the parts of one asset made 50 warnings."""
    with DAG("orders-etl", schedule="@daily") as dag:
        ordered = _load("load_first", outlets=[orders])
        for n in range(count):
            _load(f"load_{n}", outlets=[orders])
        ordered >> _load("report", inlets=[orders, orders])

    [warning] = _warnings(dag)
    assert writers in warning and warning.endswith("e.g. load_0 >> report")


def test_many_readers_before_many_writers_walk_up_from_each_task_once(mocker):
    """A walk for each pair took 4.5 s at 900 tasks, and minutes at 2,000."""
    walks = mocker.spy(validation, "_upstreams")
    with DAG("orders-etl", schedule="@daily") as dag:
        readers = [_load(f"read_{n}", inlets=[orders]) for n in range(30)]
        writers = [_load(f"write_{n}", outlets=[orders]) for n in range(30)]
        readers >> _load("gate") >> writers
    assert _warnings(dag) == []
    assert walks.call_count == 60


def test_the_walk_up_a_long_chain_does_not_recurse():
    with DAG("long-chain", schedule=None) as dag:
        tasks = [task.sfn(arn=ARN, task_id=f"t{n}")(lambda: None) for n in range(500)]
        for before, after in zip(tasks, tasks[1:]):
            before >> after
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(100)
    try:
        found = _upstreams(dag.tasks[-1])
    finally:
        sys.setrecursionlimit(limit)
    assert found == set(tasks[:-1])


# ── a task's function that requires arguments ───────────────────────────────

def _one_task(function: Callable[..., Any]) -> DAG:
    with DAG("orders-etl", schedule="@daily") as dag:
        task.sfn(arn=ARN, task_id="transform")(function)()
    return dag


def _keyword_only(*, rows): ...


def _two(rows, limit, sep=","): ...


@pytest.mark.parametrize("function, named", [
    (lambda rows: None, "'rows'"), (_keyword_only, "'rows'"), (_two, "'rows', 'limit'"),
], ids=["positional", "keyword-only", "two of three"])
def test_a_function_that_requires_arguments_is_a_warning_and_fails_where_the_warning_says(function, named):
    dag = _one_task(function)
    [warning] = _warnings(dag)
    assert warning.startswith(f"Task 'transform': nothing passes {named} to its function")
    assert "polyris-local --mock" in warning
    assert [r.status for r in run(dag).task_results] == ["failed"]


def _with_rows(function):
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        return function([], *args, **kwargs)
    return wrapper


@_with_rows
def _supplied(rows): ...


class _Unreadable:
    """From Python 3.14 reading a signature evaluates its annotations: ``df: pd.DataFrame`` raises when pandas is
    imported for the type checker alone."""
    @property
    def __signature__(self):
        raise NameError("name 'pd' is not defined")

    def __call__(self): ...


@pytest.mark.parametrize("function", [
    lambda: None, lambda rows=(): None, lambda *args, **kwargs: None, _supplied, functools.partial(_two, [], 10), dict,
    _Unreadable(),
], ids=["none", "default", "variadic", "a decorator supplies it", "partial", "a builtin with no signature",
        "a signature that raises"])
def test_a_function_that_runs_without_arguments_is_no_warning(function):
    dag = _one_task(function)
    assert _warnings(dag) == []
    assert [r.status for r in run(dag).task_results] == ["success"]


def test_a_task_without_a_function_is_no_warning():
    dag = DAG("orders-etl", schedule="@daily")
    dag.add_task(Task(task_id="transform", arn=ARN))
    assert _warnings(dag) == []


# ── where the warnings show ─────────────────────────────────────────────────

PIPELINE = f'''
from polyris import DAG, task

with DAG("orders-etl", schedule="@daily") as dag:
    @task.sfn(arn="{ARN}")
    def extract(): ...

    @task.sfn(arn="{ARN}")
    def transform(rows): ...

    transform(extract())
'''


@pytest.fixture
def validate(tmp_path, monkeypatch, capsys):
    """``polyris-validate`` with the given options, over one pipeline folder: its exit code and what it prints."""
    folder = tmp_path / "orders-etl"
    folder.mkdir()
    (folder / "dag.py").write_text(PIPELINE)

    def command(*options: str):
        monkeypatch.chdir(tmp_path if "--all" in options else folder)
        monkeypatch.setattr(sys, "argv", ["polyris-validate", *options])
        with pytest.raises(SystemExit) as exit_:
            main()
        return exit_.value.code, capsys.readouterr().out
    return command


def test_validate_shows_a_warning_without_v_and_the_file_stays_valid(validate):
    code, out = validate()
    assert code == 0
    assert "⚠️  Task 'transform': nothing passes 'rows'" in out and "✅ Valid: dag.py" in out


def test_validate_all_shows_the_warning_with_its_file_and_counts_it(validate):
    code, out = validate("--all")
    assert code == 0
    assert "orders-etl/dag.py: Task 'transform': nothing passes 'rows'" in out
    assert "Validated 1 pipeline(s) — 1 warning(s)" in out and "no issues" not in out


@pytest.mark.parametrize("options", [("--json",), ("--json", "-v"), ("--all", "--json")])
def test_json_lists_the_warning(validate, options):
    code, out = validate(*options)
    assert code == 0
    [warning] = json.loads(out)["warnings"]
    assert "Task 'transform': nothing passes 'rows'" in warning


def test_deploy_prints_the_same_warning(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")  # no credentials anywhere, so it stops before AWS
    with pytest.raises(SystemExit):
        deploy_pipeline(_one_task(lambda rows: None), dry_run=True)
    assert "⚠️  orders-etl: Task 'transform': nothing passes 'rows'" in capsys.readouterr().out
