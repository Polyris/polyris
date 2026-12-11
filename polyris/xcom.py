"""XCom — data passing between tasks.

Two roles:

* :class:`XComArg` — the DSL handle returned by ``task()``,
  used to wire dependencies at pipeline-definition time.
* :func:`pull` — the runtime helper a task calls to fetch the whole output a
  dependency produced. It reads the canonical DynamoDB output store (key
  ``output#pipeline#task#date``); an ``_s3_ref`` pointer a task returned to an
  object it wrote to S3 (the Claim Check pattern) is resolved. The same call works in every task type (Lambda, SFN, ECS, Glue,
  Batch).

The context ``pull("A")`` needs — pipeline name, run date, table — defaults to
environment variables the runtime injects, so inside a task body you just call
``xcom.pull("upstream_task")`` with no arguments.
"""
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Optional, TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    from .task import TaskInstance

# Environment variables the runtime injects into ECS/Glue/Batch task containers so
# ``pull`` needs no arguments there; Lambda/SFN receive the same context as event
# fields instead (their env is fixed at deploy). See docs/features/DATA_PASSING.md.
ENV_PIPELINE = "POLYRIS_PIPELINE_NAME"
ENV_DATE = "POLYRIS_RUN_DATE"
ENV_TABLE = "POLYRIS_TOKENS_TABLE"
ENV_TASK_NAME = "POLYRIS_TASK_NAME"          # set by run_task for Glue, ECS and Batch tasks
#: Set by run_task for Glue, ECS and Batch tasks from 1.3 on (ADR #137 §1, §9): a JSON object from each
#: direct upstream's name to its status and skip origin in this run.
ENV_UPSTREAM_STATUSES = "POLYRIS_UPSTREAM_STATUSES"
ENV_RUN_ID = "POLYRIS_WRAPPER_RUN_ID"        # the task's run_task execution ARN (1.2's name) — used by xcom.push()

# Field name written to DDB by xcom.push() and read by run_task's
# Check_Task_Pushed state. Coupled constant — must match run_task/sfn.tpl.json;
# renaming it here requires the matching template edit in the same commit.
_PUSH_MARKER_FIELD = "_pushed_by_task"

# xcom.py imports nothing else of polyris: polyris-build-lambda copies it alone into a Lambda's package. The
# values below are polyris.constants' (TaskStatus, FAILURE_STATUSES, SkipOrigin); a parity test pins them.
#: An upstream that ended with one of these failed finally in this run (ADR #138 §2): run_task never reads its
#: output, so a task that runs after it never sees an older run's output of the same date (ADR #137 §1).
#: ``stopped`` is final too (ADR #138); ``aborted`` rows were written before 1.3.
_FAILED_FINALLY = frozenset({"failed", "upstream_failed", "aborted", "stopped"})
_SKIPPED = "skipped"
_SUCCESS = "success"
#: The skips whose output a task reads: an operator's, or its run's (``skip_tasks``), which keep the output an
#: earlier run of the date wrote. A skip by a trigger rule leaves no output in this run. With ``success`` this is
#: the set run_task's template reads (``Read_Upstream_Outputs``); a parity test compares the two.
_READABLE_SKIPS = frozenset({"manual", "run"})


class XComError(RuntimeError):
    """Base class for all XCom errors."""


class XComMissingError(XComError):
    """Upstream task has no stored output (never ran, was skipped, or didn't return anything)."""

    def __init__(self, task_name: str, pipeline: Optional[str] = None, date: Optional[str] = None, *,
                 reason: Optional[str] = None):
        self.task_name = task_name
        self.pipeline = pipeline
        self.date = date
        msg = f"no output stored for task '{task_name}'"
        if pipeline and date:
            msg += f" (pipeline '{pipeline}', date '{date}')"
        msg += f" — {reason}" if reason else " — did the task run and return anything?"
        super().__init__(msg)


class XComUpstreamFailedError(XComError):
    """Upstream task failed finally in this run (failed, upstream_failed, stopped); it has no output to read.

    ``status`` stays readable on the exception. Caller opted for loud errors."""

    def __init__(self, task_name: str, status: str):
        self.task_name = task_name
        self.status = status
        super().__init__(
            f"upstream '{task_name}' did not succeed (status: {status}), so it has no output in this run. "
            f"Pass raise_on_failure=False to xcom.get() to get None instead."
        )


