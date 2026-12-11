"""tests/e2e/run_coordination_smoke.py against the platform template it relies on.

The runner reads the stack's outputs, derives the test state machines' ARN prefix
from TestQuickSfnArn, and signs in with ADMIN_USER_PASSWORD_AUTH, which needs IAM
(cognito-idp:AdminInitiateAuth). These pin each of those against sam/template.yaml
(Principle #28), and that the temporary console user never outlives the run.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from cfnlint.decode import decode

from polyris.generators import RUN_DATE_STATE, SCHEDULED_TIME_FIELD, generate_step_function_json
from polyris.loader import load_pipeline
from sfn_jsonata import evaluate

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = REPO_ROOT / "tests" / "e2e" / "run_coordination_smoke.py"


def _runner():
    spec = importlib.util.spec_from_file_location("run_coordination_smoke", RUNNER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _template() -> dict:
    template, matches = decode(str(REPO_ROOT / "sam" / "template.yaml"))
    assert template is not None, matches
    return template


def _of_type(template: dict, kind: str) -> list:
    return [r["Properties"] for r in template["Resources"].values() if r.get("Type") == kind]


def test_the_console_client_allows_admin_sign_in_but_not_a_bare_password():
    """ADMIN_USER_PASSWORD_AUTH needs IAM; USER_PASSWORD_AUTH would let anyone try passwords."""
    [client] = _of_type(_template(), "AWS::Cognito::UserPoolClient")
    flows = set(client["ExplicitAuthFlows"])
    assert "ALLOW_ADMIN_USER_PASSWORD_AUTH" in flows
    assert "ALLOW_USER_PASSWORD_AUTH" not in flows


def test_the_platform_outputs_what_the_runner_reads():
    runner = _runner()
    outputs = _template()["Outputs"]
    missing = [key for key in (*runner.REQUIRED_OUTPUTS, *runner.COGNITO_OUTPUTS) if key not in outputs]
    assert not missing, missing


def test_the_test_state_machines_share_the_prefix_the_runner_derives():
    """The runner cuts TestQuickSfnArn at -test-quick; dag.py appends each test machine's suffix."""
    runner = _runner()
    resources = _template()["Resources"]
    names = {logical: resources[logical]["Properties"]["StateMachineName"]["Fn::Sub"]
             for logical in ("TestQuickSfn", "TestSuccessSfn", "TestFailureSfn")}
    assert names["TestQuickSfn"].endswith(runner.TEST_QUICK_SUFFIX)
    prefix = names["TestQuickSfn"][: -len(runner.TEST_QUICK_SUFFIX)]
    assert names == {"TestQuickSfn": prefix + "-test-quick", "TestSuccessSfn": prefix + "-test-success",
                     "TestFailureSfn": prefix + "-test-failure"}
    smoke_dag = (REPO_ROOT / "tests" / "e2e" / "coordination_smoke" / "dag.py").read_text()
    for suffix in ("-test-quick", "-test-success", "-test-failure"):
        assert '{_PREFIX}' + suffix in smoke_dag, suffix


def test_sfn_prefix_strips_the_quick_suffix():
    runner = _runner()
    arn = "arn:aws:states:us-east-1:123456789012:stateMachine:acme-dev-polyris-test-quick"
    assert runner.sfn_prefix(arn) == "arn:aws:states:us-east-1:123456789012:stateMachine:acme-dev-polyris"
    with pytest.raises(SystemExit):
        runner.sfn_prefix("arn:aws:states:us-east-1:123456789012:stateMachine:other")


def test_the_temporary_user_is_deleted_even_when_sign_in_fails(mocker):
    runner = _runner()
    cognito = mocker.MagicMock()
    cognito.admin_initiate_auth.side_effect = RuntimeError("sign-in refused")
    with pytest.raises(RuntimeError):
        with runner.temporary_sign_in(cognito, "pool", "client"):
            pass  # pragma: no cover - never reached
    created = cognito.admin_create_user.call_args.kwargs["Username"]
    cognito.admin_delete_user.assert_called_once_with(UserPoolId="pool", Username=created)


