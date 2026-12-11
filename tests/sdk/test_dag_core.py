"""DAG-object tests — scheduling, graph methods.

Drives ``polyris.dag.DAG`` directly (CLAUDE.md #13):

  - ``__post_init__`` behaviour: the ``schedule_interval`` alias and
    ``trigger_assets`` → asset schedule.
  - Graph methods: ``topological_sort`` (ordering + cycle detection),
    ``roots``, ``leaves``, ``get_task`` / ``task_dict``.
  - The ``test()`` / ``cli()`` helpers.
"""
from __future__ import annotations

import sys
import pytest

from polyris import DAG, Task, task, Asset

ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:test"


def _chain():
    """a >> b >> c; returns (dag, a, b, c) as Task objects."""
    with DAG("dag_chain", schedule=None) as dag:
        @task.sfn(arn=ARN)
        def a():
            pass

        @task.sfn(arn=ARN)
        def b():
            pass

        @task.sfn(arn=ARN)
        def c():
            pass

        a() >> b() >> c()
    return dag, a, b, c


# ============================================================ #
# scheduling (__post_init__)
# ============================================================ #
class TestScheduling:
    def test_schedule_interval_alias(self):
        dag = DAG("d", schedule_interval="rate(1 hour)")
        assert dag.schedule == "rate(1 hour)"
        assert dag.is_asset_triggered is False

    def test_trigger_assets_any_makes_asset_triggered(self):
        dag = DAG("d", trigger_assets=[Asset("ns/x")], trigger_mode="any")
        assert dag.is_asset_triggered is True
        assert "ns/x" in str(dag.asset_schedule_info)

    def test_trigger_assets_all_is_default(self):
        dag = DAG("d", trigger_assets=[Asset("ns/x"), Asset("ns/y")])
        assert dag.is_asset_triggered is True
        info = str(dag.asset_schedule_info)
        assert "ns/x" in info and "ns/y" in info

    def test_asset_schedule_via_single_asset(self):
        dag = DAG("d", schedule=Asset("ns/z"))
        assert dag.is_asset_triggered is True

    def test_asset_schedule_via_bare_asset_ref(self):
        """Regression test: `schedule=asset.within(hours=N)` (no list, no
        plain Asset) previously fell through every type-check in both
        DAG.__post_init__'s local check and normalize_asset_schedule itself,
        leaving is_asset_triggered False and _eventbridge_schedule None —
        a pipeline with no trigger mechanism at all, deployed silently."""
        dag = DAG("d", schedule=Asset("ns/z").within(hours=6))
        assert dag.is_asset_triggered is True
        assert dag._eventbridge_schedule is None
        assert dag.asset_schedule_info == {
            "operator": "AND",
            "assets": [{"asset_name": "ns/z", "freshness_hours": 6}],
        }

    def test_asset_schedule_via_bare_consecutive_ref(self):
        dag = DAG("d", schedule=Asset("ns/z").consecutive(days=3))
        assert dag.is_asset_triggered is True

    def test_invalid_schedule_type_raises(self):
        """Regression: non-str, non-Asset schedule types must raise immediately.

        Previously a timedelta/int/tuple/empty-list fell through both branches
        in __post_init__ leaving _asset_schedule=None and
        _eventbridge_schedule=None — the pipeline deployed but never ran.
        """
        import datetime
        with pytest.raises(TypeError, match="schedule"):
            DAG("d", schedule=datetime.timedelta(hours=1))

    def test_invalid_schedule_int_raises(self):
        with pytest.raises(TypeError, match="schedule"):
            DAG("d", schedule=42)

    def test_invalid_schedule_empty_list_raises(self):
        with pytest.raises(TypeError, match="schedule"):
            DAG("d", schedule=[])

    def test_a_bare_cron_is_refused_with_the_eventbridge_form(self):
        """EventBridge Scheduler takes cron(...), rate(...) or at(...) only: "0 9 * * MON-FRI"
        passed validation and failed the deploy (the docs audit after 1.3)."""
        with pytest.raises(ValueError, match=r"cron\(0 9 \? \* MON-FRI \*\)"):
            DAG("weekdays", schedule="0 9 * * MON-FRI")

    def test_a_schedule_is_kept_without_its_spaces(self):
        """" cron(...)" passed the check and failed the deploy (the break review of the docs audit)."""
        dag = DAG("p", schedule=" cron(0 9 ? * MON-FRI *) ")
        assert dag.schedule == dag._eventbridge_schedule == "cron(0 9 ? * MON-FRI *)"

    def test_eventbridge_expressions_pass_as_written(self):
        for expression in ("cron(0 9 ? * MON-FRI *)", "rate(6 hours)", "at(2026-12-01T09:00:00)"):
            assert DAG("p", schedule=expression)._eventbridge_schedule == expression

    def test_none_schedule_is_valid(self):
        """schedule=None means manually-triggered — must not raise."""
        dag = DAG("d", schedule=None)
        assert dag.is_asset_triggered is False
        assert dag._eventbridge_schedule is None

    @pytest.mark.parametrize("schedule, expression", [
        ("@daily", "cron(0 0 * * ? *)"), ("rate(6 hours)", "rate(6 hours)"),
        ("@once", None), (None, None), ("asset", None)])
    def test_only_a_time_schedule_has_an_expression(self, schedule, expression):
        """@once stands for no expression: its pipeline has no schedule, as one with schedule=None. Deploy read
        dag.schedule and gave it a schedule with a null expression (the review of the code defects)."""
        schedule = Asset("ns/z") if schedule == "asset" else schedule
        assert DAG("d", schedule=schedule).schedule_expression == expression

    def test_invalid_trigger_mode_raises(self):
        """B-17: trigger_mode must be 'all' or 'any'; anything else silently
        defaulted to 'all' behaviour before this fix."""
        with pytest.raises(ValueError, match="trigger_mode"):
            DAG("d", trigger_assets=[Asset("ns/x")], trigger_mode="ANY")

    def test_asset_schedule_list_with_ref_as_first_element(self):
        """Regression test: DAG.__post_init__ previously only inspected
        `schedule[0]`'s type to decide is_asset_based for a list, and only
        recognized Asset/AssetAll/AssetAny there — an AssetRef in the first
        position (e.g. `schedule=[asset_a.within(hours=1), asset_b]`) was
        invisible to that check, even though the identical list with the
        plain Asset first (`[asset_b, asset_a.within(hours=1)]`) worked
        correctly — an entirely arbitrary, unexplainable distinction from
        the user's point of view. Fixed by delegating to
        normalize_asset_schedule as the single source of truth instead of
        re-implementing a narrower, position-sensitive check."""
        dag = DAG("d", schedule=[Asset("ns/a").within(hours=1), Asset("ns/b")])
        assert dag.is_asset_triggered is True
        assert dag._eventbridge_schedule is None


