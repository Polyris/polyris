"""``>>`` and ``<<`` connect an operand in full or refuse it, and an argument is searched for tasks (``polyris/wiring.py``).

Each class once decided for itself what it could connect and passed over the rest. ``[a(), b()] >> c``, where
``c`` is a Glue step or lacks its brackets, connected nothing, and ``polyris-validate`` called it valid: the three
started together.
"""
import itertools
from collections import deque

import pytest

from polyris import DAG, TaskGroup, chain, cross_downstream, task
from polyris.helpers import Label
from polyris.steps import AthenaTask, ECSTask, GlueTask, LambdaTask, SNSTask
from polyris.validation import validate_asl_from_dag

SNS = "arn:aws:sns:us-east-1:123456789012:orders"


def _task(name):
    return task.lambda_function(function_name=f"fn-{name}", task_id=name)(lambda *a, **k: None)


def _glue(name):
    return GlueTask(step_id=name, job_name=f"job-{name}")


def _group(name, fill):
    with TaskGroup(name, prefix_group_id=False) as group:
        fill()
    return group


#: What can stand next to the operators: how it is written, what waits for its upstream, what its downstream waits for.
OPERANDS = {
    "a called task": lambda n: (_task(n)(), [n], [n]),
    "a task without brackets": lambda n: (_task(n), [n], [n]),
    "a Glue step": lambda n: (_glue(n), [n], [n]),
    "a Lambda step": lambda n: (LambdaTask(step_id=n, function_arn="arn:aws:lambda:us-east-1:123456789012:function:f"), [n], [n]),
    "an Athena step": lambda n: (AthenaTask(step_id=n, query_string="SELECT 1", database="db", output_location="s3://out/"), [n], [n]),
    "an ECS step": lambda n: (ECSTask(step_id=n, cluster="c", task_definition="t", subnets=["subnet-1"]), [n], [n]),
    "a group": lambda n: (_group(n, lambda: (_task(f"{n}1")() >> _task(f"{n}2")(), _task(f"{n}3")())), [f"{n}1", f"{n}3"], [f"{n}2", f"{n}3"]),
    "a group from step to step": lambda n: (_group(n, lambda: _glue(f"{n}1") >> _task(f"{n}2")() >> _glue(f"{n}3")), [f"{n}1"], [f"{n}3"]),
    "a group with a group inside": lambda n: (_group(n, lambda: (_task(f"{n}1")(), _group(f"{n}-in", lambda: _task(f"{n}2")()))), [f"{n}1", f"{n}2"], [f"{n}1", f"{n}2"]),
    "a list of called tasks": lambda n: ([_task(f"{n}1")(), _task(f"{n}2")()], [f"{n}1", f"{n}2"], [f"{n}1", f"{n}2"]),
    "a list of tasks without brackets": lambda n: ([_task(f"{n}1"), _task(f"{n}2")], [f"{n}1", f"{n}2"], [f"{n}1", f"{n}2"]),
    "a list of everything": lambda n: ([_task(f"{n}1")(), _task(f"{n}2"), _glue(f"{n}3"), _group(f"{n}-in", lambda: _task(f"{n}4")()), [_task(f"{n}5")()]],
                                       [f"{n}{i}" for i in range(1, 6)], [f"{n}{i}" for i in range(1, 6)]),
}
LISTS = {kind for kind in OPERANDS if kind.startswith("a list")}


def _edges(dag):
    return {(dep.node_id, node.node_id) for node in [*dag.tasks, *dag.steps] for dep in node.dependencies}


def _between(dag, inside):
    """The connections that the operator made: those inside a group were there before it."""
    return _edges(dag) - inside


@pytest.mark.parametrize("right", OPERANDS)
@pytest.mark.parametrize("left", OPERANDS)
def test_an_operand_is_connected_in_full_whatever_stands_on_the_other_side(left, right):
    if left in LISTS and right in LISTS:
        pytest.skip("Python gives a list neither operator: see test_two_lists_are_refused")
    for operator in (">>", "<<"):
        with DAG("orders", schedule=None) as dag:
            (a, a_begins, a_ends), (b, b_begins, b_ends) = OPERANDS[left]("a"), OPERANDS[right]("b")
            inside = _edges(dag)
            result = a >> b if operator == ">>" else a << b
        expected = itertools.product(a_ends, b_begins) if operator == ">>" else itertools.product(b_ends, a_begins)
        assert _between(dag, inside) == set(expected), operator
        assert result is b  # so that a chain goes on from it


@pytest.mark.parametrize("junk", [None, "orders", 3, {"a": 1}, object(), ("a",), lambda: None])
@pytest.mark.parametrize("kind", OPERANDS)
def test_anything_else_is_refused_and_connects_nothing(kind, junk):
    with DAG("orders", schedule=None) as dag:
        operand, _, _ = OPERANDS[kind]("a")
        good = _task("good")()
        before = _edges(dag)
        for wire in (lambda: operand >> junk, lambda: operand << junk, lambda: junk >> operand, lambda: junk << operand,
                     lambda: operand >> (good, junk), lambda: (good,) >> operand):
            with pytest.raises(TypeError):
                wire()
        if kind not in LISTS:
            for wire in (lambda: operand >> [good, junk], lambda: operand << [good, junk],
                         lambda: [good, junk] >> operand, lambda: [good, junk] << operand):
                with pytest.raises(TypeError, match="this list holds"):
                    wire()
    assert _edges(dag) == before  # the good item of the list is not connected either


