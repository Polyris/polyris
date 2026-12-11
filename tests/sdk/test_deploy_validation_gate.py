"""polyris-deploy must validate the DAG before touching AWS.

Deploying an invalid DAG otherwise only fails later in CloudFormation (or ships a
broken pipeline), so deploy_pipeline runs the same check as polyris-validate first.
"""
import pytest
from botocore.exceptions import BotoCoreError

from polyris import deploy


def test_deploy_rejects_invalid_dag_before_aws(mocker):
    dag = mocker.MagicMock()
    dag.dag_id = "broken"
    mocker.patch(
        "polyris.validation.validate_asl_from_dag",
        return_value=(False, ["Cycle detected: a -> b -> a"], []),
    )
    boto = mocker.patch("polyris.deploy.boto3")

    with pytest.raises(SystemExit) as exc:
        deploy.deploy_pipeline(dag)

    assert exc.value.code == 1
    boto.Session.assert_not_called()  # the gate fired before any AWS work


def _stage_cfg(mocker, *, stack_name="acme-prod", **kw):
    """Return a MagicMock shaped like polyris.config._StageConfig — the
    attribute surface the deploy resolver reads."""
    m = mocker.MagicMock()
    m.stack_name = stack_name
    m.namespace = kw.get("namespace", "acme")
    m.region = kw.get("region", "us-east-1")
    m.profile = kw.get("profile", None)
    account = kw.get("account_id", "999999999999")
    m.get = lambda k, default=None: {"account_id": account}.get(k, default)
    return m


def test_deploy_proceeds_past_gate_when_valid(mocker):
    dag = mocker.MagicMock()
    dag.dag_id = "ok"
    mocker.patch(
        "polyris.validation.validate_asl_from_dag",
        return_value=(True, [], []),
    )
    # Config is resolved before boto3.Session is called; provide the minimum
    # so the resolver doesn't exit early on stack_name being missing.
    cfg = mocker.patch("polyris.deploy.polyris_config")
    cfg.stage = "dev"
    cfg.region = "us-east-1"
    cfg.namespace = "acme"
    cfg.profile = None
    cfg.for_stage.return_value = _stage_cfg(mocker, stack_name="acme-dev")
    # Make the next step (credentials) exit so we don't reach real AWS, but prove
    # the validation gate did not block a valid DAG.
    boto = mocker.patch("polyris.deploy.boto3")
    boto.Session.side_effect = SystemExit(2)

    with pytest.raises(SystemExit) as exc:
        deploy.deploy_pipeline(dag)

    assert exc.value.code == 2  # passed the gate, failed later (as arranged)
    boto.Session.assert_called_once()


def test_deploy_refuses_when_account_cannot_be_verified(mocker):
    """Regression test: previously, any STS error not matching the specific
    substrings "credentials"/"access"/"AuthFailure" (e.g. a generic/unusual
    STS failure — an endpoint timeout, a malformed profile, anything else)
    fell through to `caller_identity = None` and CONTINUED past the
    account-mismatch guard entirely, since `if expected_account and
    caller_identity` silently evaluates False when caller_identity is None
    — the safety check meant to prevent an accidental wrong-account deploy
    was bypassed, not enforced, for this whole class of STS failure. It
    must now refuse to proceed instead."""
    dag = mocker.MagicMock()
    dag.dag_id = "acct-check"
    mocker.patch(
        "polyris.validation.validate_asl_from_dag",
        return_value=(True, [], []),
    )
    boto = mocker.patch("polyris.deploy.boto3")
    session = mocker.MagicMock()
    boto.Session.return_value = session
    sts = mocker.MagicMock()
    sts.get_caller_identity.side_effect = BotoCoreError()
    session.client.side_effect = lambda name, **_kw: sts if name == "sts" else mocker.MagicMock()

    cfg = mocker.patch("polyris.deploy.polyris_config")
    cfg.stage = "prod"
    cfg.region = "us-east-1"
    cfg.namespace = "acme"
    cfg.profile = None
    cfg.for_stage.return_value = _stage_cfg(mocker, stack_name="acme-prod")

    with pytest.raises(SystemExit) as exc:
        deploy.deploy_pipeline(dag)

    assert exc.value.code == 1
    # Must fail at the account-verification guard, not proceed to read the
    # SAM stack outputs for the (unverified) account.
    session.client.assert_any_call("sts")
    assert not any(
        call.args and call.args[0] == "cloudformation"
        for call in session.client.call_args_list
    )