class XComTruncatedError(XComError):
    """Upstream output too large for inline transport, and DDB fallback also unavailable."""

    def __init__(self, task_name: str, size_bytes: Optional[int] = None):
        self.task_name = task_name
        self.size_bytes = size_bytes
        msg = f"output for task '{task_name}' is truncated"
        if size_bytes:
            msg += f" ({size_bytes} bytes)"
        msg += (
            " — use Claim Check pattern: write to S3 and return "
            "{'_s3_ref': 's3://...'}. See docs/features/DATA_PASSING.md#large-outputs--claim-check-pattern."
        )
        super().__init__(msg)


class XComManuallyResolvedError(XComError):
    """Upstream has no organic output — the Console wrote a synthetic marker
    when an operator resolved the task via UI (mark_success / skip / fail / stop).

    The marker fields (``_manually_resolved`` / ``_resolution`` / ``_reason`` /
    ``_operator`` / ``_pipeline_execution``) are metadata, not payload. Reading
    them as if they were data is almost always a bug — the whole reason a
    resolution needed a human is that the task never produced real output.

    Loud by default. To read the marker anyway (e.g. to inspect the operator's
    ``reason`` or route on the ``resolution``), pass ``raise_on_manual=False``.

    When the marker carries ``_pipeline_execution``, the error message names
    the specific pipeline run that produced it — useful for spotting cross-run
    bleed (the ``output#{pipeline}#{task}#{date}`` row is date-scoped, so a
    downstream task in a different same-date run reads the same marker until
    a new organic output overwrites it).
    """

    def __init__(self, task_name: str, resolution: str, operator: str, reason: str,
                 pipeline_execution: str = ""):
        self.task_name = task_name
        self.resolution = resolution
        self.operator = operator
        self.reason = reason
        self.pipeline_execution = pipeline_execution
        detail = f"resolution: {resolution}, operator: {operator}"
        if reason:
            detail += f", reason: {reason}"
        if pipeline_execution:
            detail += f", pipeline_execution: {pipeline_execution}"
        super().__init__(
            f"upstream '{task_name}' has no organic output — it was manually "
            f"resolved via Console ({detail}). "
            "Pass raise_on_manual=False to xcom.get() to read the marker anyway."
        )


# Marker field names — coupled with `console_api/routes/tasks.py::_write_synthetic_output_marker`.
# Changing any of these here requires the same edit there in the same commit.
_MANUAL_RESOLVED_FIELD = "_manually_resolved"
_MANUAL_RESOLUTION_FIELD = "_resolution"
_MANUAL_REASON_FIELD = "_reason"
_MANUAL_OPERATOR_FIELD = "_operator"
_MANUAL_PIPELINE_EXECUTION_FIELD = "_pipeline_execution"


def _is_manual_marker(value: Any) -> TypeGuard[dict]:
    """True when ``value`` is the synthetic marker written by
    ``console_api::_write_synthetic_output_marker``. The marker is a dict with
    ``_manually_resolved: True`` — other shapes (organic dict outputs that
    happen to include an unrelated ``_manually_resolved`` key set to False /
    a string / etc.) are NOT markers.

    Typed as :class:`TypeGuard[dict]` so mypy narrows ``value`` to ``dict`` in
    the True branch — lets callers pass ``output`` (typed ``Any | None``) to
    :func:`_raise_manual` without a redundant ``isinstance`` narrow."""
    return (
        isinstance(value, dict)
        and value.get(_MANUAL_RESOLVED_FIELD) is True
    )


