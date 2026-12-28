"""Whether a task waits for an asset because the task that writes it failed.

A ``wait_for`` task sees only facts, and a failure records none (ADR #137 §1): its reasons
say that the data is not there, not why. The page looks the reason up from the rows; nothing is
stored, so a rerun of the producer clears it.

The search starts from the failures of the run's date, not from every pipeline: it reads the specs of
the pipelines that have one, a few on most days. It names a producer only when the rows say so. A
producer that did not start for the date, or whose run has a date of another form (``2026-11-18T05``),
is not named.
"""
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError

from polyris.constants import SETTLED_STATUSES, TaskSpecKey, TaskStatus
from polyris.coordination import asset_conditions, task_row
from polyris.coordination.task_spec import SpecError
from constants import Limits
from dal import executions_repo, pipelines_repo, specs_repo
from feed import run_starts
from logger import log

#: The codes the dispatcher writes after an asset's name in a waiting row's reasons (``decide.decide``).
_CODES = (asset_conditions.NO_FACT, asset_conditions.STALE, asset_conditions.MISSING_DATES)
_DECISION = TaskStatus.WAITING_DECISION.value
_UPSTREAM_FAILED = TaskStatus.UPSTREAM_FAILED.value
#: A task that failed itself. ``waiting_decision`` is a failure that waits for an operator, 5 hours by default.
_FAILED = {TaskStatus.FAILED.value, TaskStatus.STOPPED.value, TaskStatus.ABORTED.value, _DECISION}
_SUCCESS = {TaskStatus.SUCCESS.value, TaskStatus.SUCCEEDED.value}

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
        producers = _producers(date, {asset for assets in waits.values() for asset in assets})
    except (ClientError, BotoCoreError, SpecError) as e:
        log.error("failed_producers", "Could not look for failed producers", date=date, error=str(e))
        return {task: None for task in waits}
    return {task: [found for producer in producers if producer.asset in assets
                   for found in [producer.failure(assets[producer.asset])] if found]
            for task, assets in waits.items()}


class _Producer:
    """A task that writes ``asset``, with the date's runs of its pipeline that have it, newest first."""

    def __init__(self, asset: str, pipeline: str, task: str, runs: Sequence[Rows],
                 dependencies: Mapping[str, Sequence[str]]):
        self.asset, self.pipeline, self.task = asset, pipeline, task
        self.runs = [rows for rows in runs if task in rows]
        self.dependencies = dependencies

    def failure(self, code: str) -> Optional[Dict[str, str]]:
        """What failed in its latest run, or None: also while another run of the date may still write the asset."""
        for rows in self.runs:
            status = rows[self.task].get('status')
            if status not in SETTLED_STATUSES and self._failed_task(rows) is None:
                return None
            if code == asset_conditions.MISSING_DATES and status in _SUCCESS:
                return None                  # this date has its fact: another one is missing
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
            for name in self.dependencies.get(ahead.pop(), ()):
                if name in seen or name not in rows:
                    continue
                seen.add(name)
                if rows[name].get('status') in wanted:
                    return name
                if rows[name].get('status') == status:
                    ahead.append(name)
        return self.task if status == _UPSTREAM_FAILED else None


def _producers(date: str, assets: Set[str]) -> List[_Producer]:
    """The tasks that write one of ``assets``, in the pipelines with a failure on ``date``."""
    failures = executions_repo.query_by_date(date, max_items=Limits.MAX_SCAN_ITEMS, projection='pipeline_name',
                                             filter_expr=Attr('status').is_in(sorted(_FAILED | {_UPSTREAM_FAILED})))
    found: List[_Producer] = []
    for pipeline in sorted({str(row['pipeline_name']) for row in failures}):
        entry = pipelines_repo.get(pipeline)
        tasks = specs_repo.deployed_tasks(entry) if entry else []
        writes: List[Tuple[str, str]] = [
            (outlet['name'], task[TaskSpecKey.TASK_ID.value]) for task in tasks
            for outlet in task.get(TaskSpecKey.OUTLETS.value) or [] if outlet['name'] in assets]
        if not writes:
            continue
        runs = _runs(pipeline, date)
        dependencies = {task[TaskSpecKey.TASK_ID.value]: task[TaskSpecKey.DEPENDENCIES.value] for task in tasks}
        found += [_Producer(asset, pipeline, name, runs, dependencies) for asset, name in writes]
    return found


def _runs(pipeline: str, date: str) -> List[Rows]:
    rows = executions_repo.rows_of_pipeline_date(pipeline, date)
    starts = run_starts(rows)
    runs: Dict[str, Dict[str, Mapping[str, Any]]] = {run: {} for run in starts}
    for row in rows:
        if row.get('pipeline_execution') in runs:
            runs[row['pipeline_execution']][str(row.get('task_name', ''))] = row
    return [runs[run] for run in sorted(runs, key=lambda run: (starts[run], run), reverse=True)]
