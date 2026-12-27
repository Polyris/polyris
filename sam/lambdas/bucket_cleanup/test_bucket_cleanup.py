"""Tests for the BucketCleanup custom-resource Lambda.

Follows ADR #26: pytest-mock (`mocker`) throughout, boundary mocks only.
The Lambda's job is narrow: on a Delete event when the parent stack is
actually being torn down, empty every bucket its environment names
(never one the event names), then always signal SUCCESS back to
CloudFormation (a FAILED here would leave the stack stuck in
DELETE_FAILED forever). These tests pin exactly that contract, including
the data-loss guard: a Delete during a stack UPDATE (someone toggled
``AutoEmptyBucketsOnDelete=false`` and ran ``sam deploy``) must not
touch the buckets.
"""
from __future__ import annotations

import os
import sys
import types
from pathlib import Path

# ``cfnresponse`` is provided by the AWS Lambda runtime, not by pip. Stub it
# before importing ``index`` so the test suite can load the module locally.
if "cfnresponse" not in sys.modules:
    _stub = types.ModuleType("cfnresponse")
    _stub.SUCCESS = "SUCCESS"
    _stub.FAILED = "FAILED"
    _stub.send = lambda *a, **kw: None
    sys.modules["cfnresponse"] = _stub

# Add this Lambda's dir to sys.path so `import index` works.
sys.path.insert(0, str(Path(__file__).parent))
# index.py builds its boto3 clients at import. The Lambda runtime always sets a
# region; CI and a clean machine do not, so the suite must not depend on one.
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import pytest  # noqa: E402
import yaml  # noqa: E402

import index  # noqa: E402

OWN_STACK = "arn:aws:cloudformation:us-east-1:111:stack/acme-dev/x"
OTHER_STACK = "arn:aws:cloudformation:us-east-1:111:stack/other/y"


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    """What the template sets: the stack's two buckets and its id."""
    monkeypatch.setenv("BUCKETS", "ui-bucket,results-bucket")
    monkeypatch.setenv("STACK_ID", OWN_STACK)


def _delete_event(buckets=("ui-bucket", "results-bucket"), stack_id=OWN_STACK):
    return {
        "RequestType": "Delete",
        "StackId": stack_id,
        "RequestId": "req-1",
        "LogicalResourceId": "BucketCleanup",
        "ResourceType": "Custom::BucketCleanup",
        "PhysicalResourceId": "phys-1",
        "ResponseURL": "https://cfn-response.example/put",
        "ResourceProperties": {"Buckets": list(buckets)},
    }


def _mock_stack_status(mocker, status):
    """Patch cfn.describe_stacks to report *status* for the parent stack."""
    mocker.patch.object(index.cfn, "describe_stacks",
                        return_value={"Stacks": [{"StackStatus": status}]})