def _raise_manual(task_name: str, marker: dict) -> None:
    """Raise :class:`XComManuallyResolvedError` from a marker dict. Callers
    check ``_is_manual_marker`` first — this is a small helper so both
    :func:`get` and :func:`pull` produce identical error shapes."""
    raise XComManuallyResolvedError(
        task_name,
        resolution=str(marker.get(_MANUAL_RESOLUTION_FIELD, "unknown")),
        # `_operator` was added in 1.0.0 — older marker records may lack it.
        # Fall back to the same string the backend writes when auth is
        # disabled ("unknown") so the SDK / UI / backend all present one
        # distinct label for "no identity captured".
        operator=str(marker.get(_MANUAL_OPERATOR_FIELD) or "unknown"),
        reason=str(marker.get(_MANUAL_REASON_FIELD) or ""),
        # `_pipeline_execution` added in 1.0.0 to disambiguate cross-run
        # marker bleed (the `output#{pipeline}#{task}#{date}` row is
        # date-scoped). Empty string when absent (older markers).
        pipeline_execution=str(marker.get(_MANUAL_PIPELINE_EXECUTION_FIELD) or ""),
    )


# Backward-compat alias. Existing user code with `except PullError` continues to work
# because PullError now refers to XComMissingError.
#
# 0.99 → 1.0.0 behaviour change: PullError was previously raised for both
# "no output stored" AND "output was truncated and unavailable". In 1.0.0 the
# truncation case gets its own type — XComTruncatedError — when raised via
# xcom.get() (which layers inject → DDB fallback and only raises truncation
# after BOTH fail). xcom.pull() still raises PullError on truncation, matching
# the pre-1.0.0 shape.
#
# Actionable for callers: code catching `except PullError:` continues to catch
# every missing-row case; code that wants to react specifically to
# "truncated and unrecoverable" must migrate to xcom.get() and
# `except XComTruncatedError:`.
#
# Alias mention rule: this is the single canonical explanation of the alias —
# tutorials, examples, and other docs must use `XComMissingError` and refer
# here rather than re-explaining. See docs/CLAUDE.md "Back-compat aliases".
PullError = XComMissingError


class XComArg:
    """Represents the output of a task, used for data passing.

    ``task()`` returns an ``XComArg`` that can be passed to other tasks to declare
    a dependency.
    """
    def __init__(self, task_instance: 'TaskInstance', key: str = "return_value"):
        self.task_instance = task_instance
        self.key = key

    @property
    def task_id(self) -> str:
        return self.task_instance.task.task_id

    def __repr__(self):
        return f"XComArg({self.task_id}.{self.key})"


def _platform_value(name: str) -> Optional[str]:
    """A value run_task gives the task: an environment variable of an ECS or Batch task, or the job argument
    ``--NAME`` of a Glue job, which reaches the script on its command line only (``getResolvedOptions`` reads it
    there). None when the task has neither."""
    value = os.environ.get(name)
    if value:
        return value
    flag = f"--{name}"
    args = sys.argv[1:]
    for i, arg in enumerate(args):
        if arg == flag and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(flag + "="):
            return arg[len(flag) + 1:]
    return None


def _env_upstream(task_name: str) -> Optional[Dict[str, Any]]:
    """The upstream's status and skip origin from ``POLYRIS_UPSTREAM_STATUSES``, which run_task gives a Glue, ECS
    or Batch task (ADR #137 §9); None when the runtime gave none (a Lambda, an EMR step, an older runtime) or
    the name is not a direct upstream."""
    text = _platform_value(ENV_UPSTREAM_STATUSES)
    if not text:
        return None
    try:
        statuses = json.loads(text)
    except ValueError as exc:
        raise XComError(f"{ENV_UPSTREAM_STATUSES} is not JSON: {exc}") from exc
    if not isinstance(statuses, dict):
        raise XComError(f"{ENV_UPSTREAM_STATUSES} must be a JSON object, got {type(statuses).__name__}")
    entry = statuses.get(task_name)
    return entry if isinstance(entry, dict) else None


def _known_upstream(task_name: str, context: Optional[dict]) -> Optional[Dict[str, Any]]:
    """The upstream's status in this run: from the task's event (a Lambda, a state machine), else from
    ``POLYRIS_UPSTREAM_STATUSES`` (Glue, ECS, Batch); None when neither names it."""
    upstream = (context or {}).get("upstream")
    if isinstance(upstream, dict):
        entry = upstream.get(task_name)
        if isinstance(entry, dict) and "status" in entry:
            return entry
    return _env_upstream(task_name)