# ============================================================ #
# graph methods
# ============================================================ #
class TestDuplicateTaskId:
    """Regression tests for B-1: duplicate task_id must be caught at add_task time."""

    def test_duplicate_task_id_raises_immediately(self):
        with pytest.raises(ValueError, match="Duplicate task_id"):
            with DAG("dag_dup", schedule=None):
                @task.sfn(arn=ARN)
                def a():
                    pass

                @task.sfn(arn=ARN)
                def a():  # noqa: F811 — intentional redefinition for test
                    pass

                a()
                a()

    def test_duplicate_task_id_error_names_the_id(self):
        with pytest.raises(ValueError, match="my_task"):
            with DAG("dag_dup2", schedule=None):
                @task.sfn(arn=ARN, task_id="my_task")
                def first():
                    pass

                @task.sfn(arn=ARN, task_id="my_task")
                def second():
                    pass

                first()
                second()

    def test_same_task_object_added_twice_is_idempotent(self):
        """Adding the exact same Task object twice must NOT raise — idempotency."""
        with DAG("dag_idem", schedule=None) as dag:
            @task.sfn(arn=ARN)
            def a():
                pass

            ai = a()
            dag.add_task(ai.task)  # second add of the same object

        assert len(dag.tasks) == 1

    def test_duplicate_task_id_within_task_group_raises(self):
        """Regression: two tasks with the same name in one TaskGroup must raise.

        Previously the duplicate check ran before task_group.add_task applied
        the group prefix, so both tasks registered as 'a' → passed the check →
        then both were renamed to 'group.a', silently producing two tasks with
        the same id in dag.tasks.
        """
        from polyris.task_group import TaskGroup
        with pytest.raises(ValueError, match="Duplicate task_id"):
            with DAG("dag_dup_grp", schedule=None):
                with TaskGroup("grp"):
                    @task.sfn(arn=ARN)
                    def a():
                        pass

                    @task.sfn(arn=ARN)
                    def a():  # noqa: F811
                        pass

    def test_task_with_same_prefixed_id_as_existing_group_task_raises(self):
        """A task outside a group whose explicit task_id collides with an already-prefixed
        group task must raise — caught by dag.add_task since the prefixed id is already
        in task_dict when the outside task is added."""
        from polyris.task_group import TaskGroup
        with pytest.raises(ValueError, match="Duplicate task_id"):
            with DAG("dag_dup_cross", schedule=None):
                with TaskGroup("grp"):
                    @task.sfn(arn=ARN)
                    def clash():
                        pass

                @task.sfn(arn=ARN, task_id="grp.clash")
                def second():
                    pass


