"""Why the data a task waits for is not there: its producer failed (``failed_producers``).

`finance.report` waits for `orders/daily`, which `orders.make_orders` writes after `extract`. The rows and
specs are on moto tables, and the answer is `/api/pipeline-status`'s.
"""
import importlib
import json
from datetime import timedelta

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from tests.runs_kit import days_ago, freeze, kit, open_registry, open_tables, put_run, put_task
from tests.specs_kit import deploy_specs, spec, use_specs_table

DATE = '2026-11-20'
ASSET = 'orders/daily'
WRITES = {'outlets': [{'name': ASSET, 'uri': 's3://lake/orders/'}]}


@pytest.fixture
def world(mocker):
    with mock_aws():
        resource = boto3.resource('dynamodb', region_name='us-east-1')
        table = open_tables(mocker, resource)
        use_specs_table(mocker, resource)
        freeze(mocker, 'routes.pipelines_list')
        registry = open_registry(mocker, resource)
        logical, name = kit.TABLES['ASSET_EVENTS_TABLE']
        kit.create_tables(resource, {logical: name})
        mocker.patch.object(importlib.import_module('dal.assets_repo').asset_events_repo, '_table_name', name)
        world = type('World', (), {'table': table, 'resource': resource, 'registry': registry,
                                   'facts': resource.Table(name)})
        deploy(world, 'orders', spec('extract'), spec('clean', dependencies=['extract']),
               spec('make_orders', dependencies=['clean'], **WRITES))
        yield world


def deploy(world, pipeline, *specs):
    world.registry.put_item(Item={'pipeline_name': pipeline, **deploy_specs(world.resource, pipeline, specs)})


def produce(world, hour=6, pipeline='orders', date=DATE, **statuses):
    """A run of ``pipeline`` that started at ``hour``, with these task statuses."""
    run = put_run(world.table, pipeline, date, days_ago(0, hour), suffix=f'{hour:08d}')
    for task, status in statuses.items():
        put_task(world.table, run, task, date, status, started=days_ago(0, hour))


def answer(world, *reasons, status='waiting'):
    """``finance.report``'s part of /api/pipeline-status while the dispatcher recorded ``reasons`` for it."""
    from routes import pipelines_list
    run = put_run(world.table, 'finance', DATE, days_ago(0), suffix='finance1')
    put_task(world.table, run, 'report', DATE, status, started=days_ago(0) + timedelta(minutes=1),
             reasons=list(reasons or [f'{ASSET}: no_fact']))
    body = json.loads(pipelines_list.get_pipeline_status(
        'finance', {'queryStringParameters': {'pipeline_execution': run}})['body'])
    return body['tasks'][0]


def failed(world, *reasons):
    return [(p['pipeline_name'], p['task_name'], p['failed_task'], p['status'])
            for p in answer(world, *reasons)['failed_producers']]


@pytest.mark.parametrize('status', ['failed', 'waiting_decision', 'stopped', 'aborted'])
def test_a_producer_that_failed_is_named(world, status):
    produce(world, extract='success', clean='success', make_orders=status)
    assert answer(world)['failed_producers'] == [{
        'asset': ASSET, 'pipeline_name': 'orders', 'task_name': 'make_orders', 'failed_task': 'make_orders',
        'status': status}]


def test_a_producer_that_waits_behind_a_failed_task_names_that_task(world):
    """A failure waits 5 hours for a decision, and the tasks after it stay ``waiting``: the most common case."""
    produce(world, extract='waiting_decision', clean='waiting', make_orders='waiting')
    assert failed(world) == [('orders', 'make_orders', 'extract', 'waiting_decision')]


def test_a_producer_failed_by_its_upstream_names_the_first_failure(world):
    produce(world, extract='failed', clean='upstream_failed', make_orders='upstream_failed')
    assert failed(world) == [('orders', 'make_orders', 'extract', 'failed')]


def test_a_producer_failed_by_an_upstream_the_specs_no_longer_name_is_named_itself(world):
    produce(world, removed_since='failed', make_orders='upstream_failed')
    assert failed(world) == [('orders', 'make_orders', 'make_orders', 'upstream_failed')]


