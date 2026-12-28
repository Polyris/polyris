"""Tests for polyris/cfn_changeset.py — boto3 change-set deploys shared by polyris-deploy and polyris-up.

CloudFormation is a small fake client (the boto3 boundary): moto can't run
change sets for these templates, and the fake lets each test pin the exact
request sent.
"""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Union

import boto3
import pytest
from botocore.exceptions import BotoCoreError, ClientError, EndpointConnectionError, TokenRetrievalError, WaiterError
from botocore.stub import Stubber

from polyris import cfn_changeset as C


class FakeCfn:
    def __init__(self, status: Optional[str] = None, change_states: Optional[List[Dict[str, Any]]] = None,
                 waiter_error: bool = False):
        self.status = status  # None = stack doesn't exist
        self.change_states = change_states or [{"Status": "CREATE_COMPLETE"}]
        self.waiter_error = waiter_error
        self.calls: List[tuple] = []

    def describe_stacks(self, StackName):
        if self.status is None:
            raise ClientError({"Error": {"Code": "ValidationError",
                                         "Message": f"Stack with id {StackName} does not exist"}}, "DescribeStacks")
        return {"Stacks": [{"StackName": StackName, "StackStatus": self.status}]}

    def create_change_set(self, **kw):
        self.calls.append(("create_change_set", kw))

    def describe_change_set(self, StackName, ChangeSetName):
        state = self.change_states.pop(0) if len(self.change_states) > 1 else self.change_states[0]
        return dict(state)

    def delete_change_set(self, **kw):
        self.calls.append(("delete_change_set", kw))

    def execute_change_set(self, **kw):
        self.calls.append(("execute_change_set", kw))

    def get_waiter(self, name):
        fake = self

        class _W:
            def wait(self, **kw):
                fake.calls.append(("wait", name))
                if fake.waiter_error:
                    raise WaiterError(name=name, reason="Waiter encountered a terminal failure state",
                                      last_response={})
        return _W()

    def describe_stack_events(self, StackName):
        return {"StackEvents": [{"EventId": "old"}]}

    def call(self, name: str) -> Dict[str, Any]:
        return next(kw for n, kw in self.calls if n == name)


def _create(cfn, **kw):
    kw.setdefault("stack_name", "s")
    kw.setdefault("capabilities", ["CAPABILITY_NAMED_IAM"])
    if "template_url" not in kw:
        kw.setdefault("template_body", "{}")
    return C.create_change_set(cfn, sleep=lambda _s: None, **kw)


# ── stack_status ─────────────────────────────────────────────────────────────


def test_stack_status():
    assert C.stack_status(FakeCfn(None), "s") is None
    assert C.stack_status(FakeCfn("UPDATE_COMPLETE"), "s") == "UPDATE_COMPLETE"

    class _Empty:
        def describe_stacks(self, StackName):
            return {"Stacks": []}
    assert C.stack_status(_Empty(), "s") is None


def test_stack_status_reraises_other_errors():
    class _Denied:
        def describe_stacks(self, StackName):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "nope"}}, "DescribeStacks")
    with pytest.raises(ClientError):
        C.stack_status(_Denied(), "s")


# ── create_change_set ────────────────────────────────────────────────────────


@pytest.mark.parametrize("status,expected", [
    (None, "CREATE"), ("REVIEW_IN_PROGRESS", "CREATE"), ("UPDATE_COMPLETE", "UPDATE"), ("", "UPDATE"),
])
def test_change_set_type_follows_stack_state(status, expected):
    cfn = FakeCfn(status)
    cs = _create(cfn)
    assert cfn.call("create_change_set")["ChangeSetType"] == expected
    assert cs["ChangeSetType"] == expected and cs["ChangeSetName"].startswith("polyris-")