class TestDeleteFlow:
    """Real teardown path — parent stack in DELETE_IN_PROGRESS."""

    def test_empties_each_bucket_and_signals_success(self, mocker):
        _mock_stack_status(mocker, "DELETE_IN_PROGRESS")
        # ``paginate`` is called once per bucket, so return a fresh iterable
        # per call (a bare iter would be exhausted after the first bucket
        # and the second one would look mysteriously empty).
        list_paginator = mocker.MagicMock()
        list_paginator.paginate.side_effect = lambda **kw: iter([
            {"Contents": [{"Key": "a"}, {"Key": "b"}]},
        ])
        version_paginator = mocker.MagicMock()
        version_paginator.paginate.side_effect = lambda **kw: iter([{}])

        def _get_paginator(name):
            return list_paginator if name == "list_objects_v2" else version_paginator

        mocker.patch.object(index.s3, "get_paginator", side_effect=_get_paginator)
        delete_objects = mocker.patch.object(index.s3, "delete_objects")
        send = mocker.patch.object(index.cfnresponse, "send")

        index.handler(_delete_event(), mocker.MagicMock())

        # Both buckets emptied.
        assert delete_objects.call_count == 2
        first_call, second_call = delete_objects.call_args_list
        assert first_call.kwargs["Bucket"] == "ui-bucket"
        assert second_call.kwargs["Bucket"] == "results-bucket"

        # CloudFormation got SUCCESS.
        send.assert_called_once()
        assert send.call_args.args[2] == index.cfnresponse.SUCCESS

    def test_deletes_versions_and_delete_markers_on_versioned_bucket(self, mocker, monkeypatch):
        _mock_stack_status(mocker, "DELETE_IN_PROGRESS")
        list_paginator = mocker.MagicMock()
        list_paginator.paginate.return_value = iter([{}])  # no live objects
        version_paginator = mocker.MagicMock()
        version_paginator.paginate.return_value = iter([{
            "Versions": [{"Key": "old", "VersionId": "v1"}],
            "DeleteMarkers": [{"Key": "old", "VersionId": "vdm"}],
        }])

        def _get_paginator(name):
            return list_paginator if name == "list_objects_v2" else version_paginator

        mocker.patch.object(index.s3, "get_paginator", side_effect=_get_paginator)
        delete_objects = mocker.patch.object(index.s3, "delete_objects")
        mocker.patch.object(index.cfnresponse, "send")

        monkeypatch.setenv("BUCKETS", "b")
        index.handler(_delete_event(), mocker.MagicMock())

        # Versions + markers must be included so the delete actually clears
        # a versioned bucket (a plain list_objects_v2 sweep would miss them).
        delete_objects.assert_called_once()
        payload = delete_objects.call_args.kwargs["Delete"]["Objects"]
        keys = {(o["Key"], o["VersionId"]) for o in payload}
        assert keys == {("old", "v1"), ("old", "vdm")}

    def test_no_such_bucket_is_not_an_error(self, mocker):
        _mock_stack_status(mocker, "DELETE_IN_PROGRESS")

        class _NoSuchBucket(Exception):
            pass

        # boto3 attaches exception classes lazily on the client — patch via the
        # mocker so the original is restored on teardown and this test does
        # not leak a fake exception class to any later test in the same
        # process.
        mocker.patch.object(
            index.s3.exceptions, "NoSuchBucket", _NoSuchBucket, create=True,
        )
        mocker.patch.object(index.s3, "get_paginator", side_effect=_NoSuchBucket())
        send = mocker.patch.object(index.cfnresponse, "send")

        index.handler(_delete_event(), mocker.MagicMock())

        # Missing bucket during a repeated delete is expected; must still SUCCESS.
        send.assert_called_once()
        assert send.call_args.args[2] == index.cfnresponse.SUCCESS

    def test_always_signals_success_on_delete_even_when_something_else_raises(
        self, mocker,
    ):
        _mock_stack_status(mocker, "DELETE_IN_PROGRESS")
        # If the Lambda ever returned FAILED on Delete, the stack would be
        # stuck in DELETE_FAILED and require manual intervention. Loud in
        # CloudWatch is fine; blocking the stack is not.
        mocker.patch.object(index.s3, "get_paginator",
                            side_effect=RuntimeError("boom"))
        send = mocker.patch.object(index.cfnresponse, "send")

        index.handler(_delete_event(), mocker.MagicMock())

        send.assert_called_once()
        assert send.call_args.args[2] == index.cfnresponse.SUCCESS

    def test_also_empties_during_rollback_of_a_failed_initial_create(self, mocker):
        # ROLLBACK_IN_PROGRESS = a fresh CREATE failed and CFN is undoing
        # everything. The whole stack ends up gone, so treating this like a
        # delete is safe (and matches the buckets' fate).
        _mock_stack_status(mocker, "ROLLBACK_IN_PROGRESS")
        list_paginator = mocker.MagicMock()
        list_paginator.paginate.side_effect = lambda **kw: iter([
            {"Contents": [{"Key": "a"}]},
        ])
        version_paginator = mocker.MagicMock()
        version_paginator.paginate.side_effect = lambda **kw: iter([{}])
        mocker.patch.object(index.s3, "get_paginator",
                            side_effect=lambda n: list_paginator if n == "list_objects_v2"
                            else version_paginator)
        delete_objects = mocker.patch.object(index.s3, "delete_objects")
        mocker.patch.object(index.cfnresponse, "send")

        index.handler(_delete_event(), mocker.MagicMock())
        assert delete_objects.call_count == 2