# ============================================================ #
# graph methods
# ============================================================ #
class TestGraphMethods:
    def test_topological_sort_orders_deps_first(self):
        dag, a, b, c = _chain()
        order = [t.task_id for t in dag.topological_sort()]
        assert order.index("a") < order.index("b") < order.index("c")

    def test_topological_sort_detects_cycle(self):
        with DAG("dag_cycle", schedule=None) as dag:
            @task.sfn(arn=ARN)
            def a():
                pass

            @task.sfn(arn=ARN)
            def b():
                pass

            ai, bi = a(), b()
            ai >> bi
            bi >> ai  # close the loop
        with pytest.raises(ValueError, match="Cycle detected"):
            dag.topological_sort()

    def test_topological_sort_rejects_unregistered_dependency(self):
        with DAG("dag_unreg", schedule=None) as dag:
            @task.sfn(arn=ARN)
            def a():
                pass

            ai = a()

        @task.sfn(arn=ARN)
        def orphan():
            pass

        ai.task._add_dependency(orphan)  # a Task never added to the DAG
        with pytest.raises(ValueError, match="not added to this DAG"):
            dag.topological_sort()

    def test_plain_args_are_not_dependencies(self):
        with DAG("dag_plain", schedule=None):
            @task.sfn(arn=ARN)
            def a(x, y):
                pass

            ai = a("literal", 42)  # plain values, not XComArg / TaskInstance

        assert ai.task.dependencies == []

    def test_double_wiring_deduplicates_dependency(self):
        """_add_dependency must be idempotent: wiring the same edge twice must
        not produce a duplicate in dependencies or _dependency_set."""
        with DAG("dag_dedup", schedule=None):
            @task.sfn(arn=ARN)
            def a():
                pass

            @task.sfn(arn=ARN)
            def b():
                pass

            ai, bi = a(), b()
            ai >> bi
            ai >> bi  # second wire — must be a no-op

        assert len(bi.task.dependencies) == 1
        assert len(bi.task._dependency_set) == 1

    def test_roots_have_no_task_deps(self):
        dag, a, b, c = _chain()
        assert [t.task_id for t in dag.roots()] == ["a"]

    def test_leaves_have_no_downstream(self):
        dag, a, b, c = _chain()
        assert [t.task_id for t in dag.leaves()] == ["c"]

    def test_get_task_hit_and_miss(self):
        dag, a, b, c = _chain()
        assert dag.get_task("a") is a
        assert dag.get_task("does-not-exist") is None

    def test_task_dict_maps_ids(self):
        dag, a, b, c = _chain()
        assert set(dag.task_dict.keys()) == {"a", "b", "c"}

    def test_topological_sort_skips_already_processed_task(self):
        # When self.tasks lists B before A and B depends on A, the outer loop
        # processes B first (which pulls A in as a dep), so when the outer loop
        # later reaches A it is already state==2 and is skipped via `continue`.
        dag = DAG("dag_skip", schedule=None)
        a = Task(task_id="a", arn=ARN)
        b = Task(task_id="b", arn=ARN)
        b._add_dependency(a)
        dag.tasks = [b, a]
        order = dag.topological_sort()
        assert [t.task_id for t in order] == ["a", "b"]

    def test_topological_sort_survives_deep_chain(self):
        # Prove the iterative implementation does not hit Python's recursion
        # limit by explicitly lowering it below the chain depth.  The recursive
        # version would raise RecursionError at ~limit frames; the iterative
        # version adds O(1) frames regardless of chain length.
        n = 200
        dag = DAG("dag_deep", schedule=None)
        tasks = [Task(task_id=f"t{i}", arn=ARN) for i in range(n)]
        for i in range(1, n):
            tasks[i]._add_dependency(tasks[i - 1])
        # Reversed so the outer loop starts at t199 (the deepest leaf).
        # Forward order would let each node find its dep already processed
        # (max depth 2), hiding the recursion bug.  Reversed order forces a
        # full 200-frame DFS descent from t199 through t0, which the old
        # recursive implementation hits at setrecursionlimit(100).
        dag.tasks = list(reversed(tasks))
        old_limit = sys.getrecursionlimit()
        sys.setrecursionlimit(100)
        try:
            order = dag.topological_sort()
        finally:
            sys.setrecursionlimit(old_limit)
        assert len(order) == n
        assert order[0].task_id == "t0"
        assert order[-1].task_id == f"t{n - 1}"