def _readable(task_name: str, status: Any, skip_origin: Any, *, raise_on_failure: bool,
              raise_on_missing: bool) -> bool:
    """Whether an upstream's output may be read in this run (ADR #137 §1): it succeeded, or an operator or the
    run skipped it. Any other upstream has no output in this run, while the table may hold an older run's of
    the same date: a final failure raises XComUpstreamFailedError, anything else (a skip by a trigger rule, an
    upstream still waiting or running beside a ``one_success`` task) XComMissingError, each naming the status;
    with its flag off, the answer is no."""
    if status == _SUCCESS or (status == _SKIPPED and skip_origin in _READABLE_SKIPS):
        return True
    if status in _FAILED_FINALLY:
        if raise_on_failure:
            raise XComUpstreamFailedError(task_name, str(status))
        return False
    if raise_on_missing:
        reason = ("its trigger rule skipped it in this run" if status == _SKIPPED
                  else f"it has not succeeded in this run (status: {status})")
        raise XComMissingError(task_name, reason=reason)
    return False


def _resolve(value: Optional[str], context: dict, keys: tuple, env: str, what: str) -> str:
    """Resolve a context field: explicit arg > task input (context) > env var."""
    if value is None:
        for k in keys:
            if context.get(k):
                value = context[k]
                break
    if value is None:
        value = _platform_value(env)
    if not value:
        raise PullError(
            f"pull() needs the {what}. In a Lambda pass the event "
            f"(`xcom.pull('t', event)`); run_task gives an ECS or Batch task ${env}, "
            f"and a Glue job the argument --{env}. You can also pass it explicitly."
        )
    return value


def _resolve_s3_pointer(ref: str, s3_client: Any) -> Any:
    """Fetch and parse a JSON object offloaded to S3 (``s3://bucket/key``)."""
    without_scheme = ref[len("s3://"):] if ref.startswith("s3://") else ref
    bucket, _, key = without_scheme.partition("/")
    body = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
    return json.loads(body)


def _get_from_ddb(
    task_name: str,
    event: Optional[dict],
    ddb_client: Any,
    s3_client: Any,
    raise_on_missing: bool,
    raise_on_manual: bool,
) -> Any:
    """Fallback path for :func:`get` — reads from DDB via :func:`pull`.

    Wraps pull()'s legacy ``PullError`` messages into the canonical XCom error
    types so callers get a consistent taxonomy regardless of which read path
    served the request. Threads ``raise_on_manual`` through so the marker
    check fires on the DDB path too.
    """
    try:
        return pull(
            task_name, event,
            ddb_client=ddb_client, s3_client=s3_client,
            raise_on_manual=raise_on_manual,
        )
    except PullError as e:
        msg = str(e)
        if "truncated" in msg:
            # Elevate to XComTruncatedError so message points at Claim Check pattern
            raise XComTruncatedError(task_name) from e
        if not raise_on_missing and ("no output stored" in msg or "needs the" in msg):
            return None
        raise  # PullError == XComMissingError alias; propagates as expected


