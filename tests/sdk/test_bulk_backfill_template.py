"""
SFN template contract tests for bulk_backfill.

These exist because unit tests against routes/backfill.py mocked
sfn.start_execution and never verified the actual SFN template's
behavior. The external reviewer correctly identified that:
  - MaxConcurrency was hardcoded to 5 (options.max_parallel ignored)
  - skip_tasks JSONata was broken (both branches returned [])
  - Check_If_Done state did not exist

These tests pin the template's contract so regressions surface in CI
before reaching production.
"""

import json
import re
from pathlib import Path

import pytest

TEMPLATE_PATH = Path(__file__).parent.parent.parent / "sam" / "sfn_templates" / "bulk_backfill" / "sfn.tpl.json"


@pytest.fixture(scope="module")
def template() -> dict:
    """Load the bulk-backfill SFN template once."""
    assert TEMPLATE_PATH.exists(), f"Missing: {TEMPLATE_PATH}"
    return json.loads(TEMPLATE_PATH.read_text())


def _inner_map(template) -> dict:
    """The inner per-partition Map (ADR #90 nested structure)."""
    return template["States"]["TierMap"]["ItemProcessor"]["States"]["PartitionMap"]


def _inner_states(template) -> dict:
    """States of the inner per-partition item processor."""
    return _inner_map(template)["ItemProcessor"]["States"]


def test_template_is_jsonata_mode(template):
    """The whole expression library below assumes JSONata mode."""
    assert template.get("QueryLanguage") == "JSONata"


def test_max_concurrency_is_dynamic_not_hardcoded(template):
    """MaxConcurrency must read from input.options.max_parallel.

    Regression for the bug where MaxConcurrency: 5 was hardcoded,
    silently ignoring user's max_parallel option from the API.
    """
    map_state = _inner_map(template)
    mc = map_state["MaxConcurrency"]
    # If it's an integer, the bug is back.
    assert not isinstance(mc, int), (
        f"MaxConcurrency is hardcoded to {mc}. Must be a JSONata expression "
        "reading from $states.input.options.max_parallel."
    )
    assert isinstance(mc, str)
    assert "$states.input.options.max_parallel" in mc, (
        f"MaxConcurrency expression must reference options.max_parallel; got: {mc}"
    )
    # JSONata expression syntax check
    assert mc.startswith("{%") and mc.endswith("%}"), (
        f"MaxConcurrency must use JSONata expression syntax: {mc}"
    )


def test_skip_tasks_reads_from_input(template):
    """skip_tasks expression must pass through input.skip_task_ids.

    Regression for the bug where both branches of the ternary returned
    [], so task_subset was always silently ignored by child executions.
    """
    map_state = _inner_map(template)
    start_child = map_state["ItemProcessor"]["States"]["StartChildSFN"]
    skip_tasks_expr = start_child["Arguments"]["Input"]["skip_tasks"]
    assert "skip_task_ids" in skip_tasks_expr, (
        f"skip_tasks must reference skip_task_ids from input; got: {skip_tasks_expr}"
    )
    # Critical: must NOT have the broken `? [] : []` pattern.
    assert not re.search(r"\?\s*\[\s*\]\s*:\s*\[\s*\]", skip_tasks_expr), (
        f"skip_tasks has the broken `? [] : []` pattern: {skip_tasks_expr}"
    )


def test_item_selector_propagates_skip_task_ids(template):
    """ItemSelector must carry skip_task_ids into each Map iteration,
    otherwise the child execution can't read it."""
    map_state = _inner_map(template)
    item_selector = map_state["ItemSelector"]
    assert "skip_task_ids" in item_selector, (
        f"ItemSelector must include skip_task_ids; keys: {list(item_selector.keys())}"
    )


def test_cooperative_cancel_state_exists(template):
    """The CheckBackfillCanceled state must exist — this is the cancel
    contract from ADR #54."""
    states = _inner_states(template)
    assert "CheckBackfillCanceled" in states
    assert "IsCanceledChoice" in states
    assert "PartitionSkippedCanceled" in states