def test_two_lists_are_refused():
    with DAG("orders", schedule=None) as dag:
        ups, downs = [_task("a")()], [_task("b")()]
        for wire in (lambda: ups >> downs, lambda: downs << ups):
            with pytest.raises(TypeError):
                wire()
    assert _edges(dag) == set()


@pytest.mark.parametrize("kind", OPERANDS)
def test_a_label_stands_between_any_two(kind):
    for way in (">>", "<<"):
        with DAG("orders", schedule=None) as dag:
            (a, _, a_ends), b = OPERANDS[kind]("a"), _task("b")()
            inside = _edges(dag)
            if way == ">>":
                a >> Label("when ready") >> b
            else:
                b << Label("when ready") << a
        assert _between(dag, inside) == {(name, "b") for name in a_ends}, way


def test_two_labels_in_a_row_stand_between_two_tasks():
    for way in (">>", "<<"):
        with DAG("orders", schedule=None) as dag:
            a, b = _task("a")(), _task("b")()
            if way == ">>":
                a >> Label("ready") >> Label("checked") >> b
            else:
                b << Label("checked") << Label("ready") << a
        assert _edges(dag) == {("a", "b")}, way


@pytest.mark.parametrize("hold", [
    lambda up: ((up,), {}), lambda up: ((), {"orders": up}), lambda up: (([up],), {}), lambda up: (((up,),), {}),
    lambda up: (({"orders": up},), {}), lambda up: (({up: "orders"},), {}), lambda up: (({up},), {}),
    lambda up: ((frozenset([up]),), {}), lambda up: ((deque([up]),), {}), lambda up: (({"orders": up}.values(),), {}),
    lambda up: ((each for each in [up]), {}), lambda up: ((zip([up], "o"),), {}),
    lambda up: (([[{"orders": (up, 5)}], "a string"],), {}),
], ids=["itself", "by name", "in a list", "in a tuple", "in a dict", "as a key", "in a set", "in a frozenset",
        "in a deque", "in a view of a dict", "in a generator", "in a zip", "deep inside"])
@pytest.mark.parametrize("kind", [kind for kind in OPERANDS if kind not in LISTS])
def test_a_task_waits_for_every_task_and_step_that_its_arguments_hold(kind, hold):
    with DAG("orders", schedule=None) as dag:
        up, _, ends = OPERANDS[kind]("a")
        args, kwargs = hold(up)
        _task("load")(*args, **kwargs)
    assert {dep.node_id for dep in dag.get_task("load").dependencies} == set(ends)


def test_a_generator_is_an_argument_as_a_list_is():
    with DAG("orders", schedule=None) as dag:
        _task("aggregate")(_task(f"extract_{name}")() for name in ("eu", "us"))
    assert [dep.node_id for dep in dag.get_task("aggregate").dependencies] == ["extract_eu", "extract_us"]


def test_an_output_is_its_task_and_other_arguments_say_nothing():
    with DAG("orders", schedule=None) as dag:
        _task("load")(_task("extract")().output, "s3://bucket/key", 5, None, ["a", {"b": 1}], limit=10)
    assert [dep.node_id for dep in dag.get_task("load").dependencies] == ["extract"]


def test_chain_and_cross_downstream_take_steps_groups_and_tasks_without_brackets():
    with DAG("orders", schedule=None) as dag:
        chain(_task("a"), [_task("b")(), _glue("c")], _task("d"), _group("g", lambda: _glue("e")), _task("f")())
        cross_downstream([_task("x"), _glue("y")], [_task("z")(), _glue("w")])
    assert _edges(dag) == {("a", "b"), ("a", "c"), ("b", "d"), ("c", "d"), ("d", "e"), ("e", "f"),
                           ("x", "z"), ("x", "w"), ("y", "z"), ("y", "w")}


def test_cross_downstream_takes_generators():
    with DAG("orders", schedule=None) as dag:
        cross_downstream((_task(n)() for n in "ab"), (_task(n)() for n in "cd"))
    assert _edges(dag) == {("a", "c"), ("a", "d"), ("b", "c"), ("b", "d")}


def test_chain_refuses_an_empty_list_between_two_others():
    with DAG("orders", schedule=None) as dag:
        a, b = _task("a")(), _task("b")()
        with pytest.raises(ValueError, match="empty list"):
            chain(a, [], b)
        assert _edges(dag) == set()
        chain([], a, b, [], [])  # at either end nothing is cut
        chain([], [])
    assert _edges(dag) == {("a", "b")}