# ============================================================ #
# DAG helpers
# ============================================================ #
class TestCompatHelpers:
    def test_cli_is_noop(self):
        dag, *_ = _chain()
        assert dag.cli() is None

    def test_test_runs_callables(self, capsys):
        dag, *_ = _chain()
        dag.test()
        out = capsys.readouterr().out
        assert "Testing DAG" in out

    def test_test_catches_callable_errors(self, capsys):
        with DAG("dag_boom", schedule=None) as dag:
            @task.sfn(arn=ARN)
            def boom():
                raise RuntimeError("kaboom")
            boom()
        dag.test()  # must not propagate — the runner catches and prints
        assert "Error" in capsys.readouterr().out


# ============================================================ #
# identity semantics — DAG must use identity, not value equality
# ============================================================ #

class TestDAGIdentity:
    """DAG objects must be hashable and use identity-based equality (B-2)."""

    def test_dag_is_hashable(self):
        dag = DAG("hash_check", schedule=None)
        assert hash(dag) is not None

    def test_dag_can_be_used_in_set(self):
        dag1 = DAG("dag_set_1", schedule=None)
        dag2 = DAG("dag_set_2", schedule=None)
        s = {dag1, dag2}
        assert len(s) == 2

    def test_two_dags_with_same_id_are_not_equal(self):
        dag1 = DAG("same_id", schedule=None)
        dag2 = DAG("same_id", schedule=None)
        assert dag1 is not dag2
        assert dag1 != dag2

    def test_same_dag_equals_itself(self):
        dag = DAG("self_eq", schedule=None)
        assert dag == dag