def pull(
    task_name: str,
    context: Optional[dict] = None,
    *,
    pipeline: Optional[str] = None,
    date: Optional[str] = None,
    table: Optional[str] = None,
    raise_on_manual: bool = True,
    ddb_client: Any = None,
    s3_client: Any = None,
) -> Any:
    """Fetch the whole output that dependency ``task_name`` produced.

    Works the same in every task type — only how the context reaches the task
    differs (an AWS constraint, hidden here):

    * **Lambda** — pass the handler event: ``xcom.pull("upstream", event)``.
      (Its context lives in the event, since Lambda env is fixed at deploy.)
    * **ECS / Batch / Glue** — just ``xcom.pull("upstream")``; run_task provides
      the context in the environment (a Glue job: in its arguments).

    An upstream that has no output in this run (a final failure, a skip by a
    trigger rule, one still waiting or running) raises instead of returning an
    older run's output of the same date: its status comes from the event, or
    from ``POLYRIS_UPSTREAM_STATUSES``.

    Args:
        task_name: the upstream task to read the output of (a declared dependency).
        context: the task's input (e.g. a Lambda event) to read context from.
        pipeline / date / table: override context explicitly (each otherwise comes
            from ``context`` then the ``POLYRIS_*`` env vars).
        raise_on_manual: raise :class:`XComManuallyResolvedError` when the DDB
            row is the synthetic marker written by the Console for a manually-
            resolved task (mark_success / skip / fail / stop via UI). Default
            ``True`` — the marker is metadata, not organic payload, so treating
            it as data is almost always a bug. Pass ``False`` to receive the
            marker dict as-is.
        ddb_client / s3_client: boto3 clients; created on demand if omitted.

    Returns:
        The upstream task's output (parsed JSON), whatever its size.

    Raises:
        PullError: if the task stored nothing, or its output is unavailable;
            also (as ``XComMissingError``) for an upstream with no output in
            this run.
        XComUpstreamFailedError: the upstream failed finally in this run.
        XComManuallyResolvedError: the stored row is a Console-written manual-
            resolution marker (subject to ``raise_on_manual``).
    """
    known = _known_upstream(task_name, context)
    if known is not None:
        # Never an older run's output of the same date for an upstream that has none in this run (ADR #137 §1).
        _readable(task_name, known.get("status"), known.get("skip_origin"), raise_on_failure=True,
                  raise_on_missing=True)
    ctx = context or {}
    pipeline = _resolve(pipeline, ctx, ("pipeline_name", "pipeline"), ENV_PIPELINE, "pipeline name")
    date = _resolve(date, ctx, ("date", "current_date"), ENV_DATE, "run date")
    table = _resolve(table, ctx, ("_polyris_table",), ENV_TABLE, "table name")

    if ddb_client is None:
        import boto3  # pragma: no cover - boto3 client factory; tests inject a client
        ddb_client = boto3.client("dynamodb")  # pragma: no cover

    key = f"output#{pipeline}#{task_name}#{date}"
    resp = ddb_client.get_item(
        TableName=table,
        Key={"execution_name": {"S": key}},
        ConsistentRead=True,          # read just after the upstream's success wrote it
        ProjectionExpression="#r",
        ExpressionAttributeNames={"#r": "result"},
    )
    item = resp.get("Item")
    if not item or "result" not in item:
        raise PullError(
            f"no output stored for task '{task_name}' "
            f"(pipeline '{pipeline}', date '{date}') — did it return anything?"
        )

    try:
        text = item["result"]["S"]
    except KeyError as e:
        raise PullError(f"stored output for task '{task_name}' is not a string: {e}") from e
    try:
        data: Any = json.loads(text)
    except ValueError:
        # A 1.2 run_task stored a string result as it was ("ok", not "\"ok\""); that string is the output.
        data = text

    # A task that wrote its output to S3 returns an _s3_ref pointer (the Claim Check pattern) — resolve it (as console_api's retrieve_result does).
    if isinstance(data, dict) and "_s3_ref" in data:
        if s3_client is None:
            import boto3  # pragma: no cover - boto3 client factory; tests inject a client
            s3_client = boto3.client("s3")  # pragma: no cover
        data = _resolve_s3_pointer(data["_s3_ref"], s3_client)

    if isinstance(data, dict) and data.get("_truncated"):
        raise PullError(
            f"output for task '{task_name}' was truncated and is unavailable "
            "(write a large output to S3 and return an _s3_ref pointer: the Claim Check pattern)."
        )

    # Manual-resolution marker check runs LAST — after _s3_ref resolution and
    # _truncated handling. An organic dict that happens to include a stray
    # `_manually_resolved` key (extremely unlikely user shape) is not a marker
    # unless the field is literally True — `_is_manual_marker` enforces that.
    if raise_on_manual and _is_manual_marker(data):
        _raise_manual(task_name, data)

    return data