def test_the_temporary_user_signs_in_with_the_admin_flow_and_is_deleted(mocker):
    runner = _runner()
    cognito = mocker.MagicMock()
    cognito.admin_initiate_auth.return_value = {"AuthenticationResult": {"IdToken": "id-token"}}
    with runner.temporary_sign_in(cognito, "pool", "client") as token:
        assert token == "id-token"
        cognito.admin_delete_user.assert_not_called()
    assert cognito.admin_initiate_auth.call_args.kwargs["AuthFlow"] == "ADMIN_USER_PASSWORD_AUTH"
    created = cognito.admin_create_user.call_args.kwargs["Username"]
    cognito.admin_delete_user.assert_called_once_with(UserPoolId="pool", Username=created)


def test_clean_removes_the_pipelines_and_runs_no_test(mocker):
    runner = _runner()
    session = mocker.MagicMock(region_name="us-east-1")
    session.client.return_value.describe_stacks.return_value = {"Stacks": [{"Outputs": [
        {"OutputKey": "ConsoleApiUrl", "OutputValue": "https://api.example/dev"},
        {"OutputKey": "TestQuickSfnArn", "OutputValue": "arn:aws:states:us-east-1:1:stateMachine:acme-dev-polyris-test-quick"},
    ]}]}
    mocker.patch.object(runner.boto3, "Session", return_value=session)
    run = mocker.patch.object(runner.subprocess, "run")

    assert runner.main(["--stack", "acme-dev", "--clean"]) == 0

    [call] = run.call_args_list
    assert call.args[0][:3] == ["polyris-destroy", "--stack", "acme-dev"]
    assert call.kwargs["env"]["POLYRIS_SMOKE_SFN_PREFIX"] == "arn:aws:states:us-east-1:1:stateMachine:acme-dev-polyris"
    assert "POLYRIS_CONFIG" not in call.kwargs["env"]


def test_the_tests_get_the_callers_profile_and_region(mocker, monkeypatch):
    """The schedule's scenario makes a schedule with them; the others only call the console's API. Exported keys
    would win over the profile that polyris-deploy got, so they are left out."""
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXPORTED")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "exported")
    runner = _runner()
    run = mocker.patch.object(runner.subprocess, "run", return_value=mocker.MagicMock(returncode=0))
    assert runner.run_tests("https://api.example/dev", "token", ["-k", "schedule"], profile="dev", region="eu-central-1") == 0
    env = run.call_args.kwargs["env"]
    assert (env["AWS_PROFILE"], env["AWS_REGION"], env["AWS_DEFAULT_REGION"]) == ("dev", "eu-central-1", "eu-central-1")
    assert env["POLYRIS_SMOKE_AWS"] == "1"  # the scenarios that call AWS run only with it
    assert "AWS_ACCESS_KEY_ID" not in env and "AWS_SESSION_TOKEN" not in env
    runner.run_tests("https://api.example/dev", None, [], profile=None, region="eu-central-1")
    env = run.call_args.kwargs["env"]
    assert "AWS_PROFILE" not in env and env["AWS_ACCESS_KEY_ID"] == "AKIAEXPORTED"  # the standard credential chain


def test_the_step_of_the_scheduled_pipeline_fails_the_run_unless_it_reads_the_schedules_day(monkeypatch):
    """Its execution fails then, which the live scenario reads with the run's status. The pipeline's own schedule
    fires in 2099: the scenario makes one with its target that fires once."""
    monkeypatch.setenv("POLYRIS_SMOKE_SFN_PREFIX", "arn:aws:states:us-east-1:123456789012:stateMachine:acme-dev-polyris")
    dags = load_pipeline(str(RUNNER_PATH.parent / "coordination_smoke" / "dag.py")).dags
    [dag] = [dag for dag in dags if dag.schedule_expression]
    assert (dag.dag_id, dag.schedule_expression) == ("smoke-scheduled-step", "cron(0 0 1 1 ? 2099)")
    states = json.loads(generate_step_function_json(dag))["States"]
    [read_date] = [branch["States"]["read_date"]["Output"]["current_date"]
                   for branch in states["Run_All_Tasks"]["Branches"] if "read_date" in branch["States"]]

    sent = {"triggered_by": "schedule", SCHEDULED_TIME_FIELD: "2026-12-11T18:05:00Z"}  # as EventBridge Scheduler fills it in
    given = evaluate(states[RUN_DATE_STATE]["Output"], input=sent)
    assert evaluate(read_date, input=given) == "2026-12-11"
    for broken in (sent, {**given, "current_date": "2026-12-12"}):  # no date, as before the fix; another day
        with pytest.raises(Exception, match="read_date got the date"):
            evaluate(read_date, input=broken)