def test_deploy_proceeds_when_account_matches(mocker):
    """Control: a real, matching caller identity must still let deployment
    proceed past the account guard (the fix must not make every deploy fail)."""
    dag = mocker.MagicMock()
    dag.dag_id = "acct-ok"
    mocker.patch(
        "polyris.validation.validate_asl_from_dag",
        return_value=(True, [], []),
    )
    boto = mocker.patch("polyris.deploy.boto3")
    session = mocker.MagicMock()
    boto.Session.return_value = session
    sts = mocker.MagicMock()
    sts.get_caller_identity.return_value = {"Account": "999999999999"}

    # SAM stack exists but returns no Outputs — simulates the "stack was
    # deployed against an older polyris/SAM template that predates the
    # required outputs" case. The point of this control test is to prove the
    # code got past the account guard and reached the SAM read.
    cfn = mocker.MagicMock()
    cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": [], "Parameters": []}]}

    def _client(name, **_kw):
        return {"sts": sts, "cloudformation": cfn}.get(name, mocker.MagicMock())
    session.client.side_effect = _client

    cfg = mocker.patch("polyris.deploy.polyris_config")
    cfg.stage = "prod"
    cfg.region = "us-east-1"
    cfg.namespace = "acme"
    cfg.profile = None
    cfg.for_stage.return_value = _stage_cfg(mocker, stack_name="acme-prod")

    with pytest.raises(SystemExit) as exc:
        deploy.deploy_pipeline(dag)

    # Passed the account guard (reached cloudformation), then correctly
    # stopped later because the SAM stack was missing required outputs.
    session.client.assert_any_call("cloudformation")
    cfn.describe_stacks.assert_called_with(StackName="acme-prod")
    assert exc.value.code == 1


def test_generate_cfn_template_rejects_unsubstituted_table_name():
    """If a required table parameter comes through empty (e.g. its SSM
    parameter was never created), _generate_cfn_template must fail loudly
    with a clear ValueError rather than silently deploy a state machine whose
    DynamoDB TableName is the literal string '${asset_subscriptions_table}' —
    the exact failure mode that shipped to production undetected."""
    from polyris import DAG, task, Asset
    from polyris.deploy import _generate_cfn_template

    trigger = Asset("ns/trigger")
    with DAG("gate-test", schedule=trigger) as dag:
        @task.sfn(arn="arn:aws:states:us-east-1:123456789012:stateMachine:x")
        def go():
            pass
        go()

    with pytest.raises(ValueError, match="asset_subscriptions_table"):
        _generate_cfn_template(
            dag=dag,
            namespace="acme",
            stage="dev",
            region="us-east-1",
            role_arn="arn:aws:iam::123456789012:role/x",
            start_run_function_arn="arn:aws:states:us-east-1:123456789012:stateMachine:wrapper",
            registry_table="real-registry",
            tokens_table="real-tokens",
            asset_subscriptions_table="",  # simulates a missing SSM parameter
            schedule_role_export="acme-dev-polyris-schedule-role-arn",
        )