def get(
    event: Optional[dict] = None,
    task_name: Optional[str] = None,
    *,
    raise_on_missing: bool = True,
    raise_on_failure: bool = True,
    raise_on_manual: bool = True,
    ddb_client: Any = None,
    s3_client: Any = None,
) -> Any:
    """Read an upstream task's output. Uniform API for every task type.

    Recommended reader — replaces ``event["upstream"][task]["output"]`` (which
    still works but returns raw markers on missing / failed / truncated cases)
    and ``xcom.pull()`` (low-level DDB reader). ``get()`` returns the same value
    ``pull()`` would but with loud, typed errors by default and transparent
    fallback from a truncated inline inject to the full-size DDB row.

    Lookup order:

    1. If ``event["upstream"][task_name]`` exists (Lambda / SFN pre-fetched
       inject), use it. Auto-resolves ``{"_s3_ref": "s3://..."}`` pointers.
       On a ``{"_truncated": true}`` marker, falls back to DDB (which may hold
       the full value up to 350KB).
    2. Otherwise (Glue / ECS / Batch, or an undeclared Lambda dep),
       reads DDB directly via :func:`pull`.

    Args:
        event: Lambda handler event, or ``None`` for service tasks.
        task_name: upstream ``task_id`` to read.
        raise_on_missing: raise :class:`XComMissingError` for a dep with no
            output in this run — none recorded, a skip by its trigger rule, or
            one still waiting or running beside a ``one_success`` task
            (default ``True``). Pass ``False`` to get ``None`` for a soft check.
        raise_on_failure: raise :class:`XComUpstreamFailedError` when the
            upstream failed finally in this run (``failed``,
            ``upstream_failed``, ``stopped``; default ``True``). Pass
            ``False`` with ``trigger_rule="all_done"`` to get ``None`` for it
            instead. An older run's output of the same date is never returned.
        raise_on_manual: raise :class:`XComManuallyResolvedError` when the
            upstream was resolved by an operator via Console UI (mark_success /
            skip / fail / stop) — its recorded "output" is the synthetic
            marker, not real data. Default ``True``: silently returning a
            marker in place of payload is almost always a bug. Pass ``False``
            to receive the marker dict for introspection (e.g. reading the
            operator's ``_reason``).
        ddb_client, s3_client: injected for tests; created on demand otherwise.

    Returns:
        The upstream output — whatever shape it stored (``dict``, ``list``,
        primitive, ``None``).

    Raises:
        ValueError: ``task_name`` was not provided.
        XComMissingError: dep has no recorded output (subject to ``raise_on_missing``).
        XComUpstreamFailedError: upstream failed finally in this run
            (subject to ``raise_on_failure``).
        XComTruncatedError: both the event inject and DDB rows returned
            truncation markers — the actual data is unavailable through this
            path. Use the Claim Check pattern (write to S3, return
            ``{"_s3_ref": "s3://..."}``).
        XComManuallyResolvedError: upstream carries a Console-written manual-
            resolution marker (subject to ``raise_on_manual``). Task's status
            (``success`` after ``mark_success``; ``skip`` / ``failed`` / etc.
            after the matching action) is not the story — human intervention is.

    Examples:
        Lambda handler (declared dep)::

            def handler(event, context):
                sales = xcom.get(event, "extract_sales")
                # sales is whatever extract_sales returned

        Optional dep (``all_done`` trigger)::

            def handler(event, context):
                sales = xcom.get(event, "extract_sales")
                bonus = xcom.get(event, "bonus", raise_on_failure=False,
                                 raise_on_missing=False) or {}

        Glue / ECS / Batch task (no event to pass)::

            from polyris import xcom
            sales = xcom.get(None, "extract_sales")
    """
    if not task_name:
        raise ValueError("xcom.get() requires task_name")

    # 1. Pre-fetched inject path (Lambda / SFN receive event.upstream from run_task)
    if event and isinstance(event, dict):
        upstream = event.get("upstream")
        if isinstance(upstream, dict) and task_name in upstream:
            entry = upstream[task_name]

            # Non-dict entry: malformed / legacy shape — pass through unchanged
            if not isinstance(entry, dict):
                return entry

            output = entry.get("output")

            # Only a success, or a skip by an operator or the run, has an output in this run: run_task
            # passes any other upstream's status alone (ADR #137 §1). An empty {} from a success is a
            # value the task returned, never "missing".
            if not _readable(task_name, entry.get("status"), entry.get("skip_origin"),
                             raise_on_failure=raise_on_failure, raise_on_missing=raise_on_missing):
                return None

            # An output run_task did not inline, past its share of the state's budget: the table has it.
            if "output" not in entry:
                return _get_from_ddb(task_name, event, ddb_client, s3_client, raise_on_missing, raise_on_manual)

            # A human's Mark success / Skip is the story either way — reporting "status: skipped"
            # for a manual skip is less useful than "manually resolved (skip) by <operator>".
            if raise_on_manual and _is_manual_marker(output):
                _raise_manual(task_name, output)

            # Truncated in inject path — try DDB, which may hold the full value
            # (runtime injection cap is ~25KB per dep; DDB result field allows ~350KB)
            if isinstance(output, dict) and output.get("_truncated"):
                try:
                    return _get_from_ddb(task_name, event, ddb_client, s3_client, raise_on_missing, raise_on_manual)
                except XComMissingError:
                    # DDB also empty — the original truncation stands
                    raise XComTruncatedError(task_name, output.get("_size"))

            # S3 Claim Check pointer — resolve transparently
            if isinstance(output, dict) and "_s3_ref" in output:
                if s3_client is None:
                    import boto3  # pragma: no cover - boto3 client factory; tests inject a client
                    s3_client = boto3.client("s3")  # pragma: no cover
                return _resolve_s3_pointer(output["_s3_ref"], s3_client)

            return output

    # 2. Fallback: read from DDB (Glue/ECS/Batch/EMR, or undeclared Lambda dep). A Glue, ECS or Batch
    #    task knows its upstreams' statuses from POLYRIS_UPSTREAM_STATUSES (ADR #137 §9).
    known = _env_upstream(task_name)
    if known is not None and not _readable(task_name, known.get("status"), known.get("skip_origin"),
                                           raise_on_failure=raise_on_failure, raise_on_missing=raise_on_missing):
        return None
    return _get_from_ddb(task_name, event, ddb_client, s3_client, raise_on_missing, raise_on_manual)