@pytest.mark.parametrize('statuses', [
    {'extract': 'running', 'clean': 'waiting', 'make_orders': 'waiting'},
    {'extract': 'success', 'clean': 'success', 'make_orders': 'running'},
    {'extract': 'success', 'clean': 'waiting_paused', 'make_orders': 'waiting'},
])
def test_a_producer_still_in_progress_is_not_named(world, statuses):
    produce(world, **statuses)
    produce(world, hour=5, make_orders='failed')
    assert failed(world) == []


def test_an_earlier_run_still_in_progress_may_write_the_data(world):
    """Two runs of a date failed and the operator restarted the first: the second's failure is not the reason."""
    produce(world, hour=5, extract='success', clean='success', make_orders='running')
    produce(world, hour=6, extract='success', clean='success', make_orders='failed')
    assert failed(world) == []


def test_the_latest_run_of_the_date_decides(world):
    produce(world, hour=5, make_orders='failed')
    produce(world, hour=6, make_orders='success')
    assert failed(world) == []
    produce(world, hour=7, make_orders='failed')
    assert failed(world, f'{ASSET}: stale') == [('orders', 'make_orders', 'make_orders', 'failed')]


def test_a_missing_earlier_date_is_not_blamed_on_a_date_that_has_its_data(world):
    """``.consecutive(days=3)``: another pipeline wrote this date's data, so ``orders``' failure is not the reason."""
    produce(world, make_orders='failed')
    world.facts.put_item(Item=kit.fact(ASSET, '2026-11-19'))
    assert failed(world, f'{ASSET}: missing_dates') == [('orders', 'make_orders', 'make_orders', 'failed')]
    world.facts.put_item(Item=kit.fact(ASSET, DATE, event_time='2026-11-20T04:00:00.000Z'))
    assert failed(world, f'{ASSET}: missing_dates') == []
    import failed_producers
    found = failed_producers.of_tasks(DATE, {'week': {ASSET: 'missing_dates'}, 'fresh': {ASSET: 'stale'}})
    assert found['week'] == [] and [p['task_name'] for p in found['fresh']] == ['make_orders']


@pytest.mark.parametrize('extract, mirror, rule, named', [
    ('waiting_decision', 'running', 'all_success', True),
    ('failed', 'running', 'all_success', True),              # ``mirror`` cannot change it any more
    ('waiting_decision', 'running', 'one_success', False),   # ``clean`` starts as soon as ``mirror`` succeeds
    ('waiting_decision', 'failed', 'one_success', True),
    ('failed', 'running', 'all_done', False),
])
def test_a_producer_is_held_by_what_its_trigger_rules_say(world, extract, mirror, rule, named):
    """The engine's rules decide (``trigger_rules.held_by``), here for the task before the producer."""
    deploy(world, 'orders', spec('extract'), spec('mirror'),
           spec('clean', dependencies=['extract', 'mirror'], trigger_rule=rule),
           spec('make_orders', dependencies=['clean'], **WRITES))
    produce(world, extract=extract, mirror=mirror, clean='waiting', make_orders='waiting')
    assert failed(world) == ([('orders', 'make_orders', 'extract', extract)] if named else [])


def test_a_producer_failed_by_a_rule_that_starts_on_its_first_upstream_names_the_failure(world):
    deploy(world, 'orders', spec('extract'), spec('make_orders', dependencies=['extract'], trigger_rule='one_success',
                                                  **WRITES))
    produce(world, extract='failed', make_orders='upstream_failed')
    assert failed(world) == [('orders', 'make_orders', 'extract', 'failed')]


def test_every_failed_producer_of_every_missing_asset_is_named(world):
    deploy(world, 'orders-eu', spec('make_eu', **WRITES))
    deploy(world, 'stock', spec('count', outlets=[{'name': 'stock/daily', 'uri': ''}]))
    deploy(world, 'other', spec('unrelated', outlets=[{'name': 'other/daily', 'uri': ''}]))
    for pipeline, task in (('orders', 'make_orders'), ('orders-eu', 'make_eu'), ('stock', 'count'),
                           ('other', 'unrelated'), ('unregistered', 'gone')):
        produce(world, pipeline=pipeline, **{task: 'failed'})
    assert [p[0] for p in failed(world, f'{ASSET}: no_fact', 'stock/daily: stale')] == ['orders', 'orders-eu', 'stock']
    assert [p[0] for p in failed(world, 'stock/daily: stale')] == ['stock']


