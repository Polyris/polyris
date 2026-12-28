"""Why the data a task waits for is not there: its producer failed (``failed_producers``).

`finance.report` waits for `orders/daily`, which `orders.make_orders` writes after `extract`. The rows and
specs are on moto tables, and the answer is `/api/pipeline-status`'s.
"""
import json
from datetime import timedelta

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from tests.runs_kit import days_ago, freeze, open_registry, open_tables, put_run, put_task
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
        world = type('World', (), {'table': table, 'resource': resource, 'registry': registry})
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
    """``.consecutive(days=3)``: the first run of the date recorded its fact, so its failed rerun is not the reason."""
    produce(world, hour=5, make_orders='success')
    produce(world, hour=6, make_orders='failed')
    assert failed(world, f'{ASSET}: missing_dates') == []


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
    assert task['failed_producers'] is None and task['reasons'] == [f'{ASSET}: no_fact']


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
