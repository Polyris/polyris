"""Dates of the run in an Athena query (ADR #144): what the pipeline may write, what its spec
stores, what run_task sends, and what polyris-deploy does with an older platform.

A name that reaches Athena as text is often valid SQL that matches no row, so every test here
is about one thing: the query runs with the run's dates, or it does not run.
"""
import json
import re
from pathlib import Path

import pytest

from polyris import DAG, AthenaTask, deploy, platform, query_dates, task
from polyris.codegen import sync_variables
from polyris.constants import TaskConfigKey
from polyris.coordination import run_task_input, task_spec
from polyris.deploy import deploy_pipeline
from polyris.generators import build_task_specs, query_date_rows
from polyris.variables import DAY_FORMS, VARIABLES
from test_deploy_specs import _platform

TEMPLATE = Path(__file__).parents[2] / "sam/sfn_templates/helpers/run_task/sfn.tpl.json"


def _task(query):
    with DAG("orders", schedule=None) as dag:
        @task.athena_query(query_string=query, database="db")
        def load():
            pass
    return dag


def _step(query):
    with DAG("orders", schedule=None) as dag:
        AthenaTask(step_id="load", query_string=query, database="db", output_location="s3://b/")
    return dag


COLUMN = "dt"  # an f-string needs a value of its own
both = pytest.mark.parametrize("build", [_task, _step], ids=["task", "step"])


def _config(dag):
    return build_task_specs(dag)[0]["task_config"]


# ── What a pipeline may write ────────────────────────────────────────────────


def test_a_query_can_name_the_forms_that_are_a_day_and_no_other():
    assert set(VARIABLES) - set(DAY_FORMS) == {"current_date", "partition_key", "PARTITION_ARG", "backfill_id",
                                               "is_backfill"}


@both
def test_a_date_is_stored_in_one_form_under_a_key_of_its_own(build):
    config = _config(build("SELECT 1 WHERE dt = '{{ date_iso }}' AND y = '{{year}}' AND m = '{{\n month }}'"))
    assert config[TaskConfigKey.QUERY_TEMPLATE] == "SELECT 1 WHERE dt = '{{date_iso}}' AND y = '{{year}}' AND m = '{{month}}'"
    assert TaskConfigKey.QUERY_STRING not in config


@both
@pytest.mark.parametrize("query", [
    "SELECT 1",
    "SELECT json_extract(j, '$.a') FROM t WHERE j = '{\"a\":{\"b\":1}}'",
    "SELECT regexp_like(c, '^[0-9]{4}$') FROM t",
    "CREATE EXTERNAL TABLE t (a int) TBLPROPERTIES ('storage.location.template'='s3://b/${year}/${month}/${day}')",
])
def test_a_query_without_a_date_is_sent_as_it_is_written(build, query):
    config = _config(build(query))
    assert config[TaskConfigKey.QUERY_STRING] == query
    assert TaskConfigKey.QUERY_TEMPLATE not in config


@both
@pytest.mark.parametrize("query, hint", [
    ("dt = '{{ current_date }}'", "{{ date_iso }}"),
    ("dt = '{{ partition_key }}'", "{{ date_iso }}"),
    ("dt = '{{ PARTITION_ARG }}'", "{{ date_iso }}"),
    ("dt = '{{ ds }}'", "{{ previous_date }}"),
    ("dt = '{{ curent_date }}'", "date_iso"),
    ("x > {{ variables.threshold }}", "f-string"),
    ("b = '{{ backfill_id }}'", "no date of the run"),
    ("dt = '{{ date_iso | upper }}'", "no date of the run"),
    ("dt = '{{ }}'", "no date of the run"),
    ("dt = '{{{{ date_iso }}}}'", "no date of the run"),
    ("dt = '{{ date_iso }'", "without its"),
    ("dt = '{% $states.input.current_date %}'", "no JSONata"),
])
def test_a_name_nothing_would_replace_is_refused_with_what_to_write(build, query, hint):
    with pytest.raises(ValueError, match=re.escape(hint)) as refused:
        build(query)
    assert "query_string" in str(refused.value)