def test_namespace_stage_length_guardrail(mocker):
    """deploy_pipeline exits early when namespace+stage exceeds NAMESPACE_STAGE_MAX_LEN,
    which test_platform.py derives from the longest IAM role name in template.yaml.

    Guards are skipped on --destroy (no IAM roles created); test uses deploy path.
    """
    # A project with config.py: its own naming applies, so the guard runs
    # before any AWS call (without config.py the platform's naming is
    # adopted first — see test_deploy_platform_discovery.py).
    mocker.patch("polyris.config._find_project_config", return_value="config.py")
    dag = mocker.MagicMock()
    dag.dag_id = "my-pipeline"
    mocker.patch(
        "polyris.validation.validate_asl_from_dag",
        return_value=(True, [], []),
    )
    cfg = mocker.patch("polyris.deploy.polyris_config")
    # namespace(24) + stage(10) = 34 > 33
    cfg.stage = "stagingxyz"
    cfg.for_stage.return_value = _stage_cfg(
        mocker,
        namespace="this-is-a-long-namespace",
        stack_name="some-stack",
    )
    boto = mocker.patch("polyris.deploy.boto3")

    with pytest.raises(SystemExit) as exc:
        deploy.deploy_pipeline(dag)  # deploy path: guards are active

    assert exc.value.code == 1
    boto.Session.assert_not_called()  # guard fires before any AWS work


def test_namespace_stage_length_guardrail_skipped_on_destroy(mocker):
    """Guards are skipped on --destroy so existing over-limit stacks can still be removed."""
    dag = mocker.MagicMock()
    dag.dag_id = "my-pipeline"
    cfg = mocker.patch("polyris.deploy.polyris_config")
    # namespace(24) + stage(9) = 33 > 30 — would fail on deploy, must pass on destroy
    cfg.stage = "stagingxy"
    cfg.for_stage.return_value = _stage_cfg(
        mocker,
        namespace="this-is-a-long-namespace",
        stack_name="some-stack",
    )
    boto = mocker.patch("polyris.deploy.boto3")
    boto.Session.side_effect = SystemExit(2)  # guard passed → boto reached → arranged exit

    with pytest.raises(SystemExit) as exc:
        deploy.deploy_pipeline(dag, destroy=True)

    assert exc.value.code == 2  # reached boto, not the IAM guard


def _pipeline(dag_id, schedule):
    """A pipeline of one task with ``schedule``."""
    from polyris import DAG, task

    with DAG(dag_id, schedule=schedule) as dag:
        @task.sfn(arn="arn:aws:states:us-east-1:000000000000:stateMachine:x")
        def t():
            pass
        t()
    return dag


def _deploy_to_the_guards(mocker, dag):
    """deploy_pipeline(dag) under a project config.py (its own naming applies, so the guards run before any AWS
    call); boto3.Session exits with 2, so an exit with 2 says the guards let the deploy through."""
    mocker.patch("polyris.config._find_project_config", return_value="config.py")
    mocker.patch(
        "polyris.validation.validate_asl_from_dag",
        return_value=(True, [], []),
    )
    cfg = mocker.patch("polyris.deploy.polyris_config")
    cfg.stage = "prod"
    cfg.for_stage.return_value = _stage_cfg(
        mocker,
        namespace="my-ns",
        stack_name="some-stack",
    )
    boto = mocker.patch("polyris.deploy.boto3")
    boto.Session.side_effect = SystemExit(2)  # guard passed → boto reached → arranged exit

    with pytest.raises(SystemExit) as exc:
        deploy.deploy_pipeline(dag)  # deploy path: guards are active
    return exc.value.code


@pytest.mark.parametrize("dag_id,code", [("d" * 37, 1), ("d" * 36, 2)])
def test_schedule_name_dag_id_length_guardrail(mocker, dag_id, code):
    """deploy_pipeline exits when the schedule's name would exceed EventBridge Scheduler's 64 chars.

    Schedule: {namespace}-{stage}-polyris-{dag_id}-schedule
    = len(ns)+1+len(stage)+9+len(dag_id)+9 must be ≤ 64
    → len(ns)+len(stage)+len(dag_id) ≤ 45.

    With ns=5, stage=4 (total 9), dag_id may have 36 chars and not 37. Since 1.4 the pipeline
    creates no scheduler role, whose name was the limit before (ADR #142 §4).
    Guard only fires for a pipeline with a schedule expression (dag.schedule_expression).
    """
    assert _deploy_to_the_guards(mocker, _pipeline(dag_id, "@daily")) == code


