"""Deploy a CloudFormation template through a change set (ADR #131).

Shared by ``polyris-deploy`` (pipeline stacks) and ``polyris-up`` (the
platform stack), so neither needs the ``aws`` CLI: everything goes through
boto3. Also hosts the stack-event narration both commands print while
CloudFormation works.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

from botocore.exceptions import BotoCoreError, ClientError, WaiterError

from ._ansi import CYAN, GREEN, RED, RESET, YELLOW

# CloudFormation's TemplateBody limit; larger templates must go through S3.
TEMPLATE_BODY_LIMIT = 51_200

# A FAILED change set with one of these reasons just means "nothing to do".
_NO_CHANGES_MARKERS = ("didn't contain changes", "No updates are to be performed")

# Stack waiters: poll every 10 s for up to an hour, like the console.
STACK_WAIT_DELAY_S = 10
STACK_WAIT_MAX_ATTEMPTS = 360
_CHANGE_SET_MAX_WAIT_S = 600


class ChangeSetError(Exception):
    """CloudFormation refused or failed the change; the message says why."""


class StackStillRunning(ChangeSetError):
    """This command stopped watching a change that CloudFormation still makes: nothing is known to have failed."""


def describe_stack(cfn, stack_name: str) -> Optional[Dict[str, Any]]:
    """The describe_stacks entry for ``stack_name``, or None if it doesn't exist."""
    try:
        stacks = cfn.describe_stacks(StackName=stack_name)["Stacks"]
    except ClientError as e:
        if "does not exist" in str(e):
            return None
        raise
    return stacks[0] if stacks else None


def all_stacks(cfn) -> List[Dict[str, Any]]:
    """Every stack in the region (all describe_stacks pages)."""
    stacks: List[Dict[str, Any]] = []
    for page in cfn.get_paginator("describe_stacks").paginate():
        stacks.extend(page.get("Stacks", []))
    return stacks


def stack_status(cfn, stack_name: str) -> Optional[str]:
    """The stack's status, "" if CloudFormation didn't report one, None if it doesn't exist."""
    stack = describe_stack(cfn, stack_name)
    return None if stack is None else stack.get("StackStatus", "")


