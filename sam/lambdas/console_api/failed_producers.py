"""Whether a task waits for an asset because the task that writes it failed.

A ``wait_for`` task sees only facts, and a failure records none (ADR #137 §1): its reasons
say that the data is not there, not why. The page looks the reason up from the rows; nothing is
stored, so a rerun of the producer clears it.

The search starts from the failures of the run's date, not from every pipeline: it reads the specs of
the pipelines that have one, a few on most days. It names a producer only when the rows say so. A
producer that did not start for the date, or whose run has a date of another form (``2026-11-18T05``),
is not named, nor one that waits itself for the asset of a third pipeline.
"""
import time
from graphlib import TopologicalSorter
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError

from polyris.constants import SETTLED_STATUSES, TaskSpecKey, TaskStatus
from polyris.coordination import asset_conditions, task_row, trigger_rules
from polyris.coordination.partition import partition_date
from polyris.coordination.task_spec import SpecError
from constants import Limits
from dal import asset_events_repo, executions_repo, pipelines_repo, specs_repo
from feed import run_starts
from logger import log

#: The codes the dispatcher writes after an asset's name in a waiting row's reasons (``decide.decide``).
_CODES = (asset_conditions.NO_FACT, asset_conditions.STALE, asset_conditions.MISSING_DATES)
_UPSTREAM_FAILED = TaskStatus.UPSTREAM_FAILED.value
#: A task that failed itself. ``waiting_decision`` is a failure that waits for an operator, 5 hours by default.
_FAILED = {TaskStatus.FAILED.value, TaskStatus.STOPPED.value, TaskStatus.ABORTED.value,
           TaskStatus.WAITING_DECISION.value}
#: Seconds for the whole lookup. It costs up to three reads per pipeline with a failure, and the page has 29 seconds.
BUDGET = 5

#: One run's rows of a pipeline, by task.
Rows = Mapping[str, Mapping[str, Any]]
#: A run's rows, and what ``_held`` makes of them.
Run = Tuple[Rows, Mapping[str, str]]


def missing_assets(item: Mapping[str, Any]) -> Dict[str, str]:
    """The assets a waiting row waits for, each with the dispatcher's code, from its reasons ``{asset}: {code}``."""
    if item.get(task_row.STATUS) != TaskStatus.WAITING.value:
        return {}
    found = {}
    for reason in item.get(task_row.REASONS) or []:
        asset, separator, code = str(reason).rpartition(': ')
        if separator and code in _CODES:
            found[asset] = code
    return found


def of_tasks(date: str, waits: Mapping[str, Mapping[str, str]]) -> Dict[str, Optional[List[Dict[str, str]]]]:
    """For each task of ``waits`` (its ``missing_assets``), the failed producers of its assets for ``date``.

    None when the lookup failed, or found nothing for a task and could not read every pipeline: the page then says
    that it could not check.
    """
    if not waits:
        return {}
    try:
        producers, complete = _producers(date, {a for assets in waits.values() for a in assets})
        # `.consecutive()` may miss an earlier date: when this one has its data, a failure on it is not the reason.
        several = {asset for assets in waits.values() for asset, code in assets.items()
                   if code == asset_conditions.MISSING_DATES}
        written = {(asset, asset_conditions.MISSING_DATES) for asset in several & {p['asset'] for p in producers}
                   if _has_fact(asset, date)}
    except (ClientError, BotoCoreError, TimeoutError) as e:
        log.error("failed_producers", "Could not look for failed producers", date=date, error=str(e))
        return {task: None for task in waits}
    found = {task: [p for p in producers if p['asset'] in assets and (p['asset'], assets[p['asset']]) not in written]
             for task, assets in waits.items()}
    return {task: failed if failed or complete else None for task, failed in found.items()}