def test_request_shape_with_body_url_and_tags():
    cfn = FakeCfn()
    _create(cfn, template_url="https://b.s3/t.json", parameters=[{"ParameterKey": "A", "ParameterValue": "1"}],
            tags=[{"Key": "k", "Value": "v"}], capabilities=("CAPABILITY_IAM", "CAPABILITY_AUTO_EXPAND"))
    kw = cfn.call("create_change_set")
    assert kw["TemplateURL"] == "https://b.s3/t.json" and "TemplateBody" not in kw
    assert kw["Tags"] == [{"Key": "k", "Value": "v"}]
    assert kw["Capabilities"] == ["CAPABILITY_IAM", "CAPABILITY_AUTO_EXPAND"]
    assert kw["Parameters"] == [{"ParameterKey": "A", "ParameterValue": "1"}]

    cfn = FakeCfn()
    _create(cfn)
    kw = cfn.call("create_change_set")
    assert kw["TemplateBody"] == "{}" and "Tags" not in kw


def test_exactly_one_template_source():
    with pytest.raises(ValueError):
        C.create_change_set(FakeCfn(), stack_name="s", capabilities=[])
    with pytest.raises(ValueError):
        C.create_change_set(FakeCfn(), stack_name="s", capabilities=[], template_body="{}", template_url="u")


def test_waits_until_ready():
    cfn = FakeCfn(change_states=[{"Status": "CREATE_PENDING"}, {"Status": "CREATE_IN_PROGRESS"},
                                 {"Status": "CREATE_COMPLETE", "ChangeSetName": "given"}])
    assert _create(cfn)["ChangeSetName"] == "given"


def test_no_changes_returns_none_and_deletes_change_set():
    cfn = FakeCfn("UPDATE_COMPLETE", change_states=[
        {"Status": "FAILED", "StatusReason": "The submitted information didn't contain changes."}])
    assert _create(cfn) is None
    assert cfn.call("delete_change_set")["StackName"] == "s"


def test_failed_change_set_raises_with_reason():
    cfn = FakeCfn(change_states=[{"Status": "FAILED", "StatusReason": "Template format error"}])
    with pytest.raises(C.ChangeSetError, match="Template format error"):
        _create(cfn)


def test_change_set_that_never_settles_times_out(monkeypatch):
    monkeypatch.setattr(C, "_CHANGE_SET_MAX_WAIT_S", 6)
    cfn = FakeCfn(change_states=[{"Status": "CREATE_PENDING"}])
    with pytest.raises(C.ChangeSetError, match="still CREATE_PENDING"):
        _create(cfn)


@pytest.mark.parametrize("status,message", [
    ("ROLLBACK_COMPLETE", "ROLLBACK_COMPLETE"),
    ("UPDATE_IN_PROGRESS", "busy"),
    # A failed rollback is no change set's to fix: it says how to finish it (the review of 1.4.0).
    ("UPDATE_ROLLBACK_FAILED", "continue-update-rollback --stack-name"),
])
def test_unusable_stack_states(status, message):
    with pytest.raises(C.ChangeSetError, match=message):
        _create(FakeCfn(status))


# ── execute_change_set ───────────────────────────────────────────────────────


@pytest.mark.parametrize("cs_type,waiter", [("CREATE", "stack_create_complete"), ("UPDATE", "stack_update_complete")])
def test_execute_waits_with_matching_waiter(cs_type, waiter):
    cfn = FakeCfn()
    C.execute_change_set(cfn, stack_name="s", change_set={"ChangeSetName": "cs", "ChangeSetType": cs_type})
    assert cfn.calls == [("execute_change_set", {"StackName": "s", "ChangeSetName": "cs"}), ("wait", waiter)]


def test_execute_can_keep_a_failed_update_instead_of_rolling_back():
    cfn = FakeCfn()
    C.execute_change_set(cfn, stack_name="s", change_set={"ChangeSetName": "cs", "ChangeSetType": "UPDATE"},
                         disable_rollback=True)
    assert cfn.calls[0] == ("execute_change_set", {"StackName": "s", "ChangeSetName": "cs", "DisableRollback": True})


def test_execute_failure_raises():
    cfn = FakeCfn(waiter_error=True)
    with pytest.raises(C.ChangeSetError, match="did not finish"):
        C.execute_change_set(cfn, stack_name="s", change_set={"ChangeSetName": "cs", "ChangeSetType": "UPDATE"})