def test_a_group_holds_the_tasks_called_in_it_too():
    """The usual way to write a file for Airflow: the tasks first, and the groups where they are called. The
    group held none of them, so all of them started together, and polyris-validate called it valid."""
    with DAG("orders", schedule=None) as dag:
        extract, clean, load, report, check = (_task(n) for n in ("extract", "clean", "load", "report", "check"))
        with TaskGroup("warehouse") as warehouse:
            load(clean())
            _task("count")() >> check()
        extract() >> warehouse >> report()
    assert _edges(dag) == {("clean", "load"), ("warehouse.count", "check"), ("extract", "clean"),
                           ("extract", "warehouse.count"), ("load", "report"), ("check", "report")}


@pytest.mark.parametrize("named", [lambda t: t(), lambda t: t], ids=["called", "by name"])
def test_a_task_belongs_to_the_group_it_is_defined_in_or_else_first_used_in(named):
    """Using it again only names it. Each use once put it into the group open then, and these files, whose graphs
    were right, got a circle or one more wait."""
    with DAG("defined in a group, named in the next", schedule=None) as dag:
        with TaskGroup("extract") as extract:
            orders = _task("orders")
            orders()
        with TaskGroup("transform") as transform:
            _task("clean")(named(orders))
        extract >> transform >> _task("load")()
    assert _edges(dag) == {("extract.orders", "transform.clean"), ("transform.clean", "load")}

    with DAG("first used in one group, named in another", schedule=None) as dag:
        x, a, b, gate = (_task(name) for name in ("x", "a", "b", "gate"))
        with TaskGroup("g1") as g1:
            a(named(x))
        with TaskGroup("g2") as g2:
            b(named(x))
        g1 >> g2
        gate() >> g2
    assert _edges(dag) == {("x", "a"), ("x", "b"), ("a", "b"), ("gate", "b")}

    with DAG("first used outside", schedule=None) as dag:
        x, check, b = (_task(name) for name in ("x", "check", "b"))
        named(x) >> check()
        with TaskGroup("g") as g:
            b(named(x))
        check() >> g
    assert _edges(dag) == {("x", "check"), ("x", "b"), ("check", "b")}


def test_tasks_named_in_a_group_without_brackets_belong_to_it_too():
    with DAG("orders", schedule=None) as dag:
        extract, clean, load, report = (_task(n) for n in ("extract", "clean", "load", "report"))
        with TaskGroup("warehouse") as warehouse:
            clean >> load
        extract >> warehouse >> report
    assert _edges(dag) == {("extract", "clean"), ("clean", "load"), ("load", "report")}


def test_an_open_file_and_an_endless_iterator_say_nothing(tmp_path):
    (tmp_path / "orders.sql").write_text("select 1")
    with DAG("orders", schedule=None) as dag, open(tmp_path / "orders.sql") as query:
        _task("load")(query, itertools.count())
        assert query.read() == "select 1"
    assert _edges(dag) == set()


def test_a_group_that_holds_nothing_is_refused():
    with DAG("orders", schedule=None) as dag:
        a, load = _task("a")(), _task("load")
        for empty in (_group("g", lambda: None), _group("h", lambda: SNSTask(step_id="n", topic_arn=SNS, message="m"))):
            for wire in (lambda: a >> empty, lambda: empty >> a, lambda: a << empty, lambda: [a, empty] >> load, lambda: load(empty)):
                with pytest.raises(ValueError, match="holds no task"):
                    wire()
    assert _edges(dag) == set()


def test_groups_entered_inside_each_other_hold_each_row_once():
    with DAG("orders", schedule=None):
        with TaskGroup("g", prefix_group_id=False) as g:
            _task("a")()
            with TaskGroup("h", prefix_group_id=False) as h, g:
                _task("b")()
        assert [row.node_id for row in g.roots] == ["a", "b"] and [row.node_id for row in h.leaves] == ["a", "b"]


def test_a_direct_step_in_a_group_has_no_place_in_the_order():
    """It is a branch of its own, and takes no dependencies: connected, it would make the pipeline invalid."""
    with DAG("orders", schedule=None) as dag:
        group = _group("g", lambda: (_task("a")(), SNSTask(step_id="notify", topic_arn=SNS, message="started")))
        _task("before")() >> group >> _task("after")()
    assert _edges(dag) == {("before", "a"), ("a", "after")}
    assert validate_asl_from_dag(dag)[:2] == (True, [])


def test_a_step_in_a_group_keeps_its_own_id():
    with DAG("orders", schedule=None) as dag:
        with TaskGroup("extract") as extract:
            _task("orders")() >> _glue("clean")
        extract >> _task("load")()
    assert [t.task_id for t in dag.tasks] == ["extract.orders", "load"]
    assert _edges(dag) == {("extract.orders", "clean"), ("clean", "load")}


def test_a_group_entered_again_counts_its_rows_once():
    with DAG("orders", schedule=None) as dag:
        with TaskGroup("outer", prefix_group_id=False) as outer:
            with TaskGroup("inner", prefix_group_id=False) as inner:
                _task("a")()
            with inner:
                _task("b")()
        outer >> _task("load")()
    assert [dep.node_id for dep in dag.get_task("load").dependencies] == ["a", "b"]
