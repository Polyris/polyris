"""Settings → Telemetry: the setting, the last ping and the next one (ADR #143 §5).

The tokens, registry and specs tables are moto with the template's schemas; the
next ping is built from them by the code that builds the sweeper's.
"""
import json
from datetime import timedelta

import boto3
import pytest
from moto import mock_aws

from polyris import telemetry
from tests.runs_kit import NOW, freeze, iso, open_registry, open_tables, put_run
from tests.specs_kit import deploy_specs, spec, use_specs_table

ID = "3f2c1a4e-8b7d-4c6e-9a1f-2d3b4c5e6f70"
#: What Settings → Telemetry reads; nothing else is answered.
STATE_KEYS = {"setting", "installation_id", "last_ping", "next_ping_at", "next_ping", "next_ping_error", "link"}


@pytest.fixture
def tables(mocker, monkeypatch):
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    with mock_aws():
        resource = boto3.resource("dynamodb", region_name="us-east-1")
        tokens = open_tables(mocker, resource)
        use_specs_table(mocker, resource)
        registry = open_registry(mocker, resource)
        freeze(mocker, "routes.telemetry")
        yield resource, tokens, registry


def _get():
    from routes.telemetry import get_telemetry

    response = get_telemetry({})
    return response["statusCode"], json.loads(response["body"])


def _put(body):
    from routes.telemetry import put_telemetry

    response = put_telemetry({"body": body if isinstance(body, str) else json.dumps(body)})
    return response["statusCode"], json.loads(response["body"])


def test_a_platform_without_the_row_shows_no_setting_and_will_send_nothing(tables):
    status, body = _get()
    assert status == 200
    assert body["setting"] is None and body["installation_id"] is None and body["last_ping"] is None
    assert body["next_ping_at"] is None and body["next_ping_error"] is None
    assert set(body) == STATE_KEYS and body["link"] == telemetry.LINK
    # The next ping is shown while nothing will go, too.
    assert body["next_ping"]["pipelines"] == 0 and body["next_ping"]["installation_id"] is None


def test_the_next_ping_counts_the_platform(tables):
    resource, tokens, registry = tables
    registry.put_item(Item={"pipeline_name": "orders", "schedule": "@hourly",
                            **deploy_specs(resource, "orders", [spec("a", task_type="glue"), spec("b")])})
    registry.put_item(Item={"pipeline_name": "__global_settings__", "decision_timeout_seconds": 60})
    put_run(tokens, "orders", "2026-11-21", NOW - timedelta(hours=26), summary={"success": 2},
            finished=NOW - timedelta(hours=25), triggered_by="backfill")                  # the UTC day before
    put_run(tokens, "orders", "2026-11-22", NOW - timedelta(hours=2), summary={"failed": 2}, suffix="today000")
    put_run(tokens, "orders", "2026-11-20", NOW - timedelta(hours=50), summary={"failed": 2}, suffix="old00000")

    status, body = _get()

    ping = body["next_ping"]
    assert status == 200 and list(ping) == list(telemetry.FIELDS)
    assert ping["aws_region"] == "eu-central-1" and ping["pipelines"] == 1
    assert ping["tasks_by_type"]["glue"] == 1 and ping["tasks_by_type"]["sfn"] == 1
    assert ping["schedules"]["hourly"] == 1
    assert ping["runs_24h"] == {"running": 0, "success": 1, "failed": 0, "aborted": 0}
    assert ping["first_success_at"] == "2026-11-21" and ping["features"]["backfill"] is True


def test_the_next_ping_is_built_for_its_own_time(tables):
    """Sent today, the next ping goes after midnight and counts today's runs: the preview shows them so far."""
    _, tokens, _ = tables
    tokens.put_item(Item={"execution_name": telemetry.ROW_KEY, "setting": "enable", "installation_id": ID,
                          "installed_at": "2026-11-01", "enabled_at": "2026-11-01T00:00:00.000Z",
                          "last_ping": telemetry.last_ping(body=b"{}", answer=telemetry.Answer(202, ""),
                                                           now=NOW - timedelta(hours=11))})
    put_run(tokens, "orders", "2026-11-22", NOW - timedelta(hours=2), summary={"success": 1}, suffix="today000")
    put_run(tokens, "orders", "2026-11-21", NOW - timedelta(hours=26), summary={"failed": 1}, suffix="yday0000")

    body = _get()[1]

    assert body["next_ping_at"] == "2026-11-23T00:00:00.000Z"
    assert body["next_ping"]["runs_24h"] == {"running": 0, "success": 1, "failed": 0, "aborted": 0}


def test_every_page_of_the_registry_is_counted(tables, mocker):
    """The sweeper reads every page; a preview that read one would show a ping other than the one sent."""
    from dal import pipelines_repo

    resource, _, registry = tables
    for name in ("a", "b", "c"):
        registry.put_item(Item={"pipeline_name": name})
    paged = resource.Table(registry.name)
    real_scan = paged.scan
    mocker.patch.object(paged, "scan", side_effect=lambda **kw: real_scan(**{"Limit": 1, **kw}))
    mocker.patch.object(type(pipelines_repo), "table", new_callable=mocker.PropertyMock, return_value=paged)

    assert _get()[1]["next_ping"]["pipelines"] == 3