@both
@pytest.mark.parametrize("name", ["date_iso", "current_date", "ds"])
def test_a_date_an_f_string_halved_is_refused(build, name):
    halved = f"SELECT 1 WHERE dt = '{{ {name} }}'"
    assert halved == "SELECT 1 WHERE dt = '{ " + name + " }'"
    with pytest.raises(ValueError, match="single braces") as refused:
        build(halved)
    assert "{{{{ " + name + " }}}}" in str(refused.value)


@both
@pytest.mark.parametrize("query", [f"{COLUMN} = '{{ date_iso }}}}'", f"{COLUMN} = '{{{{ date_iso }}'"], ids=["closed twice", "opened twice"])
def test_a_date_whose_braces_were_miscounted_in_an_f_string_is_refused(build, query):
    with pytest.raises(ValueError, match="query_string"):
        build(query)


def test_a_date_in_an_f_string_with_four_braces_is_a_date():
    table = "orders"
    config = _config(_task(f"SELECT * FROM {table} WHERE dt = '{{{{ date_iso }}}}'"))
    assert config[TaskConfigKey.QUERY_TEMPLATE] == "SELECT * FROM orders WHERE dt = '{{date_iso}}'"


# ── What run_task sends ──────────────────────────────────────────────────────


def _arguments(dag, date, variables=None):
    """Run_Task_Athena's Arguments for ``dag``'s query, with run_task's input as the dispatcher builds it."""
    jsonata = pytest.importorskip("jsonata")
    text = task_spec.canonical_json(build_task_specs(dag)[0])
    spec = task_spec.parse(text, expected_hash=task_spec.text_hash(text))
    run_input = json.loads(run_task_input.build(
        execution_name="load-x", generation=1, task_name="load", pipeline_name="orders", pipeline_execution="orders-x",
        date=date, partition_arg="", backfill_id=None, spec=spec, variables=variables or {}, cascade="auto",
        upstreams={}))
    state = json.loads(re.sub(r"\$\{[^}]+\}", "0", TEMPLATE.read_text()))["States"]["Run_Task_Athena"]
    expression = jsonata.Jsonata(state["Arguments"][2:-2].strip())
    expression.assign("states", {"context": {"Execution": {"Input": run_input}}})
    return expression.evaluate({})


@pytest.mark.parametrize("date, day, before", [
    ("2026-11-18", "2026-11-18", "2026-11-17"),
    ("2026-11-18T05", "2026-11-18", "2026-11-17"),
    ("2026-W47", "2026-11-16", "2026-11-15"),
    ("2026-11", "2026-11-01", "2026-10-31"),
])
@both
def test_each_run_queries_its_own_date(build, date, day, before):
    query = "ALTER TABLE t ADD PARTITION (dt='{{ date_iso }}') LOCATION 's3://b/{{ date_compact }}/{{ previous_date }}/'"
    sent = _arguments(build(query), date)["QueryString"]
    assert sent == (f"ALTER TABLE t ADD PARTITION (dt='{day}') "
                    f"LOCATION 's3://b/{day.replace('-', '')}/{before}/'")


def test_run_task_fills_every_date_a_query_can_name():
    query = " ".join("{{ " + name + " }}" for name in DAY_FORMS)
    sent = _arguments(_task(query), "2026-11-18")["QueryString"].split(" ")
    assert dict(zip(DAY_FORMS, sent)) == {
        "date_iso": "2026-11-18", "date_compact": "20261118", "date_slash": "2026/11/18",
        "date_underscore": "2026_11_18", "year": "2026", "month": "11", "day": "18", "day_of_week": "wednesday",
        "previous_date": "2026-11-17", "next_date": "2026-11-19", "minus_7_days": "2026-11-11",
        "minus_14_days": "2026-11-04", "minus_30_days": "2026-10-19", "minus_7_days_compact": "20261111",
        "minus_30_days_compact": "20261019"}


def test_the_runs_variables_never_reach_a_query():
    """Whoever starts a run chooses its variables: their text would be SQL."""
    sent = _arguments(_task("dt = '{{ date_iso }}'"), "2026-11-18", {"date_iso": "' OR 1=1 --"})["QueryString"]
    assert sent == "dt = '2026-11-18'"


def test_a_query_without_a_date_reaches_athena_unchanged():
    query = "SELECT '$1', '{\"a\":{\"b\":1}}'"
    assert _arguments(_task(query), "2026-11-18")["QueryString"] == query


