"""``bulk_backfill`` from start to end: its template runs in the harness's interpreter, its writes reach moto.

The template's other tests read its expressions one by one. None of them saw that ``Finalize`` got the
results of ``TierMap`` in place of the backfill's input, and so failed every backfill at its last step,
after its runs had succeeded: the record kept ``running`` and the TTL of a running backfill.
"""
import json
import re
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from polyris.coordination import retention
from sfn_runtime import Runtime

TEMPLATE = Path(__file__).parents[3] / "sam/sfn_templates/bulk_backfill/sfn.tpl.json"
NOW = "2026-11-12T06:00:00.000Z"
NOW_SECONDS = 1794463200
TOKENS, REGISTRY = "tokens", "registry"


@pytest.fixture
def ddb():
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        for table, key in ((TOKENS, "execution_name"), (REGISTRY, "pipeline_name")):
            client.create_table(TableName=table, BillingMode="PAY_PER_REQUEST",
                                KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                                AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}])
        client.put_item(TableName=REGISTRY, Item={"pipeline_name": {"S": "orders"}, "dag_hash": {"S": "h1"}})
        yield client


def _backfill(ddb, tiers):
    """Run a backfill of ``tiers`` (lists of partition keys); a run of a key that ends in ``!`` fails, and
    one of a key that ends in ``~`` cancels the backfill, as a user does while it runs.

    The interpreter starts every item of a Map at once, whatever its MaxConcurrency, so a tier here does
    not wait for the one before it."""
    runtime = Runtime(ddb, now=lambda: NOW)
    child = runtime.add_machine("orders", {"QueryLanguage": "JSONata", "StartAt": "Ends", "States": {
        "Ends": {"Type": "Choice", "Default": "Succeeds", "Choices": [
            {"Condition": "{% $contains($states.input.partition_key, '!') %}", "Next": "Fails"},
            {"Condition": "{% $contains($states.input.partition_key, '~') %}", "Next": "Cancels"}]},
        "Cancels": {"Type": "Task", "Resource": "arn:aws:states:::dynamodb:updateItem", "End": True, "Arguments": {
            "TableName": TOKENS, "Key": {"execution_name": {"S": "bf-1"}}, "UpdateExpression": "SET #s = :c",
            "ExpressionAttributeNames": {"#s": "status"}, "ExpressionAttributeValues": {":c": {"S": "canceled"}}}},
        "Succeeds": {"Type": "Succeed"},
        "Fails": {"Type": "Fail", "Error": "Orders", "Cause": "no orders"}}})
    text = re.sub(r"\$\{(\w+)\}", lambda m: {"tokens_table": TOKENS, "pipeline_registry_table": REGISTRY}[m.group(1)],
                  TEMPLATE.read_text())
    machine = runtime.add_machine("bulk-backfill", json.loads(text))
    ddb.put_item(TableName=TOKENS, Item={
        "execution_name": {"S": "bf-1"}, "status": {"S": "pending"}, "completed_partitions": {"N": "0"},
        "failed_partitions": {"N": "0"}, "total_partitions": {"N": str(sum(map(len, tiers)))}})
    arn = runtime.start_execution(stateMachineArn=machine.arn, input=json.dumps({
        "backfill_id": "bf-1", "target_pipeline": "orders", "target_pipeline_sfn_arn": child.arn, "options": {},
        "tiers": [[{"partition_key": key, "pipeline": "orders", "sfn_arn": child.arn} for key in tier]
                  for tier in tiers]}))["executionArn"]
    runtime.run()
    record = ddb.get_item(TableName=TOKENS, Key={"execution_name": {"S": "bf-1"}})["Item"]
    assert runtime.expression_errors == []
    return runtime.executions[arn], record


@pytest.mark.parametrize("tiers, final", [
    ([["2026-11-01", "2026-11-02", "2026-11-03"]], "completed"),
    ([["2026-11-01"], ["2026-11-02"]], "completed"),
    ([["2026-11-01", "2026-11-02!"]], "partial"),
    ([["2026-11-01!"]], "failed"),
    ([["2026-11-01", "2026-11-02~"]], "canceled"),
], ids=["one tier", "two tiers", "one run failed", "every run failed", "cancelled while it ran"])
def test_a_backfill_records_how_it_ended(ddb, tiers, final):
    execution, record = _backfill(ddb, tiers)
    assert (execution.status, execution.cause) == ("SUCCEEDED", None)
    assert record["status"]["S"] == final
    assert record["finished_at"]["S"] == NOW
    assert int(record["ttl"]["N"]) == NOW_SECONDS + int(retention.BACKFILL_ENDED.total_seconds())