def test_no_check_if_done_state(template):
    """v0.78 contract: SFN does NOT have a Check_If_Done state — the
    skip_completed filtering happens at API request time via
    routes/backfill.py::_scan_completed_partitions. If this state ever
    gets added, _scan_completed_partitions must be re-evaluated for
    duplication (CLAUDE.md #1)."""
    states = _inner_states(template)
    assert "Check_If_Done" not in states, (
        "SFN has Check_If_Done — review the duplication with the API-side "
        "_scan_completed_partitions per CLAUDE.md #1."
    )


def test_initialize_marks_running(template):
    """Initialize must flip the backfill record status to running."""
    init = template["States"]["Initialize"]
    args = init["Arguments"]
    assert args["UpdateExpression"] == "SET #status = :running, started_at = :now, #ttl = :ttl"
    assert args["ExpressionAttributeValues"][":running"]["S"] == "running"


@pytest.mark.parametrize("state, lifetime", [("Initialize", "BACKFILL_RUNNING"), ("UpdateFinalStatus", "BACKFILL_ENDED")])
def test_the_record_lives_while_the_backfill_runs_and_90_days_after(state, lifetime):
    """ADR #137 §5: the history's lifetime while it runs, 90 days once its final status is written; both
    writes need the record, so neither makes one of the key alone. Parity with polyris.coordination.retention."""
    import sys

    sys.path.insert(0, str(Path(__file__).parent))
    from sfn_jsonata import NOW, evaluate, load_template

    from polyris.coordination import retention

    args = load_template("bulk_backfill/sfn.tpl.json")["States"][state]["Arguments"]
    ttl = evaluate(args["ExpressionAttributeValues"][":ttl"]["N"], input={})
    assert int(ttl) == retention.ttl(NOW, getattr(retention, lifetime))
    assert args["ExpressionAttributeNames"]["#ttl"] == "ttl" and "#ttl = :ttl" in args["UpdateExpression"]
    assert args["ConditionExpression"] == "attribute_exists(execution_name)"


def test_a_backfill_waits_for_each_run_as_long_as_the_run_lives(template):
    """No limit per run (ADR #137 §5): a run lives up to a year, and its own limits and the engine end it."""
    def limits(states):
        for name, state in states.items():
            if "TimeoutSeconds" in state or "TimeoutSecondsPath" in state or "HeartbeatSeconds" in state:
                yield name
            for nested in ("ItemProcessor", "Iterator"):
                if nested in state:
                    yield from limits(state[nested]["States"])
            for branch in state.get("Branches", []):
                yield from limits(branch["States"])

    assert list(limits(template["States"])) == []


def test_finalize_aggregates_status(template):
    """Final status computed from counters per ADR #56."""
    finalize = template["States"]["Finalize"]
    expr = finalize["Output"]
    # Must look at completed and failed partition counters
    assert "completed_partitions" in expr
    assert "failed_partitions" in expr
    # Must produce one of the valid final statuses
    for s in ("completed", "failed", "partial", "canceled"):
        assert s in expr, f"final status {s!r} not computed in: {expr}"


def test_start_child_uses_sync2(template):
    """Child execution must use .sync:2 so the Map iteration waits for
    completion before reporting status."""
    start_child = _inner_states(template)["StartChildSFN"]
    assert start_child["Resource"].endswith(".sync:2"), (
        f"StartChildSFN must use startExecution.sync:2 (waits for completion); "
        f"got: {start_child['Resource']}"
    )


def test_all_options_documented_in_comment(template):
    """The inner Map's Comment should call out that concurrency is driven by
    max_parallel. This is a self-check — if someone makes MaxConcurrency
    static again, this comment (and the canary token) should call them out."""
    map_state = _inner_map(template)
    comment = map_state.get("Comment", "")
    assert "max_parallel" in comment, (
        f"Comment should mention max_parallel-driven concurrency: {comment}"
    )


# ── Phase 3: nested tier Map (ADR #90) ───────────────────────────────────

def test_outer_tier_map_is_sequential(template):
    """Outer TierMap must run tiers strictly in order (MaxConcurrency=1),
    so deepest upstream completes before its consumers."""
    tier_map = template["States"]["TierMap"]
    assert tier_map["Type"] == "Map"
    assert tier_map["MaxConcurrency"] == 1
    assert tier_map["Items"] == "{% $states.input.tiers %}"