class _Answers:
    """boto3's own CloudFormation waiters over one describe_stacks answer: a stack's status, an error code, or an
    error of the call itself."""

    def __init__(self, answer: Union[str, BotoCoreError]):
        self._cfn = boto3.client("cloudformation", region_name="us-east-1", aws_access_key_id="x",
                                 aws_secret_access_key="x")
        self.get_waiter = self._cfn.get_waiter
        if isinstance(answer, BotoCoreError):
            self._cfn.meta.events.register("before-call.cloudformation.DescribeStacks", self._raise)
            self._error = answer
            return
        stub = Stubber(self._cfn)
        if answer.isupper():
            stub.add_response("describe_stacks", {"Stacks": [
                {"StackName": "s", "CreationTime": datetime(2026, 1, 1), "StackStatus": answer}]})
        else:
            stub.add_client_error("describe_stacks", answer, "the reason")
        stub.activate()

    def _raise(self, **kw):
        raise self._error

    def execute_change_set(self, **kw):
        pass


def _outcome(monkeypatch, answer: Union[str, BotoCoreError], change_set_type: str) -> C.ChangeSetError:
    """How ``execute_change_set`` ends when the last poll of its wait gets ``answer``."""
    monkeypatch.setattr(C, "STACK_WAIT_MAX_ATTEMPTS", 1)
    with pytest.raises(C.ChangeSetError) as caught:
        C.execute_change_set(_Answers(answer), stack_name="s",
                             change_set={"ChangeSetName": "cs", "ChangeSetType": change_set_type})
    return caught.value