def test_a_date_this_platform_does_not_know_fails_the_task(monkeypatch):
    """A pipeline of a newer polyris names a date this run_task has never heard of."""
    monkeypatch.setattr(query_dates, "DAY_FORMS", (*DAY_FORMS, "hour"))
    with pytest.raises(Exception, match="names a date this platform does not know"):
        _arguments(_task("h = '{{ hour }}'"), "2026-11-18")


def test_a_run_task_that_fills_no_dates_finds_no_query_to_run():
    """run_task before 1.4.2 reads query_string alone. Its state must fail, never run the name as text."""
    config = _config(_task("dt = '{{ date_iso }}'"))
    assert "query_string" not in config


def test_the_generated_dates_are_checked_against_the_registry(monkeypatch):
    assert sync_variables.is_in_sync()
    monkeypatch.setitem(VARIABLES, "date_iso", {"expr": "$pd & ''", "description": ""})
    text = sync_variables._render(TEMPLATE.read_text())
    assert text.count("'date_iso': $pd & ''") == 2, "the registry feeds both places"


# ── polyris-deploy against an older platform ─────────────────────────────────


def _described(mocker, ddb, description):
    cfn = _platform(mocker, ddb)
    describe = cfn.describe_stacks.side_effect

    def describe_stacks(StackName):
        answer = describe(StackName=StackName)
        if StackName == "acme-dev" and description:
            answer["Stacks"][0]["Description"] = description
        return answer
    cfn.describe_stacks.side_effect = describe_stacks
    return cfn


def test_the_rows_that_name_a_date_are_those_whose_query_does():
    with DAG("orders", schedule=None) as dag:
        @task.athena_query(query_string="SELECT '{{ year }}'", database="db")
        def dated():
            pass

        @task.athena_query(query_string="SELECT 1", database="db")
        def plain():
            pass

        @task.lambda_function(function_name="f")
        def other():
            pass
        AthenaTask(step_id="step", query_string="SELECT '{{ day }}'", database="db", output_location="s3://b/")
    assert query_date_rows(dag) == ["dated", "step"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_deploy_to_an_older_platform_is_refused_before_any_write(mocker, platform_dynamodb, capsys, dry_run):
    cfn = _described(mocker, platform_dynamodb, "Polyris platform v1.4.1")
    write = mocker.spy(deploy, "_write_specs")
    with pytest.raises(SystemExit) as stopped:
        deploy_pipeline(_task("dt = '{{ date_iso }}'"), stage="dev", region="us-east-1", dry_run=dry_run)
    out = capsys.readouterr().out
    assert stopped.value.code == 1
    assert "query of load" in out and "1.4.2 or newer" in out and "is 1.4.1" in out and "polyris-up" in out
    assert not write.called and not cfn.create_change_set.called


@pytest.mark.parametrize("description, query", [
    ("Polyris platform v1.4.2", "dt = '{{ date_iso }}'"),
    ("Polyris platform v1.4.2rc1", "dt = '{{ date_iso }}'"),
    (None, "dt = '{{ date_iso }}'"),             # deployed with sam deploy: no version to compare
    ("Polyris platform v1.4.1", "SELECT 1"),     # nothing to fill
])
def test_any_other_deploy_goes_on(mocker, platform_dynamodb, description, query):
    cfn = _described(mocker, platform_dynamodb, description)
    deploy_pipeline(_task(query), stage="dev", region="us-east-1")
    assert cfn.create_change_set.called


def test_a_destroy_asks_for_no_version(mocker, platform_dynamodb):
    _described(mocker, platform_dynamodb, "Polyris platform v1.4.1")
    destroyed = mocker.patch("polyris.deploy.destroy_stack")
    mocker.patch("polyris.deploy.unregister_pipeline", return_value=True)
    deploy_pipeline(_task("dt = '{{ date_iso }}'"), stage="dev", region="us-east-1", destroy=True)
    assert destroyed.called


@pytest.mark.parametrize("version, fills", [
    ("1.3.9", False), ("1.4", False), ("1.4.1", False), ("1.4.2rc1", True), ("1.4.2", True), ("1.4.10", True),
    ("1.5.0", True), ("2.0.0", True), ("0.0.0-dev", True), (None, True)])
def test_the_releases_that_fill_dates(version, fills):
    assert platform.fills_query_dates(version) is fills