def test_inner_partition_map_is_parallel(template):
    """Inner PartitionMap keeps per-tier parallelism via max_parallel."""
    inner = _inner_map(template)
    assert inner["Type"] == "Map"
    assert "$states.input.options.max_parallel" in inner["MaxConcurrency"]


def test_tier_gate_blocks_on_failure_or_cancel(template):
    """The tier gate must skip a tier when canceled or a prior tier failed —
    prevents running a target on failed upstream (ADR #90)."""
    tier_states = template["States"]["TierMap"]["ItemProcessor"]["States"]
    assert "CheckTierGate" in tier_states
    choice = tier_states["TierGateChoice"]
    cond = choice["Choices"][0]["Condition"]
    assert "canceled" in cond
    assert "failed_so_far" in cond
    assert "TierSkipped" in tier_states


def test_reused_items_are_skipped(template):
    """A reused upstream partition must not execute (ADR #88/#90)."""
    inner = _inner_states(template)
    assert "CheckReused" in inner
    assert "PartitionReused" in inner
    cond = inner["CheckReused"]["Choices"][0]["Condition"]
    assert "reused" in cond
    # reused leaf must not start a child execution
    assert inner["PartitionReused"]["Type"] == "Pass"


def test_start_child_uses_per_item_pipeline(template):
    """Cross-pipeline: StartChildSFN reads the item's own arn/pipeline."""
    start_child = _inner_states(template)["StartChildSFN"]
    assert start_child["Arguments"]["StateMachineArn"] == "{% $states.input.target_pipeline_sfn_arn %}"
    # the inner ItemSelector sources arn from the item, not a fixed top-level
    sel = _inner_map(template)["ItemSelector"]
    assert "$states.context.Map.Item.Value.sfn_arn" in sel["target_pipeline_sfn_arn"]
    assert "$states.context.Map.Item.Value.pipeline" in sel["target_pipeline"]


