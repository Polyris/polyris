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
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError

from polyris.constants import SETTLED_STATUSES, TaskSpecKey, TaskStatus, TriggerRule
from polyris.coordination import asset_conditions, task_row
from polyris.coordination.partition import partition_date
from polyris.coordination.task_spec import SpecError
from constants import Limits
from dal import asset_events_repo, executions_repo, pipelines_repo, specs_repo
from feed import run_starts
from logger import log

#: The codes the dispatcher writes after an asset's name in a waiting row's reasons (``decide.decide``).
_CODES = (asset_conditions.NO_FACT, asset_conditions.STALE, asset_conditions.MISSING_DATES)
_DECISION = TaskStatus.WAITING_DECISION.value
_UPSTREAM_FAILED = TaskStatus.UPSTREAM_FAILED.value
#: A task that failed itself. ``waiting_decision`` is a failure that waits for an operator, 5 hours by default.
_FAILED = {TaskStatus.FAILED.value, TaskStatus.STOPPED.value, TaskStatus.ABORTED.value, _DECISION}
#: Rules that may start a task while an upstream of it waits for a decision: that one does not hold the task.
_FIRST_OUTCOME = {TriggerRule.ONE_SUCCESS, TriggerRule.ONE_FAILED}
#: Seconds for the whole lookup. It costs up to three reads per pipeline with a failure, and the page has 29 seconds.
BUDGET = 5

#: One run's rows of a pipeline, by task.
Rows = Mapping[str, Mapping[str, Any]]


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

    None for every task when the lookup failed: the page then says that it could not check.
    """
    if not waits:
        return {}
    try:
        producers = [p for p in _producers(date, {a for assets in waits.values() for a in assets}) if p.failed]
        # `.consecutive()` may miss an earlier date: when this one has its data, a failure on it is not the reason.
        several = {asset for assets in waits.values() for asset, code in assets.items()
                   if code == asset_conditions.MISSING_DATES}
        written = {(asset, asset_conditions.MISSING_DATES) for asset in several & {p.asset for p in producers}
                   if _has_fact(asset, date)}
    except (ClientError, BotoCoreError, SpecError, TimeoutError) as e:
        log.error("failed_producers", "Could not look for failed producers", date=date, error=str(e))
        return {task: None for task in waits}
    return {task: [p.failed for p in producers if p.failed and p.asset in assets
                   and (p.asset, assets[p.asset]) not in written] for task, assets in waits.items()}


class _Producer:
    """A task that writes ``asset``, with the date's runs of its pipeline that have it, newest first."""

    def __init__(self, asset: str, pipeline: str, task: str, runs: Sequence[Rows],
                 specs: Mapping[str, Mapping[str, Any]]):
        self.asset, self.pipeline, self.task = asset, pipeline, task
        self.runs = [rows for rows in runs if task in rows]
        self.specs = specs
        self.failed = self._failure()

    def _failure(self) -> Optional[Dict[str, str]]:
        """What failed in its latest run, or None: also while another of these runs may still write the asset."""
        for rows in self.runs:
            status = rows[self.task].get('status')
            if status not in SETTLED_STATUSES and self._failed_task(rows) is None:
                return None
        failed = self._failed_task(self.runs[0]) if self.runs else None
        if failed is None:
            return None
        return {'asset': self.asset, 'pipeline_name': self.pipeline, 'task_name': self.task,
                'failed_task': failed, 'status': str(self.runs[0][failed]['status'])}

    def _failed_task(self, rows: Rows) -> Optional[str]:
        """The task whose failure keeps this one from writing: itself, or one before it that it waits for or that
        failed it."""
        status = rows[self.task].get('status')
        if status in _FAILED:
            return self.task
        if status == TaskStatus.WAITING.value:
            wanted = {_DECISION}             # a final failure would have decided the task already
        elif status == _UPSTREAM_FAILED:
            wanted = _FAILED
        else:
            return None
        seen: Set[str] = {self.task}
        ahead = [self.task]
        while ahead:
            spec = self.specs.get(ahead.pop(), {})
            if status == TaskStatus.WAITING.value and spec.get(TaskSpecKey.TRIGGER_RULE.value) in _FIRST_OUTCOME:
                continue
            for name in spec.get(TaskSpecKey.DEPENDENCIES.value, ()):
                if name in seen or name not in rows:
                    continue
                seen.add(name)
                if rows[name].get('status') in wanted:
                    return name
                if rows[name].get('status') == status:
                    ahead.append(name)
        return self.task if status == _UPSTREAM_FAILED else None


def _producers(date: str, assets: Set[str]) -> List[_Producer]:
    """The tasks that write one of ``assets``, in the pipelines with a failure on ``date``; ``TimeoutError`` past
    the budget, as when hundreds of pipelines failed at once."""
    deadline = time.monotonic() + BUDGET
    failures = executions_repo.query_by_date(date, max_items=Limits.MAX_SCAN_ITEMS, projection='pipeline_name',
                                             filter_expr=Attr('status').is_in(sorted(_FAILED | {_UPSTREAM_FAILED})))
    found: List[_Producer] = []
    for pipeline in sorted({str(row['pipeline_name']) for row in failures}):
        if time.monotonic() > deadline:
            raise TimeoutError(f"not every pipeline with a failure was read in {BUDGET} s")
        entry = pipelines_repo.get(pipeline)
        tasks = specs_repo.deployed_tasks(entry) if entry else []
        writes: List[Tuple[str, str]] = [
            (outlet['name'], task[TaskSpecKey.TASK_ID.value]) for task in tasks
            for outlet in task.get(TaskSpecKey.OUTLETS.value) or [] if outlet['name'] in assets]
        if not writes:
            continue
        runs = _runs(pipeline, date)
        specs = {task[TaskSpecKey.TASK_ID.value]: task for task in tasks}
        found += [_Producer(asset, pipeline, name, runs, specs) for asset, name in writes]
    return found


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