class TestSkipOnStackUpdate:
    """Data-loss guard: a Delete event during an UPDATE (someone toggled
    ``AutoEmptyBucketsOnDelete`` from ``true`` to ``false`` and ran
    ``sam deploy``) must NOT touch the buckets. The parent stack is
    UPDATE_IN_PROGRESS, the buckets are staying, wiping them would
    silently destroy task results."""

    def test_update_delete_does_not_touch_buckets(self, mocker):
        _mock_stack_status(mocker, "UPDATE_IN_PROGRESS")
        get_paginator = mocker.patch.object(index.s3, "get_paginator")
        delete_objects = mocker.patch.object(index.s3, "delete_objects")
        send = mocker.patch.object(index.cfnresponse, "send")

        index.handler(_delete_event(), mocker.MagicMock())

        # Nothing about the buckets was touched.
        get_paginator.assert_not_called()
        delete_objects.assert_not_called()
        # CloudFormation still got SUCCESS so the resource gets removed cleanly.
        assert send.call_args.args[2] == index.cfnresponse.SUCCESS
        # And the reason is visible in the response Data so an operator can
        # spot the guard firing in CloudWatch/CFN events.
        assert "Skipped" in send.call_args.args[3]

    def test_update_rollback_also_does_not_touch_buckets(self, mocker):
        # UPDATE_ROLLBACK_IN_PROGRESS = an update failed, CFN is undoing it.
        # The stack STAYS. Buckets STAY. Don't wipe them.
        _mock_stack_status(mocker, "UPDATE_ROLLBACK_IN_PROGRESS")
        get_paginator = mocker.patch.object(index.s3, "get_paginator")
        delete_objects = mocker.patch.object(index.s3, "delete_objects")
        mocker.patch.object(index.cfnresponse, "send")

        index.handler(_delete_event(), mocker.MagicMock())

        get_paginator.assert_not_called()
        delete_objects.assert_not_called()

    def test_describe_stacks_failure_defaults_to_skip(self, mocker):
        # Fail-safe: if we can't confirm the stack is being deleted, treat
        # it as "not being deleted" and skip. A non-empty bucket that blocks
        # `sam delete` is a fixable annoyance; wiping a real bucket by
        # accident is not.
        mocker.patch.object(index.cfn, "describe_stacks",
                            side_effect=RuntimeError("throttling"))
        get_paginator = mocker.patch.object(index.s3, "get_paginator")
        delete_objects = mocker.patch.object(index.s3, "delete_objects")
        send = mocker.patch.object(index.cfnresponse, "send")

        index.handler(_delete_event(), mocker.MagicMock())

        get_paginator.assert_not_called()
        delete_objects.assert_not_called()
        assert send.call_args.args[2] == index.cfnresponse.SUCCESS

    def test_empty_stack_id_defaults_to_skip(self, mocker, monkeypatch):
        # A function that does not know its stack cannot tell whether it is
        # being deleted — skip, don't wipe.
        monkeypatch.setenv("STACK_ID", "")
        get_paginator = mocker.patch.object(index.s3, "get_paginator")
        delete_objects = mocker.patch.object(index.s3, "delete_objects")
        mocker.patch.object(index.cfnresponse, "send")

        index.handler(_delete_event(), mocker.MagicMock())

        get_paginator.assert_not_called()
        delete_objects.assert_not_called()