@pytest.mark.parametrize("answer,cs_type,said", [
    ("UPDATE_IN_PROGRESS", "UPDATE", "still UPDATE_IN_PROGRESS after an hour"),
    ("UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "UPDATE", "still UPDATE_COMPLETE_CLEANUP_IN_PROGRESS after an hour"),
    ("CREATE_IN_PROGRESS", "CREATE", "still CREATE_IN_PROGRESS after an hour"),
    ("ExpiredToken", "UPDATE", "its status can no longer be read (ExpiredToken: the reason)"),
    # Never a WaiterError: the call did not reach CloudFormation.
    (TokenRetrievalError(provider="sso", error_msg="Token has expired and refresh failed"), "UPDATE",
     "can no longer be read (Error when retrieving token from sso: Token has expired and refresh failed)"),
    (EndpointConnectionError(endpoint_url="https://cloudformation"), "CREATE", "Could not connect to the endpoint"),
])
def test_a_wait_that_ends_before_its_stack_blames_no_resource(monkeypatch, answer, cs_type, said):
    """After an hour, or once the status can no longer be read, nothing is known to have failed."""
    error = _outcome(monkeypatch, answer, cs_type)
    assert isinstance(error, C.StackStillRunning) and said in str(error)
    assert "run the same command again" in str(error) and "failing resource" not in str(error)


@pytest.mark.parametrize("answer,cs_type", [
    ("UPDATE_ROLLBACK_IN_PROGRESS", "UPDATE"), ("UPDATE_ROLLBACK_COMPLETE", "UPDATE"), ("UPDATE_FAILED", "UPDATE"),
    ("ROLLBACK_IN_PROGRESS", "CREATE"), ("ValidationError", "UPDATE")])
def test_a_change_that_failed_still_names_the_failing_resource(monkeypatch, answer, cs_type):
    error = _outcome(monkeypatch, answer, cs_type)
    assert not isinstance(error, C.StackStillRunning) and "name the failing resource" in str(error)


# ── verify_change_set_template ───────────────────────────────────────────────


class _Templated(FakeCfn):
    """A stack whose change set holds ``body``, as GetTemplate returns it (a dict for JSON, else the text)."""

    def __init__(self, body):
        super().__init__("UPDATE_COMPLETE")
        self.body = body

    def get_template(self, **kw):
        self.calls.append(("get_template", kw))
        return {"TemplateBody": self.body}


UPLOADED = '{"Resources": {"Machine": {"Type": "AWS::StepFunctions::StateMachine"}}}'


@pytest.mark.parametrize("body", [{"Resources": {"Machine": {"Type": "AWS::StepFunctions::StateMachine"}}},
                                  UPLOADED])
def test_a_change_set_with_the_uploaded_template_passes(body):
    cfn = _Templated(body)
    C.verify_change_set_template(cfn, stack_name="s", change_set={"ChangeSetName": "cs"}, uploaded=UPLOADED)
    assert cfn.call("get_template") == {"StackName": "s", "ChangeSetName": "cs", "TemplateStage": "Original"}
    assert not [c for c in cfn.calls if c[0] == "delete_change_set"]


@pytest.mark.parametrize("body", [{"Resources": {"Role": {"Type": "AWS::IAM::Role"}}}, "Resources: {}"])
def test_a_change_set_with_another_template_is_deleted_and_refused(body):
    cfn = _Templated(body)
    with pytest.raises(C.ChangeSetError, match="not the one uploaded"):
        C.verify_change_set_template(cfn, stack_name="s", change_set={"ChangeSetName": "cs"}, uploaded=UPLOADED)
    assert cfn.call("delete_change_set") == {"StackName": "s", "ChangeSetName": "cs"}


# ── start_event_watcher ──────────────────────────────────────────────────────


def test_event_watcher_starts_and_stops(mocker):
    seen_seed: list = []

    def fake_watch(cfn, stack_name, seen, stop, poll_interval=2.0):
        seen_seed.extend(seen)
        stop.wait()

    mocker.patch.object(C, "_watch_stack_events", side_effect=fake_watch)
    before = threading.active_count()
    stop = C.start_event_watcher(FakeCfn(), "s")
    stop()
    assert seen_seed == ["old"], "existing events are seeded so they aren't replayed"
    assert threading.active_count() == before


def test_event_watcher_tolerates_missing_stack(mocker):
    class _NoStack(FakeCfn):
        def describe_stack_events(self, StackName):
            raise ClientError({"Error": {"Code": "ValidationError", "Message": "does not exist"}}, "X")

    mocker.patch.object(C, "_watch_stack_events", side_effect=lambda cfn, n, seen, stop, **kw: stop.wait())
    C.start_event_watcher(_NoStack(), "s")()


def test_failed_change_set_is_deleted_and_cleanup_errors_dont_hide_the_cause(capsys):
    cfn = FakeCfn(change_states=[{"Status": "FAILED", "StatusReason": "Template format error"}])
    with pytest.raises(C.ChangeSetError, match="Template format error"):
        _create(cfn)
    assert cfn.call("delete_change_set")["StackName"] == "s"

    class _NoDelete(FakeCfn):
        def delete_change_set(self, **kw):
            raise ClientError({"Error": {"Code": "Throttling", "Message": "slow down"}}, "DeleteChangeSet")

    with pytest.raises(C.ChangeSetError, match="Template format error"):
        _create(_NoDelete(change_states=[{"Status": "FAILED", "StatusReason": "Template format error"}]))
    assert "could not delete failed change set" in capsys.readouterr().out


def test_event_watcher_prints_final_events_on_stop(mocker, capsys):
    """The stack can settle between two polls; stop() polls once more so the
    narration ends on the final COMPLETE line, not on IN_PROGRESS."""
    from datetime import datetime, timezone

    class _Settles(FakeCfn):
        calls_made = 0

        def describe_stack_events(self, StackName):
            self.calls_made += 1
            if self.calls_made == 1:  # seed: history before this deploy
                return {"StackEvents": [{"EventId": "old"}]}
            return {"StackEvents": [{"EventId": "old"}, {
                "EventId": "done", "Timestamp": datetime(2026, 1, 1, tzinfo=timezone.utc),
                "ResourceStatus": "CREATE_COMPLETE", "ResourceType": "AWS::CloudFormation::Stack",
                "LogicalResourceId": "s"}]}

    mocker.patch.object(C, "_watch_stack_events", side_effect=lambda cfn, n, seen, stop, **kw: stop.wait())
    C.start_event_watcher(_Settles(), "s")()
    out = capsys.readouterr().out
    assert "CREATE_COMPLETE" in out and "old" not in out


def test_final_poll_tolerates_a_deleted_stack(mocker, capsys):
    class _Gone(FakeCfn):
        seeded = False

        def describe_stack_events(self, StackName):
            if not self.seeded:
                self.seeded = True
                return {"StackEvents": []}
            raise ClientError({"Error": {"Code": "ValidationError", "Message": "Stack s does not exist"}}, "X")

    mocker.patch.object(C, "_watch_stack_events", side_effect=lambda cfn, n, seen, stop, **kw: stop.wait())
    C.start_event_watcher(_Gone(), "s")()
    assert capsys.readouterr().out == ""


def test_change_set_changes_are_read_across_pages():
    """The data-loss guard must see a replacement listed on a later page."""
    class _Paged(FakeCfn):
        def describe_change_set(self, StackName, ChangeSetName, NextToken=None):
            if NextToken is None:
                return {"Status": "CREATE_COMPLETE", "Changes": [{"n": 1}], "NextToken": "p2"}
            if NextToken == "p2":
                return {"Changes": [{"n": 2}], "NextToken": "p3"}
            return {"Changes": [{"n": 3}]}

    cs = _create(_Paged())
    assert cs["Changes"] == [{"n": 1}, {"n": 2}, {"n": 3}] and "NextToken" not in cs


class _Deleting(FakeCfn):
    """A stack CloudFormation deletes: after the delete, each describe_stacks gives the next status, then none."""

    def __init__(self, statuses: List[str], reason: str = ""):
        super().__init__(status="CREATE_COMPLETE")
        self.after_delete = list(statuses)
        self.reason = reason

    def delete_stack(self, StackName):
        self.calls.append(("delete_stack", StackName))

    def describe_stacks(self, StackName):
        if any(name == "delete_stack" for name, _ in self.calls):
            self.status = self.after_delete.pop(0) if self.after_delete else None
        if self.status is None:
            raise ClientError({"Error": {"Code": "ValidationError",
                                         "Message": f"Stack with id {StackName} does not exist"}}, "DescribeStacks")
        return {"Stacks": [{"StackName": StackName, "StackStatus": self.status, "StackStatusReason": self.reason}]}


def _delete(cfn: FakeCfn, hook=lambda: None) -> None:
    C.delete_stack(cfn, stack_name="acme-dev-polyris-sales-etl", while_deleting=hook, sleep=lambda _: None)


def test_delete_stack_ends_what_holds_it_up_before_the_delete_and_on_every_poll_until_the_stack_is_gone():
    cfn = _Deleting(["DELETE_IN_PROGRESS", "DELETE_IN_PROGRESS"])
    hooks: List[bool] = []

    _delete(cfn, lambda: hooks.append(any(name == "delete_stack" for name, _ in cfn.calls)))

    assert hooks == [False, True, True, True]      # before the delete, then on each of the three polls
    assert cfn.call("delete_stack") == "acme-dev-polyris-sales-etl"


def test_delete_stack_returns_once_the_stack_reads_deleted():
    cfn = _Deleting(["DELETE_COMPLETE"])
    _delete(cfn)
    assert cfn.status == "DELETE_COMPLETE"


def test_a_hook_that_fails_before_the_delete_leaves_the_stack_alone():
    cfn = _Deleting([])

    def denied() -> None:
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "states:ListExecutions"}},
                          "ListExecutions")

    with pytest.raises(ClientError):
        _delete(cfn, denied)
    assert not any(name == "delete_stack" for name, _ in cfn.calls)


def test_a_deletion_that_fails_raises_with_its_reason():
    cfn = _Deleting(["DELETE_FAILED"], reason="The following resource(s) failed to delete: [PipelineStateMachine].")
    with pytest.raises(C.ChangeSetError, match=r"failed to delete: \[PipelineStateMachine\]"):
        _delete(cfn)


def test_a_deletion_that_never_ends_raises(monkeypatch):
    monkeypatch.setattr(C, "STACK_WAIT_MAX_ATTEMPTS", 3)
    cfn = _Deleting(["DELETE_IN_PROGRESS"] * 5)
    with pytest.raises(C.ChangeSetError, match="still being deleted"):
        _delete(cfn)