def test_a_failure_of_another_date_is_not_the_reason(world):
    produce(world, date='2026-11-19', make_orders='failed')
    assert failed(world) == []


def test_only_a_task_that_waits_for_an_asset_is_looked_up(world, mocker):
    from dal import executions_repo
    looked = mocker.spy(type(executions_repo), 'query_by_date')
    for reasons, status in ((['all_success waits for 1 upstream'], 'waiting'), ([f'{ASSET}: no_fact'], 'success')):
        assert 'failed_producers' not in answer(world, *reasons, status=status)
    assert looked.call_count == 0


def test_a_lookup_that_fails_says_so_and_the_page_still_answers(world, mocker):
    produce(world, make_orders='failed')
    from dal import pipelines_repo
    mocker.patch.object(type(pipelines_repo), 'get', side_effect=ClientError(
        {'Error': {'Code': 'ThrottlingException', 'Message': 'slow down'}}, 'GetItem'))
    task = answer(world)
    assert task['failed_producers'] is None and task['reasons'] == [f'{ASSET}: no data for this date yet']


def test_a_pipeline_whose_specs_cannot_be_read_hides_no_other(world):
    """``broken`` names a spec version that is not there; whether it writes the asset is unknown."""
    world.registry.put_item(Item={'pipeline_name': 'broken', 'spec_id': 'broken#gone', 'task_count': 1})
    produce(world, hour=5, pipeline='broken', load='failed')
    assert answer(world)['failed_producers'] is None
    produce(world, make_orders='failed')
    assert failed(world) == [('orders', 'make_orders', 'make_orders', 'failed')]


def test_a_long_pipeline_is_walked_without_recursion(world):
    tasks = [f't{n:04d}' for n in range(1200)]
    import failed_producers
    specs = {t: {'dependencies': tasks[n - 1:n] if n else [], 'trigger_rule': 'all_success'} for n, t in enumerate(tasks)}
    rows = {t: {'status': 'waiting'} for t in tasks} | {tasks[0]: {'status': 'waiting_decision'}}
    assert failed_producers._held(rows, specs)[tasks[-1]] == tasks[0]


def test_a_lookup_over_its_budget_says_so_and_stops_reading(world, mocker):
    """Hundreds of pipelines failed at once: the page answers without the reason, not with an error."""
    from dal import pipelines_repo
    for number in range(4):
        produce(world, hour=number, pipeline=f'other-{number}', gone='failed')
    clock = iter(range(0, 100, 2))           # two seconds per pipeline
    mocker.patch('failed_producers.time.monotonic', side_effect=lambda: next(clock))
    read = mocker.spy(type(pipelines_repo), 'get')
    assert answer(world)['failed_producers'] is None
    assert len([c for c in read.call_args_list if str(c.args[1]).startswith('other-')]) == 2


@pytest.mark.parametrize('condition, code', [
    ({}, 'no_fact'), ({'freshness_hours': 24}, 'stale'), ({'consecutive_days': 2}, 'missing_dates')])
def test_the_reasons_read_are_the_ones_the_dispatcher_writes(condition, code):
    """The page reads the asset back from the text of ``decide.decide`` (Principle #28)."""
    from datetime import date, datetime, timezone
    import failed_producers
    from polyris.coordination import asset_conditions, asset_spec, decide

    old = asset_conditions.Fact(ASSET, date(2026, 11, 1), datetime(2026, 11, 1, tzinfo=timezone.utc), 'daily')
    reader = type('Reader', (), {'facts': lambda self, name, *, last, first: [old] if code == 'stale' else []})()
    assets = asset_conditions.evaluate(asset_spec.parse([{'asset_name': ASSET, **condition}]), target=date(2026, 11, 20),
                                       now=datetime(2026, 11, 20, tzinfo=timezone.utc), reader=reader)
    task = decide.TaskView('waiting', 'all_success', (), has_asset_conditions=True)
    row = {'status': 'waiting', 'reasons': list(decide.decide(task, assets=assets).reasons)}
    assert failed_producers.missing_assets(row) == {ASSET: code}
