"""A pipeline whose dependencies cannot run is refused by every command that checks one.

polyris-validate said "Valid" of two tasks that depend on each other, and polyris-deploy uses the
same check: the tasks waited for each other until a timeout or an operator ended them. Only
polyris-local sorted the graph, and it left the steps out: a Glue, Lambda, Athena or ECS step runs
as a row with dependencies, as a task does, so a circle can pass through one.
"""
import pytest

from polyris import DAG, deploy, task
from polyris.local import dry_run, run, validate
from polyris.steps import GlueTask, LambdaTask
from polyris.validation import main, validate_asl_from_dag

ARN = "arn:aws:lambda:us-east-1:123456789012:function"

DAG_FILE = """
from polyris import DAG, task

with DAG("loop", schedule="@daily") as dag:
    @task.lambda_function(function_name="a")
    def extract(): pass

    @task.lambda_function(function_name="b")
    def load(): pass

    first, second = extract(), load()
    first >> second
    second >> first
"""


def _pipeline(*edges, tasks=("a", "b", "c"), steps=()):
    """A pipeline of Lambda tasks and of steps, half of them Glue, with the edges given by name."""
    with DAG("loop", schedule=None) as dag:
        made = {name: task.lambda_function(function_name=f"fn-{name}", task_id=name)(lambda: None)() for name in tasks}
        for number, name in enumerate(steps):
            made[name] = (GlueTask(step_id=name, job_name=f"job-{name}") if number % 2 else
                          LambdaTask(step_id=name, function_arn=f"{ARN}:{name}"))
    for upstream, downstream in edges:
        made[upstream] >> made[downstream]
    return dag


CIRCLES = [
    pytest.param([("a", "b"), ("b", "a")], {"a", "b"}, id="two tasks"),
    pytest.param([("a", "b"), ("b", "c"), ("c", "a")], {"a", "b", "c"}, id="three tasks"),
    pytest.param([("a", "a")], {"a"}, id="a task and itself"),
    pytest.param([("a", "s"), ("s", "a")], {"a", "s"}, id="a task and a step"),
    pytest.param([("a", "s"), ("s", "b"), ("b", "a")], {"a", "s", "b"}, id="two tasks through a step"),
    pytest.param([("s", "t"), ("t", "s")], {"s", "t"}, id="two steps"),
    pytest.param([("s", "s")], {"s"}, id="a step and itself"),
    pytest.param([("a", "b"), ("b", "c"), ("c", "b")], {"b", "c"}, id="behind a task outside it"),
]


@pytest.mark.parametrize(("edges", "circle"), CIRCLES)
def test_a_circle_is_refused_and_named(edges, circle):
    valid, errors, _ = validate_asl_from_dag(_pipeline(*edges, steps=("s", "t")))
    assert not valid
    [error] = errors
    assert error.startswith("Cycle detected in DAG: ")
    assert set(error.removeprefix("Cycle detected in DAG: ").split(" -> ")) == circle


def test_a_circle_reads_in_the_direction_of_the_arrows():
    dag = _pipeline(("extract", "transform"), ("transform", "load"), ("load", "extract"),
                    tasks=("extract", "transform", "load"))
    _, errors, _ = validate_asl_from_dag(dag)
    assert errors == ["Cycle detected in DAG: extract -> transform -> load -> extract"]


@pytest.mark.parametrize("edges", [
    [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")],
    [("a", "s"), ("a", "t"), ("s", "b"), ("t", "b"), ("b", "c"), ("c", "d")],
])
def test_two_ways_to_a_task_are_no_circle(edges):
    assert validate_asl_from_dag(_pipeline(*edges, tasks="abcd", steps=("s", "t")))[:2] == (True, [])


def test_a_circle_entered_through_one_success_is_refused_too():
    """Its run does finish, since the rule starts ``b`` before ``c`` has run; but it declares a wait that never happens."""
    dag = _pipeline(("a", "b"), ("b", "c"), ("c", "b"))
    dag.get_task("b").trigger_rule = "one_success"
    valid, [error], _ = validate_asl_from_dag(dag)
    assert not valid and error.startswith("Cycle detected in DAG: ")


@pytest.mark.parametrize(("make", "named"), [
    (lambda: task.lambda_function(function_name="x", task_id="foreign")(lambda: None)(), "foreign"),
    (lambda: LambdaTask(step_id="foreign-step", function_arn=f"{ARN}:x"), "foreign-step"),
], ids=["a task", "a step"])
@pytest.mark.parametrize(("dependant", "said"), [("a", "Task 'a'"), ("s", "Step 's'")])
def test_a_dependency_on_another_dags_work_is_refused(make, named, dependant, said):
    with DAG("other", schedule=None):
        outside = make()
    dag = _pipeline(tasks=("a",), steps=("s",))
    mine = {**{t.task_id: t for t in dag.tasks}, **{s.step_id: s for s in dag.steps}}
    mine[dependant]._add_dependency(getattr(outside, "task", outside))
    valid, errors, _ = validate_asl_from_dag(dag)
    assert not valid
    assert errors == [f"{said} depends on '{named}' which is not registered in this DAG"]


@pytest.mark.parametrize("flags", [[], ["-v"], ["--test"]])
def test_polyris_validate_fails_on_a_circle_and_prints_it(tmp_path, monkeypatch, capsys, flags):
    (tmp_path / "dag.py").write_text(DAG_FILE)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["polyris-validate", *flags])
    with pytest.raises(SystemExit) as exit_:
        main()
    assert exit_.value.code == 1
    assert "Cycle detected in DAG" in capsys.readouterr().out


def test_polyris_deploy_refuses_a_circle_before_any_aws_call(mocker, capsys):
    boto = mocker.patch("polyris.deploy.boto3")
    with pytest.raises(SystemExit) as exit_:
        deploy.deploy_pipeline(_pipeline(("a", "b"), ("b", "a")))
    assert exit_.value.code == 1
    assert "Cycle detected in DAG" in capsys.readouterr().out
    boto.Session.assert_not_called()


@pytest.mark.parametrize("edges", [[("a", "b"), ("b", "a")], [("a", "s"), ("s", "a")]], ids=["tasks", "a step"])
def test_every_mode_of_polyris_local_says_why_once(capsys, edges):
    dag = _pipeline(*edges, steps=("s",))
    for mode in (lambda: validate(dag)["valid"], lambda: dry_run(dag)["valid"], lambda: run(dag).status == "success"):
        assert not mode()
        assert capsys.readouterr().out.count("Cycle detected in DAG") == 1


def test_a_task_after_a_step_comes_after_the_tasks_before_that_step():
    dag = _pipeline(("c", "s"), ("s", "a"), ("a", "b"), steps=("s",))
    assert [t.task_id for t in dag.topological_sort()] == ["c", "a", "b"]