# Size cap for a single DDB item (soft limit — DDB hard is 400KB, we leave
# headroom for the row's other fields).
_PUSH_MAX_BYTES = 350_000
#: How long a date's output lives from its latest write: a year (retention.OUTPUT, ADR #137 §5), so a rerun of
#: the past year that skips the task still finds it. A parity test pins the value.
_OUTPUT_TTL_SECONDS = 365 * 24 * 60 * 60


def push(
    value: Any,
    *,
    pipeline: Optional[str] = None,
    task: Optional[str] = None,
    date: Optional[str] = None,
    table: Optional[str] = None,
    run_id: Optional[str] = None,
    ddb_client: Any = None,
) -> None:
    """Store this task's output for downstream reading.

    Required for service tasks (Glue / ECS / Batch) whose run_task only
    sees the AWS API response (JobRunId / TaskArn / QueryExecutionId / etc.) —
    without this call, downstream tasks receive that AWS metadata instead of
    the actual work output.

    Lambda tasks should prefer ``return value`` — see the Lambda note below.

    Args:
        value: JSON-serializable output (``dict``, ``list``, primitive, ``None``).
        pipeline / task / date / table / run_id: context, resolved from
            ``POLYRIS_*`` env vars if omitted. run_task gives them to every
            Glue, ECS and Batch task (a Glue job: as job arguments; an ECS
            task: to each container its overrides name under ``ContainerOverrides``).
        ddb_client: injected for tests; created on demand otherwise.

    Raises:
        XComError: value is not JSON-serializable, or serialized > 350KB.
        XComError: a value run_task gives the task is missing (the task does
            not run under polyris — pass it explicitly to test locally).
        ClientError: DDB UpdateItem failed (permission / throttling).

    Note (Lambda):
        A Lambda passes data by returning it. run_task keeps a push only from
        the run_id of its own execution, which a Lambda's event does not carry,
        and records the handler's return value as the output. This function
        emits a ``UserWarning`` if ``AWS_LAMBDA_FUNCTION_NAME`` is set. See
        DATA_PASSING.md, *Lambda write pattern*.

    Note (cross-account):
        Cross-account tasks (task role in a different AWS account than the
        polyris deployment) cannot call ``xcom.push()`` without additional IAM
        setup — the ``pipeline-tokens`` table is in the polyris account. See docs.

    Coupled with SFN template:
        The ``_pushed_by_task`` marker field and ``pushed_run_id`` field written
        here are read by Check_Task_Pushed in ``run_task/sfn.tpl.json``. Do not
        rename either without a matching template update in the same commit.
    """
    import warnings

    # Lambda-runtime warning — run_task records a Lambda's return value, never its push. Emit
    # once per call so users see it in CloudWatch logs; stacklevel=2 points the
    # warning at the caller's line, not this module.
    if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        warnings.warn(
            "xcom.push() called from a Lambda handler: run_task records the handler's "
            "return value as the output, not a push. Return the value instead. "
            "See docs/features/DATA_PASSING.md#lambda-write-pattern.",
            UserWarning,
            stacklevel=2,
        )

    # Serialize first — fail fast on non-JSON types before touching DDB.
    try:
        serialized = json.dumps(value)
    except TypeError as e:
        raise XComError(
            f"xcom.push() value must be JSON-serializable: {e}. "
            "Convert datetimes to ISO strings, Decimals to floats, custom classes "
            "to dicts, etc. before pushing."
        ) from e

    if len(serialized) > _PUSH_MAX_BYTES:
        raise XComError(
            f"xcom.push() value is {len(serialized)} bytes, exceeds "
            f"{_PUSH_MAX_BYTES} byte DDB item limit. Write the payload to S3 and "
            "push {'_s3_ref': 's3://your-bucket/your-key.json'} instead — the "
            "downstream xcom.get() / pull() will resolve the pointer "
            "transparently. See docs/features/DATA_PASSING.md#large-outputs--claim-check-pattern."
        )

    ctx: dict = {}
    pipeline = _resolve(pipeline, ctx, (), ENV_PIPELINE, "pipeline name")
    date = _resolve(date, ctx, (), ENV_DATE, "run date")
    table = _resolve(table, ctx, (), ENV_TABLE, "table name")

    # POLYRIS_TASK_NAME and POLYRIS_WRAPPER_RUN_ID come from run_task only: convert the generic
    # PullError from _resolve into an XComError that says where they come from.
    try:
        task = _resolve(task, ctx, (), ENV_TASK_NAME, "task name")
    except PullError:
        raise XComError(
            f"xcom.push() requires the '{ENV_TASK_NAME}' environment variable, which "
            "run_task gives every Glue, ECS and Batch task (a Glue job: the argument "
            f"--{ENV_TASK_NAME}). For local testing, pass task=... explicitly."
        ) from None

    try:
        run_id = _resolve(run_id, ctx, (), ENV_RUN_ID, "run_task execution id")
    except PullError:
        raise XComError(
            f"xcom.push() requires the '{ENV_RUN_ID}' environment variable, which "
            "run_task gives every Glue, ECS and Batch task: it keeps an earlier run's "
            "push from counting as this run's. For local testing, pass run_id=... explicitly."
        ) from None

    if ddb_client is None:
        import boto3  # pragma: no cover - boto3 client factory; tests inject a client
        ddb_client = boto3.client("dynamodb")  # pragma: no cover

    key_name = f"output#{pipeline}#{task}#{date}"
    now = datetime.now(timezone.utc)
    ddb_client.update_item(
        TableName=table,
        Key={"execution_name": {"S": key_name}},
        UpdateExpression=(
            "SET #r = :r, #p = :p, pushed_at = :now, pushed_run_id = :rid, "
            "task_name = :tn, #ttl = :ttl ADD push_count :one"
        ),
        ExpressionAttributeNames={"#r": "result", "#p": _PUSH_MARKER_FIELD, "#ttl": "ttl"},
        ExpressionAttributeValues={
            ":r": {"S": serialized},
            ":p": {"BOOL": True},
            ":now": {"S": now.isoformat()},
            ":ttl": {"N": str(int(now.timestamp()) + _OUTPUT_TTL_SECONDS)},
            ":rid": {"S": run_id},
            ":tn": {"S": task},
            ":one": {"N": "1"},
        },
    )
