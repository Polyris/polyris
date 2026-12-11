"""Settings → Telemetry: what the platform sends, and the switch that stops it (ADR #143 §5).

GET /api/telemetry  → the setting, the installation id, the last ping as sent with its answer, and the next ping
PUT /api/telemetry  → {"setting": "enable" | "disable"}: writes the setting, the last write wins

Free in every build: anyone who can act in the console may turn telemetry off or
on (PUT needs the ``write`` scope, like every console action). Neither route
calls the receiver: only the sweeper sends (§1). The next ping is built when the
page opens, by the code that builds the sweeper's (``polyris.telemetry.build``),
from the same reads: every pipeline of the registry with its spec version, and
the run rows of the UTC day before (``telemetry.runs_day``).
"""
import os
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List

from botocore.exceptions import BotoCoreError, ClientError

from polyris import telemetry
from polyris.coordination.task_spec import SpecError
from polyris.coordination.times import format_utc
from constants import Limits
from dal import executions_repo, pipelines_repo, specs_repo
from dal.executions_repo import IndexBuilding
from logger import log
from response import cors_response, error_response, safe_parse_body


def _native(value: Any) -> Any:
    """DynamoDB's numbers as JSON numbers: ``cors_response`` would write a ``Decimal`` as a string."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _native(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_native(v) for v in value]
    return value


def _tasks_of(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A pipeline's tasks as the sweeper counts them: none before 1.3, or when its version cannot be read."""
    try:
        return specs_repo.deployed_tasks(item)
    except SpecError as e:
        log.warn('telemetry', "A pipeline's task specs cannot be read; the ping counts no task of it",
                 pipeline_name=item.get('pipeline_name', ''), error=str(e))
        return []


def next_ping(row: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    """The ping the sweeper would send at ``now``, built from the same reads as its own: every page of the registry,
    and the run rows of ``telemetry.runs_day``."""
    pipelines = [telemetry.pipeline(item, _tasks_of(item))
                 for item in pipelines_repo.list_all(max_items=Limits.MAX_SCAN_ITEMS) if telemetry.is_pipeline(item)]
    runs = executions_repo.runs_started(telemetry.runs_day(now))
    return telemetry.build(row=row, pipelines=pipelines, runs=runs, now=now, region=os.environ.get('AWS_REGION', ''))


def _state(row: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    """What Settings → Telemetry shows. A next ping that cannot be built, or a row that cannot be read
    (Principle #51), says why; the switch still works."""
    row = _native(row or {})
    preview, at, error = None, None, None
    try:
        at = telemetry.next_ping_at(row, now)
        preview = next_ping(row, at or now)       # for its own time: the runs of the day before it, so far
    except (ClientError, BotoCoreError, IndexBuilding, telemetry.RowError) as e:
        log.error('telemetry', 'Could not build the next ping', error=str(e))
        error = f'{type(e).__name__}: {e}'
    return {
        'setting': row.get(telemetry.SETTING),
        'installation_id': row.get(telemetry.INSTALLATION_ID),
        'last_ping': row.get(telemetry.LAST_PING),
        'next_ping_at': format_utc(at) if at else None,
        'next_ping': preview,
        'next_ping_error': error,
        'link': telemetry.LINK,
    }


def get_telemetry(event: Dict) -> Dict:
    """The telemetry setting, the last ping and the next one."""
    try:
        row = executions_repo.telemetry_row()
    except (ClientError, BotoCoreError) as e:
        log.error('telemetry', 'Failed to read the telemetry row', error=str(e))
        return cors_response(500, {'error': str(e)})
    return cors_response(200, _state(row or {}, datetime.now(timezone.utc)))


def put_telemetry(event: Dict) -> Dict:
    """Write the setting; the first enable also writes the installation id and starts the 24-hour wait."""
    body, err = safe_parse_body(event)
    if err:
        return err
    try:
        setting = telemetry.parse_setting((body or {}).get('setting'))
    except ValueError as e:
        return error_response(400, 'INVALID_SETTING', str(e))
    now = datetime.now(timezone.utc)
    update = telemetry.setting_update(setting, now=now)
    try:
        executions_repo.update(telemetry.ROW_KEY, update['UpdateExpression'],
                               expr_values=update['ExpressionAttributeValues'],
                               expr_names=update['ExpressionAttributeNames'])
        row = executions_repo.telemetry_row()
    except (ClientError, BotoCoreError) as e:
        log.error('telemetry', 'Failed to write the telemetry setting', setting=setting, error=str(e))
        return cors_response(500, {'error': str(e)})
    log.info('telemetry', 'Telemetry setting written', setting=setting)
    return cors_response(200, _state(row or {}, now))


def register(router) -> None:
    """Register the telemetry routes: free in every build (ADR #143 §5)."""
    router.add('GET', '/api/telemetry', get_telemetry, None)
    router.add('PUT', '/api/telemetry', put_telemetry, None)