@pytest.mark.parametrize("schedule", [None, "@once", "asset"], ids=["manual", "once", "asset"])
def test_schedule_name_guard_skipped_for_a_pipeline_without_a_schedule(mocker, schedule):
    """Guard 2 must NOT fire for a pipeline without a schedule: manual, @once or asset-triggered (they have no
    EventBridge schedule; the review of the code defects for @once)."""
    from polyris import Asset

    dag = _pipeline("d" * 37, Asset("ns/orders") if schedule == "asset" else schedule)  # 37 fails if the guard fired
    assert _deploy_to_the_guards(mocker, dag) == 2  # reached boto, not the schedule-name guard


@pytest.mark.parametrize("command", [deploy.main, deploy.main_destroy])
@pytest.mark.parametrize("bulk", [False, True], ids=["one file", "--all"])
@pytest.mark.parametrize("role", ["'same'", "'analytics'", "config.roles['analytics']"])
def test_an_unknown_stage_is_named_before_any_pipeline_file_runs(
        tmp_path, monkeypatch, mocker, capsys, command, bulk, role):
    """``--stage prd`` ended in a ValueError's traceback. Where a task has a role, the role was blamed
    instead, since an unknown stage has no roles: by the validation, or while the file loaded."""
    (tmp_path / "config.py").write_text(
        'ENVIRONMENTS = {"dev": {"namespace": "acme"}, "prod": {"namespace": "acme", '
        '"roles": {"analytics": "arn:aws:iam::123456789012:role/polyris-tasks/analytics"}}}\n')
    folder = tmp_path / "orders" if bulk else tmp_path
    folder.mkdir(exist_ok=True)
    (folder / "dag.py").write_text(
        "from pathlib import Path\n"
        "from polyris import DAG, task\n"
        "from polyris.config import config\n"
        f"Path({str(tmp_path / 'ran')!r}).touch()\n"
        "with DAG('orders', schedule=None) as dag:\n"
        f"    @task.lambda_function(function_name='x', role={role})\n"
        "    def load(): pass\n"
        "    load()\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("POLYRIS_STAGE", "x")  # the command sets it: put back after the test
    boto = mocker.patch("polyris.deploy.boto3")
    monkeypatch.setattr("sys.argv", ["polyris-deploy", "--stage", "prd", *(["--all"] if bulk else [])])
    deploy.polyris_config.reset()
    try:
        with pytest.raises(SystemExit) as exit_:
            command()
    finally:
        deploy.polyris_config.reset()
    assert exit_.value.code == 1
    assert capsys.readouterr().out.strip() == (
        "❌ Unknown stage 'prd'. Configured stages: ['dev', 'prod']. Check --stage or DEFAULT_STAGE in config.py.")
    assert not (tmp_path / "ran").exists()
    boto.Session.assert_not_called()


def test_a_known_stage_still_reaches_the_pipeline_file(tmp_path, monkeypatch, mocker):
    (tmp_path / "config.py").write_text('ENVIRONMENTS = {"dev": {"namespace": "acme"}}\n')
    (tmp_path / "dag.py").write_text("from polyris import DAG\nwith DAG('orders', schedule=None) as dag:\n    pass\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("POLYRIS_STAGE", "x")
    deployed = mocker.patch("polyris.deploy.deploy_pipeline")
    monkeypatch.setattr("sys.argv", ["polyris-deploy", "--stage", "dev"])
    deploy.polyris_config.reset()
    try:
        deploy.main()
    finally:
        deploy.polyris_config.reset()
    assert deployed.call_args.kwargs["stage"] == "dev"
