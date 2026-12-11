"""Generator builder/render tests — ASCII rendering + rich-DAG serializers.

Pushes the remaining pure-logic in ``polyris.generators`` (CLAUDE.md #13):

  - ``render_dag_ascii``: empty/linear/convergent/trigger-rule rendering.
  - The wait_for / outlet / inlet serializers and the task-branch builders,
    exercised by generating ASL + DAG JSON for a DAG that uses every wait_for
    shape (Asset, ``.within``, ``.consecutive``, AND-group), enriched outlet
    metadata, ``skip_on_backfill`` and a non-default ``trigger_rule``.
"""
from __future__ import annotations

import json

from polyris import DAG, task, Asset, Column, types as t
from polyris.steps import GlueTask, LambdaTask, SNSTask
from polyris.generators import (
    render_dag_ascii,
    generate_step_function_json,
    generate_dag_json,
    generate_mermaid,
    validate_asl,
)

ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:test"


# ============================================================ #
# render_dag_ascii
# ============================================================ #
class TestRenderAscii:
    def test_empty_dag(self):
        with DAG("empty", schedule=None) as dag:
            pass
        assert render_dag_ascii(dag) == "  (empty DAG)"

    def test_linear_chain_renders_names_and_arrows(self):
        with DAG("chain", schedule=None) as dag:
            @task.sfn(arn=ARN)
            def extract():
                pass

            @task.sfn(arn=ARN)
            def load():
                pass

            extract() >> load()
        out = render_dag_ascii(dag)
        assert "DAG: chain" in out
        assert "Tasks: 2" in out
        assert "extract" in out and "load" in out
        assert "→" in out

    def test_convergence_section(self):
        with DAG("conv", schedule=None) as dag:
            @task.sfn(arn=ARN)
            def a():
                pass

            @task.sfn(arn=ARN)
            def b():
                pass

            @task.sfn(arn=ARN)
            def c():
                pass

            [a(), b()] >> c()
        out = render_dag_ascii(dag)
        assert "a + b ──→ c" in out

    def test_a_step_is_drawn_as_a_task_is(self):
        """``polyris-output --graph`` ended in an AttributeError on a pipeline with a Glue, Lambda, Athena or ECS step."""
        with DAG("orders", schedule=None) as dag:
            @task.sfn(arn=ARN)
            def extract():
                pass

            @task.sfn(arn=ARN)
            def load():
                pass

            clean = GlueTask(step_id="clean", job_name="clean-orders")
            enrich = LambdaTask(step_id="enrich", function_arn="arn:aws:lambda:us-east-1:123456789012:function:enrich")
            extract() >> [clean, enrich] >> load()
            SNSTask(step_id="notify", topic_arn="arn:aws:sns:us-east-1:123456789012:orders", message="started")
        out = render_dag_ascii(dag)
        assert "Tasks: 4" in out
        assert "extract  → clean    → load" in out
        assert "clean + enrich ──→ load" in out
        assert "notify" not in out  # a direct step: nothing comes before or after it

    def test_a_pipeline_that_waits_for_a_direct_step_is_drawn_without_it(self):
        """polyris-validate refuses it and says why; the graph of it was an error of Python's."""
        with DAG("orders", schedule=None) as dag:
            @task.sfn(arn=ARN, trigger_rule="all_done")
            def load():
                pass
            SNSTask(step_id="notify", topic_arn="arn:aws:sns:us-east-1:123456789012:orders", message="m") >> load()
        assert "  load ⟨all_done⟩\n" in render_dag_ascii(dag)

    def test_non_default_trigger_rule_is_annotated(self):
        with DAG("tr", schedule=None) as dag:
            @task.sfn(arn=ARN)
            def a():
                pass

            @task.sfn(arn=ARN, trigger_rule="all_done")
            def b():
                pass

            a() >> b()
        out = render_dag_ascii(dag)
        assert "trigger_rule=all_done" in out


# ============================================================ #
# rich-DAG serializers + builders
# ============================================================ #
def _rich_dag():
    orders = Asset(
        "shop/orders",
        schema=[Column("id", t.bigint())],
        description="Order facts",
        owner="data-team",
        tags=["pii"],
        freshness_hours=24,
        glue_table="analytics.orders",
    )
    inv = Asset("shop/inventory")
    catalog = Asset("shop/catalog")
    with DAG("rich", schedule=None) as dag:
        @task.sfn(
            arn=ARN,
            outlets=[orders],
            inlets=[inv],
            wait_for=[inv.within(hours=12), catalog, inv.consecutive(days=3), (inv & catalog)],
            trigger_rule="all_done",
            skip_on_backfill=True,
        )
        def build():
            pass
        build()
    return dag


class TestRichGeneration:
    def test_rich_dag_generates_valid_asl(self):
        asl = json.loads(generate_step_function_json(_rich_dag()))
        ok, errors, _ = validate_asl(asl)
        assert ok, errors

    def test_dag_json_carries_outlet_and_inlet(self):
        blob = json.dumps(generate_dag_json(_rich_dag()))
        # Enriched outlet metadata and the inlet surface in the DAG JSON.
        assert "shop/orders" in blob
        assert "shop/inventory" in blob
        assert "all_done" in blob  # the non-default trigger rule
        assert "skip_on_backfill" in blob

    def test_mermaid_on_asset_dag(self):
        out = generate_mermaid(_rich_dag())
        assert isinstance(out, str)

    def test_alias_subscription_assets_field_is_flat_strings(self):
        """WriteSubscription state must always store assets.S as a flat JSON list of strings.

        If AssetAlias is used in a multi-item schedule, normalize_asset_schedule wraps
        its members in AssetAny. AssetAll.to_dict() then produces a nested dict entry:
        [{"operator":"OR","assets":[...]}, ...]. Storing that nested form breaks EE
        assets.py (asset_status[dict] raises TypeError) and the SFN required_assets
        counting. The generator must call _flatten_asset_names instead of
        using asset_schedule["assets"] directly.
        """
        from polyris.assets import AssetAlias

        alias = AssetAlias(name="grp", assets=[Asset("ns/b"), Asset("ns/c")])
        with DAG("alias-sub-test", schedule=[Asset("ns/a"), alias]) as dag:
            @task.sfn(arn=ARN)
            def go(): pass
            go()

        asl = json.loads(generate_step_function_json(dag))
        sub_state = asl["States"]["Register_Asset_Subscriptions"]
        write_state = sub_state["ItemProcessor"]["States"]["WriteSubscription"]
        assets_json = write_state["Arguments"]["ExpressionAttributeValues"][":assets"]["S"]
        stored = json.loads(assets_json)
        assert all(isinstance(name, str) for name in stored), (
            f"assets.S contains non-string items: {stored!r}"
        )
        assert sorted(stored) == ["ns/a", "ns/b", "ns/c"]