def test_a_pipeline_whose_specs_cannot_be_read_counts_no_task(tables, capsys):
    _, _, registry = tables
    registry.put_item(Item={"pipeline_name": "broken", "spec_id": "broken#ffff", "task_count": 2})
    registry.put_item(Item={"pipeline_name": "old"})                     # deployed before 1.3

    ping = _get()[1]["next_ping"]

    assert ping["pipelines"] == 2 and sum(ping["tasks_by_type"].values()) == 0
    assert "the ping counts no task of it" in capsys.readouterr().out


def test_the_first_enable_writes_the_id_and_starts_the_wait_and_later_writes_keep_them(tables):
    status, body = _put({"setting": "enable"})
    assert status == 200 and body["setting"] == "enable"
    first_id = body["installation_id"]
    assert len(first_id) == 36 and first_id[14] == "4"
    assert body["next_ping_at"] == iso(NOW + telemetry.FIRST_PING_AFTER)
    assert body["next_ping"]["installation_id"] == first_id and body["next_ping"]["installed_at"] == "2026-11-22"
    row = tables[1].get_item(Key={"execution_name": telemetry.ROW_KEY})["Item"]
    assert (row["installed_at"], row["enabled_at"]) == ("2026-11-22", iso(NOW))

    assert _put({"setting": "disable"})[1]["next_ping_at"] is None
    again = _put({"setting": "enable"})[1]
    assert again["installation_id"] == first_id
    assert tables[1].get_item(Key={"execution_name": telemetry.ROW_KEY})["Item"]["enabled_at"] == iso(NOW)
    assert _get()[1]["setting"] == "enable"


def test_the_last_ping_is_shown_as_sent_with_its_answer(tables):
    _, tokens, _ = tables
    tokens.put_item(Item={"execution_name": telemetry.ROW_KEY, "setting": "enable", "installation_id": ID,
                          "installed_at": "2026-11-01", "enabled_at": "2026-11-01T00:00:00.000Z",
                          "last_ping": telemetry.last_ping(body=b'{"schema_version":1}',
                                                           answer=telemetry.Answer(202, '{"result": "stored"}'),
                                                           now=NOW - timedelta(hours=3))})

    body = _get()[1]

    assert body["last_ping"] == {"sent_at": iso(NOW - timedelta(hours=3)), "status": 202,
                                 "answer": '{"result": "stored"}', "outcome": "delivered",
                                 "body": '{"schema_version":1}'}
    assert body["next_ping_at"] == "2026-11-23T00:00:00.000Z"


@pytest.mark.parametrize("payload", [{}, {"setting": "on"}, {"setting": None}, "not json"])
def test_any_other_setting_is_refused_and_nothing_is_written(tables, payload):
    _, tokens, _ = tables
    status, _ = _put(payload)
    assert status == 400
    assert "Item" not in tokens.get_item(Key={"execution_name": telemetry.ROW_KEY})


def test_a_next_ping_that_cannot_be_built_says_why_and_the_setting_still_shows(tables, mocker):
    from botocore.exceptions import ClientError

    from dal import pipelines_repo

    _put({"setting": "disable"})
    mocker.patch.object(pipelines_repo, "list_all", side_effect=ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Scan"))

    status, body = _get()

    assert status == 200 and body["setting"] == "disable" and body["next_ping"] is None
    assert body["next_ping_error"].startswith("ClientError:") and "AccessDeniedException" in body["next_ping_error"]


@pytest.mark.parametrize("fields", [{"enabled_at": "yesterday"}, {"last_ping": "sent"},
                                    {"last_ping": {"sent_at": "9999-99-99T00:00:00.000Z"}}])
def test_a_row_that_cannot_be_parsed_says_why_and_the_switch_still_works(tables, fields):
    """Principle #51: the page shows the cause in place of the next ping, and telemetry can still be turned off."""
    _, tokens, _ = tables
    tokens.put_item(Item={"execution_name": telemetry.ROW_KEY, "setting": "enable", "installation_id": ID,
                          "installed_at": "2026-11-01", "enabled_at": "2026-11-01T00:00:00.000Z", **fields})

    status, body = _get()

    assert status == 200 and body["next_ping"] is None and body["next_ping_at"] is None
    assert body["next_ping_error"].startswith("RowError:")
    status, body = _put({"setting": "disable"})
    assert status == 200 and body["setting"] == "disable" and body["next_ping_error"] is None


def test_a_row_that_cannot_be_read_or_written_fails_the_request(tables, mocker):
    from botocore.exceptions import ClientError

    from dal import executions_repo

    error = ClientError({"Error": {"Code": "InternalServerError", "Message": "down"}}, "Op")
    mocker.patch.object(executions_repo, "telemetry_row", side_effect=error)
    assert _get()[0] == 500
    mocker.patch.object(executions_repo, "update", side_effect=error)
    assert _put({"setting": "disable"})[0] == 500


def test_both_routes_are_free_and_the_put_takes_the_write_scope():
    from auth import required_level
    from main import ROUTES

    assert ROUTES[("GET", "/api/telemetry")][0].__name__ == "get_telemetry"
    assert ROUTES[("PUT", "/api/telemetry")][0].__name__ == "put_telemetry"
    assert required_level("PUT", "/api/telemetry") == "write" and required_level("GET", "/api/telemetry") == "read"


def test_the_telemetry_row_is_in_no_console_list():
    """The `_` prefix keeps it out of every loop over the tasks table (ADR #143 §2)."""
    from utils import should_skip_token_row

    assert should_skip_token_row({"execution_name": telemetry.ROW_KEY, "setting": "enable"})