# ───────────────────────────────────────────────────────────────────────────
# Child run names (ADR #130 §6.6, B-X1)
# ───────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("pipeline,partition,backfill_id,tier", [
    ("orders_daily", "2026-11-12", "bf-0a1b2c3d4e5f", 0),
    ("orders.daily v2", "2026-W46", "bf-ffff", 3),
    ("p" * 90, "2026-11-12T06", "bf-1", 1),
    ("monthly", "2026-11", "bf-2", 2),
])
def test_child_names_are_run_name(pipeline, partition, backfill_id, tier):
    """The JSONata name equals polyris.coordination.run_name, which keeps the
    hash of (pipeline, partition, 'bf', backfill id and tier) as the last 8 characters."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parent))
    from sfn_jsonata import evaluate, find_state, load_template

    from polyris.coordination.run_name import run_name

    start = find_state(load_template("bulk_backfill/sfn.tpl.json")["States"], "StartChildSFN")
    name = evaluate(start["Arguments"]["Name"], input={"target_pipeline": pipeline, "partition_key": partition,
                                                       "backfill_id": backfill_id, "tier_index": tier})
    assert name == run_name(pipeline, partition, "bf", f"{backfill_id}:{tier}")
    assert len(name) <= 80


def test_the_tier_index_reaches_the_partition_items():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parent))
    from sfn_jsonata import find_state, load_template

    states = load_template("bulk_backfill/sfn.tpl.json")["States"]
    assert states["TierMap"]["ItemSelector"]["tier_index"] == "{% $states.context.Map.Item.Index %}"
    assert find_state(states, "PartitionMap")["ItemSelector"]["tier_index"] == "{% $states.input.tier_index %}"


def _dynamodb_states(states, path=""):
    """(name, state) of every DynamoDB state, through the Map processors."""
    for name, state in states.items():
        if ":dynamodb:" in str(state.get("Resource", "")):
            yield path + name, state
        if "ItemProcessor" in state:
            yield from _dynamodb_states(state["ItemProcessor"]["States"], f"{path}{name}/")


def test_every_backfill_dynamodb_state_retries_any_error_but_an_answer_for_minutes(template):
    """The review of 1.4.0: no DynamoDB state of the template had a Retry, so one throttled read or write
    failed the backfill and left its record running. As in run_task (CLAUDE.md, *SFN Templates — Common
    Pitfalls*, 8): a failed condition is an answer, and an expression error or an oversized payload does not
    pass on a retry; anything else is retried for up to two minutes."""
    from sfn_retry import dynamodb_retry_wait

    never = {"DynamoDB.ConditionalCheckFailedException", "States.QueryEvaluationError", "States.DataLimitExceeded"}
    found = []
    for name, state in _dynamodb_states(template["States"]):
        found.append(name.rsplit("/", 1)[-1])
        assert dynamodb_retry_wait(state, never=never, name=name) >= 120
    assert set(found) == {"Initialize", "LoadPipelineDagHash", "UpdateBackfillWithHash", "CheckTierGate",
                          "CheckBackfillCanceled", "IncrementCompleted", "IncrementFailed", "Finalize",
                          "UpdateFinalStatus"}


def test_each_iteration_counts_once():
    """ADR #82: the console calls a backfill done once completed + failed reaches total, so a retry of an ADD
    whose write had applied (a 5xx after the write) would show a running backfill as done. Each counter write
    adds the Map item's key, its tier and its place in the tier, to counted_partitions under the condition that
    it is not there yet: DynamoDB refuses the repeat, and the catcher ends the iteration with the result its
    first write had."""
    import sys
    from pathlib import Path

    import boto3
    from botocore.exceptions import ClientError
    from moto import mock_aws

    sys.path.insert(0, str(Path(__file__).parent))
    from sfn_jsonata import evaluate, find_state, load_template

    states = load_template("bulk_backfill/sfn.tpl.json", {"tokens_table": "tokens"})["States"]
    selector = find_state(states, "PartitionMap")["ItemSelector"]

    def item(tier, index, pipeline="acme-orders", partition="2026-11-18"):
        value = {"pipeline": pipeline, "partition_key": partition, "sfn_arn": "arn", "reused": False}
        return evaluate(selector, input={"tier_index": tier, "backfill_id": "bf-1", "options": {},
                                         "skip_task_ids": [], "variables": {}, "cascade": "auto"},
                        context={"Map": {"Item": {"Value": value, "Index": index}}})

    def count(state_name, iteration):
        state = find_state(states, state_name)
        try:
            client.update_item(**evaluate(state["Arguments"], input=iteration))
        except ClientError as e:
            assert e.response["Error"]["Code"] == "ConditionalCheckFailedException"
            catcher, = state["Catch"]
            assert catcher["ErrorEquals"] == ["DynamoDB.ConditionalCheckFailedException"]
            ended = find_state(states, catcher["Next"])     # a Pass with no Output ends on the catcher's output
            assert ended["Type"] == "Pass" and ended["End"] is True and "Output" not in ended
            assert evaluate(catcher["Output"], input=iteration) == evaluate(state["Output"], input=iteration)
            return False
        return True

    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(TableName="tokens", BillingMode="PAY_PER_REQUEST",
                            KeySchema=[{"AttributeName": "execution_name", "KeyType": "HASH"}],
                            AttributeDefinitions=[{"AttributeName": "execution_name", "AttributeType": "S"}])
        client.put_item(TableName="tokens", Item={"execution_name": {"S": "bf-1"},
                                                  "completed_partitions": {"N": "0"}, "failed_partitions": {"N": "0"}})
        first = item(0, 0)
        assert count("IncrementCompleted", first)
        assert not count("IncrementCompleted", first)                       # the retry of an applied write
        assert not count("IncrementFailed", first)                          # one item, one outcome
        assert count("IncrementCompleted", item(0, 1))                      # the tier's next item
        assert count("IncrementFailed", item(0, 2, partition="2026-11-19"))
        assert count("IncrementCompleted", item(1, 0))                      # the next tier's first item
        row = client.get_item(TableName="tokens", Key={"execution_name": {"S": "bf-1"}})["Item"]
    assert (row["completed_partitions"]["N"], row["failed_partitions"]["N"]) == ("3", "1")
    assert sorted(row["counted_partitions"]["SS"]) == ["0#0", "0#1", "0#2", "1#0"]


def test_no_reader_falls_back_to_the_pre_rename_arn_of_the_registry(template):
    """The registry names a pipeline's state machine `sfn_arn`; the console's Run no longer reads the field named
    `arn` before the rename, and the template neither: a child starts the ARN of its plan item."""
    load = template["States"]["LoadPipelineDagHash"]["Output"]
    assert "Item.arn" not in load and "target_pipeline_sfn_arn" not in load


def test_the_reads_of_the_record_take_only_what_they_decide_on(template):
    """The record holds the partition keys and counted_partitions; a read on every iteration takes the status and
    the counters only (the review of 1.4.0)."""
    reads = {name.rsplit("/", 1)[-1]: state["Arguments"] for name, state in _dynamodb_states(template["States"])
             if state["Resource"].endswith(":getItem") and state["Arguments"]["TableName"] == "${tokens_table}"}
    import re
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parent))
    from sfn_jsonata import find_state

    assert set(reads) == {"CheckTierGate", "CheckBackfillCanceled", "Finalize"}
    for name, args in reads.items():
        aliases = args.get("ExpressionAttributeNames", {})
        projected = {aliases.get(f.strip(), f.strip()) for f in args["ProjectionExpression"].split(",")}
        output = find_state(template["States"], name)["Output"]
        # A field the Output reads and the read does not project is absent: failed_so_far would be 0, and the
        # tier gate open (the review of 1.4.0).
        assert projected == set(re.findall(r"\$states\.result\.Item\.(\w+)", output)), name


def test_every_item_the_planner_makes_has_its_own_count_key_and_child_name():
    """Principle #13: the key and the child's name are checked against what the console's planner really makes.
    A pipeline that makes two assets its target reads made two items of one tier, with one child name: the
    second failed once the first had ended, and a key of pipeline and partition counted one of them (the
    reviews of 1.4.0). The planner makes one item per run, and each item has its own key and name."""
    import importlib.util
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parent))
    from sfn_jsonata import evaluate, find_state, load_template

    from polyris.upstream_resolver import resolve_plan

    path = Path(__file__).resolve().parents[2] / "sam" / "lambdas" / "console_api" / "upstream_integration.py"
    spec = importlib.util.spec_from_file_location("console_upstream_integration", path)
    planner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(planner)

    pipelines = [{"pipeline_name": "u", "dag_hash": "h"}, {"pipeline_name": "t", "dag_hash": "h"}]
    tasks = {"u": [{"task_id": "a", "outlets": [{"name": "A"}], "inlets": []},
                   {"task_id": "b", "outlets": [{"name": "B"}], "inlets": []}],
             "t": [{"task_id": "x", "outlets": [{"name": "T"}], "inlets": [{"name": "A"}, {"name": "B"}]}]}
    graph = planner.build_asset_graph(pipelines, lambda p: tasks[p["pipeline_name"]])
    tiers = planner.plan_to_sfn_tiers(resolve_plan("T", ["2026-11-18"], graph, exists=lambda *_: False,
                                                   mode="force"), lambda name: f"arn:{name}")
    assert [(i["pipeline"], i["partition_key"]) for i in tiers[0]] == [("u", "2026-11-18")]

    states = load_template("bulk_backfill/sfn.tpl.json")["States"]
    selector = find_state(states, "PartitionMap")["ItemSelector"]
    name = find_state(states, "StartChildSFN")["Arguments"]["Name"]
    items = [evaluate(selector, input={"tier_index": tier, "backfill_id": "bf-1", "options": {}, "skip_task_ids": [],
                                       "variables": {}, "cascade": "auto"},
                      context={"Map": {"Item": {"Value": value, "Index": index}}})
             for tier, values in enumerate(tiers) for index, value in enumerate(values)]
    keys = [item["count_key"] for item in items]
    names = [evaluate(name, input=item) for item in items]
    assert len(set(keys)) == len(set(names)) == len(items) == planner.count_executable(tiers)