class TestCreateAndUpdateAreNoOps:
    def test_create_touches_no_bucket_and_signals_success(self, mocker):
        get_paginator = mocker.patch.object(index.s3, "get_paginator")
        send = mocker.patch.object(index.cfnresponse, "send")

        index.handler({"RequestType": "Create", "ResourceProperties": {"Buckets": ["b"]}},
                      mocker.MagicMock())

        # Never touch the real buckets on Create — the resource exists only
        # to receive the Delete callback later.
        get_paginator.assert_not_called()
        assert send.call_args.args[2] == index.cfnresponse.SUCCESS

    def test_update_touches_no_bucket(self, mocker):
        get_paginator = mocker.patch.object(index.s3, "get_paginator")
        send = mocker.patch.object(index.cfnresponse, "send")

        index.handler({"RequestType": "Update", "ResourceProperties": {"Buckets": ["b"]}},
                      mocker.MagicMock())

        get_paginator.assert_not_called()
        assert send.call_args.args[2] == index.cfnresponse.SUCCESS


class TestTheEventChoosesNothing:
    """Whoever may invoke the function writes its event, and a ``Custom::``
    resource of another stack may name it as its ServiceToken. The event used
    to choose the buckets and the stack whose status allows emptying them, so
    one that named any stack being deleted emptied a live platform's buckets."""

    @pytest.fixture
    def emptied(self, mocker):
        """The buckets the function goes through, while another stack is being deleted."""
        self.own_status = "UPDATE_COMPLETE"
        mocker.patch.object(index.cfn, "describe_stacks", side_effect=lambda StackName: {"Stacks": [
            {"StackStatus": self.own_status if StackName == OWN_STACK else "DELETE_IN_PROGRESS"}]})
        mocker.patch.object(index.cfnresponse, "send")
        buckets = {}
        paginator = mocker.MagicMock()
        paginator.paginate.side_effect = lambda Bucket: buckets.setdefault(Bucket, [])
        mocker.patch.object(index.s3, "get_paginator", return_value=paginator)
        return buckets

    @pytest.mark.parametrize("buckets", [["ui-bucket", "results-bucket"], ["victim"]])
    def test_an_event_that_names_another_stack_being_deleted_empties_nothing(self, emptied, mocker, buckets):
        index.handler(_delete_event(buckets, stack_id=OTHER_STACK), mocker.MagicMock())
        assert not emptied

    @pytest.mark.parametrize("buckets", [["victim"], []])
    def test_a_delete_of_its_own_stack_empties_its_own_buckets_whatever_the_event_names(
        self, emptied, mocker, buckets,
    ):
        self.own_status = "DELETE_IN_PROGRESS"
        index.handler(_delete_event(buckets, stack_id=OTHER_STACK), mocker.MagicMock())
        assert list(emptied) == ["ui-bucket", "results-bucket"]


def test_the_template_names_the_stacks_own_buckets_and_the_role_reaches_nothing_else():
    """The environment, the role and the resource that orders the delete name the same two buckets."""
    class Loader(yaml.SafeLoader):
        pass

    def tag(loader, suffix, node):
        if isinstance(node, yaml.ScalarNode):
            return f"!{suffix} {node.value}"
        return loader.construct_sequence(node, deep=True)

    Loader.add_multi_constructor("!", tag)
    template = Path(__file__).resolve().parents[2] / "template.yaml"
    resources = yaml.load(template.read_text(), Loader=Loader)["Resources"]

    variables = resources["BucketCleanupFunction"]["Properties"]["Environment"]["Variables"]
    assert variables == {"BUCKETS": "!Sub ${ConsoleUiBucket},${ResultsBucket}", "STACK_ID": "!Ref AWS::StackId"}
    assert resources["BucketCleanup"]["Properties"]["Buckets"] == ["!Ref ConsoleUiBucket", "!Ref ResultsBucket"]

    [policy] = resources["BucketCleanupRole"]["Properties"]["Policies"]
    reached = {action: statement["Resource"] for statement in policy["PolicyDocument"]["Statement"]
               for action in statement["Action"]}
    assert reached["cloudformation:DescribeStacks"] == "!Ref AWS::StackId"
    assert reached["s3:ListBucket"] == ["!GetAtt ConsoleUiBucket.Arn", "!GetAtt ResultsBucket.Arn"]
    assert reached["s3:DeleteObject"] == ["!Sub ${ConsoleUiBucket.Arn}/*", "!Sub ${ResultsBucket.Arn}/*"]