def create_change_set(
    cfn,
    *,
    stack_name: str,
    capabilities: Iterable[str],
    template_body: Optional[str] = None,
    template_url: Optional[str] = None,
    parameters: Iterable[Dict[str, Any]] = (),
    tags: Optional[List[Dict[str, str]]] = None,
    poll_interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Optional[Dict[str, Any]]:
    """Create a change set for ``stack_name`` and wait until it is ready.

    Picks CREATE or UPDATE from the stack's current state. Returns the
    described change set, or None when the template and parameters change
    nothing (the change set is deleted again). Raises ChangeSetError for a
    stack that can't be updated or a change set that fails.
    """
    if (template_body is None) == (template_url is None):
        raise ValueError("Pass exactly one of template_body / template_url")
    status = stack_status(cfn, stack_name)
    if status == "ROLLBACK_COMPLETE":
        raise ChangeSetError(
            f"Stack {stack_name} is in ROLLBACK_COMPLETE (its first create failed) and can't be updated. "
            f"Delete it, then deploy again."
        )
    if status == "UPDATE_ROLLBACK_FAILED":
        raise ChangeSetError(
            f"Stack {stack_name} is UPDATE_ROLLBACK_FAILED: its last update failed, and so did the rollback. "
            f"Finish the rollback with the install permissions (a pipeline author's deploy policy does not grant "
            f"cloudformation:ContinueUpdateRollback): "
            f"aws cloudformation continue-update-rollback --stack-name {stack_name} "
            f"(add --resources-to-skip with the resources its events name). Then deploy again."
        )
    if status and status.endswith("_IN_PROGRESS") and status != "REVIEW_IN_PROGRESS":
        raise ChangeSetError(f"Stack {stack_name} is busy ({status}). Try again when it finishes.")
    change_set_type = "CREATE" if status in (None, "REVIEW_IN_PROGRESS") else "UPDATE"

    name = f"polyris-{int(time.time() * 1000)}"
    kwargs: Dict[str, Any] = {
        "StackName": stack_name,
        "ChangeSetName": name,
        "ChangeSetType": change_set_type,
        "Capabilities": list(capabilities),
        "Parameters": list(parameters),
    }
    if template_body is not None:
        kwargs["TemplateBody"] = template_body
    else:
        kwargs["TemplateURL"] = template_url
    if tags is not None:
        kwargs["Tags"] = tags
    cfn.create_change_set(**kwargs)

    waited = 0.0
    while True:
        cs = cfn.describe_change_set(StackName=stack_name, ChangeSetName=name)
        state = cs.get("Status")
        if state == "CREATE_COMPLETE":
            # Changes are paginated; callers inspect all of them (the data-loss
            # guard must see a table replacement even on a later page).
            next_token = cs.get("NextToken")
            while next_token:
                page = cfn.describe_change_set(StackName=stack_name, ChangeSetName=name, NextToken=next_token)
                cs.setdefault("Changes", []).extend(page.get("Changes", []))
                next_token = page.get("NextToken")
            cs.pop("NextToken", None)
            cs.setdefault("ChangeSetName", name)
            cs["ChangeSetType"] = change_set_type
            return cs
        if state == "FAILED":
            reason = cs.get("StatusReason", "")
            if any(marker in reason for marker in _NO_CHANGES_MARKERS):
                cfn.delete_change_set(StackName=stack_name, ChangeSetName=name)
                return None
            try:  # a failed change set is clutter on the stack; removing it is best-effort
                cfn.delete_change_set(StackName=stack_name, ChangeSetName=name)
            except ClientError as e:
                print(f"  (could not delete failed change set {name}: {e})")
            raise ChangeSetError(f"Change set failed: {reason}")
        if waited >= _CHANGE_SET_MAX_WAIT_S:
            raise ChangeSetError(f"Change set {name} still {state} after {_CHANGE_SET_MAX_WAIT_S}s.")
        sleep(poll_interval)
        waited += poll_interval


def wait_for_stack(cfn, *, stack_name: str, waiter: str) -> None:
    """Block until a stack operation settles. Raises botocore's WaiterError on failure.

    The one place stacks are waited on. The WaiterConfig is a literal at the
    call so it type-checks against boto3-stubs' WaiterConfigTypeDef (a TypedDict;
    a plain ``dict[str, int]`` constant doesn't).
    """
    cfn.get_waiter(waiter).wait(
        StackName=stack_name,
        WaiterConfig={"Delay": STACK_WAIT_DELAY_S, "MaxAttempts": STACK_WAIT_MAX_ATTEMPTS},
    )


def delete_stack(
    cfn,
    *,
    stack_name: str,
    while_deleting: Callable[[], None],
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Delete a stack and block until it is gone, calling ``while_deleting`` before the delete and on every poll.

    The hook ends what would hold the deletion up: a state machine that CloudFormation deletes waits for
    its running executions, and until it is deleting a run can still start on it (``polyris.executions``).
    Its first call comes before the delete, so a denied call of its own changes nothing. Raises
    ChangeSetError when the deletion fails or still runs after an hour.
    """
    while_deleting()
    cfn.delete_stack(StackName=stack_name)
    for _ in range(STACK_WAIT_MAX_ATTEMPTS):
        while_deleting()
        stack = describe_stack(cfn, stack_name)
        if stack is None or stack.get("StackStatus") == "DELETE_COMPLETE":
            return
        if stack.get("StackStatus") == "DELETE_FAILED":
            raise ChangeSetError(
                f"Stack {stack_name} was not deleted: {stack.get('StackStatusReason') or 'DELETE_FAILED'}. "
                f"The events above (or the CloudFormation console) name the failing resource."
            )
        sleep(STACK_WAIT_DELAY_S)
    raise ChangeSetError(f"Stack {stack_name} is still being deleted after an hour.")


def _as_document(template: Any) -> Any:
    """A template as GetTemplate returns it (boto3 parses a JSON body) or as it was uploaded, as one value."""
    if isinstance(template, str):
        try:
            return json.loads(template)
        except ValueError:
            return template  # not JSON: compared as the text it is
    return template


def verify_change_set_template(cfn, *, stack_name: str, change_set: Dict[str, Any], uploaded: str) -> None:
    """Refuse a change set whose template is not the one uploaded for it.

    A template that goes through S3 (polyris-deploy's over the inline limit, polyris-up's always) could be
    swapped by another writer of the bucket between the upload and the change set; CloudFormation would then run the swapped one with the caller's
    rights. The change set's own template (``TemplateStage=Original``) is compared with the uploaded text;
    on a mismatch the change set is deleted and ChangeSetError says why.
    """
    name = change_set["ChangeSetName"]
    got = cfn.get_template(StackName=stack_name, ChangeSetName=name, TemplateStage="Original")["TemplateBody"]
    if _as_document(got) == _as_document(uploaded):
        return
    cfn.delete_change_set(StackName=stack_name, ChangeSetName=name)
    raise ChangeSetError(
        f"The template of change set {name} is not the one uploaded for {stack_name}: the object was changed "
        f"between its upload and the change set. Nothing was deployed; the change set is deleted. Check who "
        f"may write the bucket it was uploaded to.")


def execute_change_set(
    cfn,
    *,
    stack_name: str,
    change_set: Dict[str, Any],
    disable_rollback: bool = False,
) -> None:
    """Execute a ready change set and block until the stack settles.

    With ``disable_rollback`` a failed operation keeps what it already changed
    (``UPDATE_FAILED``) instead of rolling back, so it can be fixed forward.
    Raises StackStillRunning when the wait ends before the stack does, any other
    ChangeSetError when the change failed.
    """
    if disable_rollback:
        cfn.execute_change_set(StackName=stack_name, ChangeSetName=change_set["ChangeSetName"], DisableRollback=True)
    else:
        cfn.execute_change_set(StackName=stack_name, ChangeSetName=change_set["ChangeSetName"])
    created = change_set.get("ChangeSetType") == "CREATE"
    waiter_name = "stack_create_complete" if created else "stack_update_complete"
    try:
        wait_for_stack(cfn, stack_name=stack_name, waiter=waiter_name)
    except BotoCoreError as e:      # a WaiterError, or an error that never reached AWS: see _still_running
        unseen = _still_running(e)
        if unseen:
            raise StackStillRunning(
                f"Stack {stack_name}: {unseen}. CloudFormation goes on without this command. Once the stack's status "
                f"no longer ends in _IN_PROGRESS (see the CloudFormation console), run the same command again: it "
                f"finishes what is left, or tries the change again if it was rolled back.") from e
        raise ChangeSetError(
            f"Stack {stack_name} did not finish: {e}. The events above (or the CloudFormation console) "
            f"name the failing resource."
        )


def _still_running(error: BotoCoreError) -> Optional[str]:
    """Why a wait ended before its stack did; None when the change failed.

    Either the hour of the wait is over, or the status can no longer be read: AWS refuses the caller, as when a
    role's session expires during the wait, or the call never reaches AWS (an expired SSO login, a lost network),
    which botocore raises as it is, not as a WaiterError. A rollback in progress is a failure, and a stack that
    does not exist (``ValidationError``) is one too.
    """
    unread: Any = error
    if isinstance(error, WaiterError):
        answer: Dict[str, Any] = dict(error.last_response)      # botocore's stubs type its values as object
        refused = answer.get("Error") or {}
        if not refused or refused.get("Code") == "ValidationError":
            stacks = answer.get("Stacks") or [{}]
            status = str(stacks[0].get("StackStatus", ""))
            running = status.endswith("_IN_PROGRESS") and "ROLLBACK" not in status
            return f"still {status} after an hour" if running else None
        unread = f"{refused.get('Code')}: {refused.get('Message')}"
    return f"its status can no longer be read ({unread}). If your AWS credentials expired, renew them"


def start_event_watcher(cfn, stack_name: str) -> Callable[[], None]:
    """Start printing new stack events in the background; returns a stop() callable.

    Seeds with the events that already exist, so an update doesn't replay a
    previous deploy's history as if it were happening now.
    """
    seen: set = set()
    try:
        seen.update(e["EventId"] for e in cfn.describe_stack_events(StackName=stack_name)["StackEvents"])
    except Exception:  # noqa: BLE001 — narration only; a fresh stack has no events yet
        pass
    stop = threading.Event()
    thread = threading.Thread(target=_watch_stack_events, args=(cfn, stack_name, seen, stop), daemon=True)
    thread.start()

    def _stop() -> None:
        stop.set()
        thread.join(timeout=5)
        # The stack can settle between two polls; one last poll prints its
        # final events (e.g. the stack's own CREATE_COMPLETE) instead of
        # ending the narration on IN_PROGRESS lines.
        _print_new_events(cfn, stack_name, seen)
    return _stop


def _colorize_status(status: str) -> str:
    """Color a CloudFormation ResourceStatus by outcome: red for
    failed/rollback, green for complete, cyan for in-progress, yellow for
    anything else (e.g. REVIEW_IN_PROGRESS). Plain text if stdout isn't a
    real terminal (checked at call time, not cached, so tests can patch
    sys.stdout.isatty directly)."""
    if not sys.stdout.isatty():
        return status
    if "FAILED" in status or "ROLLBACK" in status:
        color = RED
    elif "COMPLETE" in status:
        color = GREEN
    elif "IN_PROGRESS" in status:
        color = CYAN
    else:
        color = YELLOW
    return f"{color}{status}{RESET}"


def _watch_stack_events(
    cfn_client,
    stack_name: str,
    seen_event_ids: set,
    stop_event: threading.Event,
    poll_interval: float = 2.0,
) -> None:
    """Print new CloudFormation stack events as they happen, until
    stop_event is set.

    Purely observational — only reads describe_stack_events; never raises,
    so a polling hiccup (or the stack not existing yet, on a fresh CREATE)
    can never affect the actual deploy outcome, which is driven entirely by
    the change set this runs alongside.

    `seen_event_ids` must already be seeded (by the caller) with any events
    that existed BEFORE this deploy started — CloudFormation keeps full
    event history per stack across past deploys, so without seeding, the
    first poll here would print old, unrelated events from a previous
    deploy as if they were happening right now.
    """
    while not stop_event.is_set():
        _print_new_events(cfn_client, stack_name, seen_event_ids)
        stop_event.wait(poll_interval)


def _print_new_events(cfn_client, stack_name: str, seen_event_ids: set) -> None:
    """One poll: print the events not seen yet, oldest first. Never raises."""
    try:
        events = cfn_client.describe_stack_events(StackName=stack_name)["StackEvents"]
        new_events = [e for e in events if e["EventId"] not in seen_event_ids]
        new_events.sort(key=lambda e: e["Timestamp"])
        for e in new_events:
            seen_event_ids.add(e["EventId"])
            reason = f" — {e['ResourceStatusReason']}" if e.get("ResourceStatusReason") else ""
            status_colored = _colorize_status(e["ResourceStatus"])
            # Pad the RAW status (not the color-escaped string) so
            # ANSI codes don't throw off the column alignment.
            padding = " " * max(0, 28 - len(e["ResourceStatus"]))
            print(f"    {status_colored}{padding} {e['ResourceType']:<32} {e['LogicalResourceId']}{reason}")

    except Exception as e:
        # Deliberately broad, and deliberately not narrowed to
        # (ClientError, BotoCoreError): this is *narration*, wrapping both the
        # AWS call and the event formatting below it. The deploy's
        # correctness does not depend on it, but a traceback from it
        # mid-deploy — or a dead poller — is worse than a skipped tick.
        # ADR #28's narrow rule is for paths whose failure means something;
        # this one's does not. What Principle #11 forbids is the *silent*
        # swallow this used to be (`pass`, no comment), so it says so.
        #
        # "does not exist" is expected on the first few polls of a CREATE
        # (and on the final poll after a DELETE): suppress that case to avoid
        # confusing "progress poll skipped" output.
        if "does not exist" not in str(e):
            print(f"    (progress poll skipped: {e})")