def _failure(asset: str, pipeline: str, task: str, runs: Sequence[Run]) -> Optional[Dict[str, str]]:
    """What keeps ``task`` from writing ``asset``, from the date's runs of its pipeline, newest first: the failure of
    its latest run. None also while another of these runs may still write the asset."""
    runs = [(rows, held) for rows, held in runs if task in rows]
    if not runs or any(rows[task].get('status') not in SETTLED_STATUSES and task not in held for rows, held in runs):
        return None
    rows, held = runs[0]
    failed = held.get(task, task if rows[task].get('status') == _UPSTREAM_FAILED else None)
    if failed is None:
        return None
    return {'asset': asset, 'pipeline_name': pipeline, 'task_name': task, 'failed_task': failed,
            'status': str(rows[failed]['status'])}


def _held(rows: Rows, specs: Mapping[str, Mapping[str, Any]]) -> Dict[str, str]:
    """Each task of a run that a failure keeps from running, with the task that failed: itself or one before it.

    The trigger rules are the engine's (``trigger_rules.held_by``), never read here. The index of these rows has no
    ``skip_origin``, so an upstream that its own rule skipped counts as one an operator skipped.
    """
    held: Dict[str, str] = {}
    before = {task: [d for d in specs.get(task, {}).get(TaskSpecKey.DEPENDENCIES.value, ()) if d in rows]
              for task in rows}
    for task in TopologicalSorter(before).static_order():
        status = rows[task].get('status')
        if status in _FAILED:
            held[task] = task
        elif status in (TaskStatus.WAITING.value, _UPSTREAM_FAILED) and any(d in held for d in before[task]):
            holder = trigger_rules.held_by(
                specs[task][TaskSpecKey.TRIGGER_RULE.value], [str(rows[d].get('status')) for d in before[task]],
                [d in held for d in before[task]])
            if holder is not None:
                held[task] = held[before[task][holder]]
    return held


def _producers(date: str, assets: Set[str]) -> Tuple[List[Dict[str, str]], bool]:
    """The ``_failure`` of each task that writes one of ``assets``, in the pipelines with a failure on ``date``, and
    whether every such pipeline could be read; ``TimeoutError`` past the budget, as when hundreds of pipelines failed at once."""
    deadline = time.monotonic() + BUDGET
    failures = executions_repo.query_by_date(date, max_items=Limits.MAX_SCAN_ITEMS, projection='pipeline_name',
                                             filter_expr=Attr('status').is_in(sorted(_FAILED | {_UPSTREAM_FAILED})))
    found: List[Dict[str, str]] = []
    complete = True
    for pipeline in sorted({str(row['pipeline_name']) for row in failures}):
        if time.monotonic() > deadline:
            raise TimeoutError(f"not every pipeline with a failure was read in {BUDGET} s")
        entry = pipelines_repo.get(pipeline)
        try:
            specs = {task[TaskSpecKey.TASK_ID.value]: task
                     for task in (specs_repo.deployed_tasks(entry) if entry else [])}
        except SpecError as e:
            log.error("failed_producers", "Could not read a pipeline's specs", pipeline_name=pipeline, error=str(e))
            complete = False
            continue
        writes = [(outlet['name'], name) for name, task in specs.items()
                  for outlet in task.get(TaskSpecKey.OUTLETS.value) or [] if outlet['name'] in assets]
        if writes:
            runs = [(rows, _held(rows, specs)) for rows in _runs(pipeline, date)]
            found += filter(None, (_failure(asset, pipeline, name, runs) for asset, name in writes))
    return found, complete


def _has_fact(asset: str, date: str) -> bool:
    day = partition_date(date)
    return any(True for _ in asset_events_repo.facts(asset, first=day, last=day))


def _runs(pipeline: str, date: str) -> List[Rows]:
    rows = executions_repo.rows_of_pipeline_date(pipeline, date)
    starts = run_starts(rows)
    runs: Dict[str, Dict[str, Mapping[str, Any]]] = {run: {} for run in starts}
    for row in rows:
        if row.get('pipeline_execution') in runs:
            runs[row['pipeline_execution']][str(row.get('task_name', ''))] = row
    return [runs[run] for run in sorted(runs, key=lambda run: (starts[run], run), reverse=True)]
