"""Tests for the new deploy-time UX pieces:

* ``stack_name`` accessor on ``PolyrisConfig`` and ``_StageConfig``
* ``_warn_conflicts`` — loud override warnings when CLI ≠ config
* ``_print_deploy_summary`` — the pre-deploy target block
* ``_fail_no_stack_name`` — actionable error when nothing resolves a stack name
* ``_read_sam_stack`` — CFN describe_stacks reader, with "stack not found" path

Mocking follows Principle #14: boto3 is patched at the SDK boundary (via
``session.client``); everything above it is real code exercising real logic.
"""
from __future__ import annotations

import pytest

from polyris.config import PolyrisConfig, _StageConfig
from polyris import deploy as deploy_mod


# ─────────────────────────────────────────────────────────────────────
#  stack_name accessor (config.py)
# ─────────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _config_from_the_test(monkeypatch):
    """``_cfg`` sets the environments itself: never let the config load a config.py from disk.
    ``PolyrisConfig._loaded`` is shared by the class, so the order of the tests decided whether
    it did, and a test run alone failed (the docs audit after 1.3)."""
    monkeypatch.setattr(PolyrisConfig, "_loaded", True)


def _cfg(environments, default_stage="dev"):
    """Build a PolyrisConfig without touching the filesystem."""
    c = PolyrisConfig.__new__(PolyrisConfig)  # bypass __init__/_load
    c._environments = environments
    c._default_stage = default_stage
    return c


def _clear_stack_env(monkeypatch):
    for var in ("POLYRIS_STACK", "POLYRIS_STACK_NAME"):
        monkeypatch.delenv(var, raising=False)


class TestStackNameOnPolyrisConfig:
    def test_reads_from_env_config(self, monkeypatch):
        _clear_stack_env(monkeypatch)
        c = _cfg({"dev": {"stack_name": "acme-dev"}})
        assert c.stack_name == "acme-dev"

    def test_returns_none_when_not_set(self, monkeypatch):
        _clear_stack_env(monkeypatch)
        c = _cfg({"dev": {"namespace": "acme"}})
        assert c.stack_name is None

    def test_env_var_polyris_stack_wins(self, monkeypatch):
        monkeypatch.setenv("POLYRIS_STACK", "from-env")
        c = _cfg({"dev": {"stack_name": "from-config"}})
        assert c.stack_name == "from-env"

    def test_env_var_polyris_stack_name_also_wins(self, monkeypatch):
        _clear_stack_env(monkeypatch)
        monkeypatch.setenv("POLYRIS_STACK_NAME", "from-legacy-env")
        c = _cfg({"dev": {"stack_name": "from-config"}})
        assert c.stack_name == "from-legacy-env"


class TestStackNameOnStageConfig:
    def _stage(self, environments, stage="dev"):
        parent = _cfg(environments, default_stage=stage)
        return _StageConfig(parent, stage)

    def test_reads_from_env_config(self, monkeypatch):
        _clear_stack_env(monkeypatch)
        sc = self._stage({"dev": {"stack_name": "acme-dev"}})
        assert sc.stack_name == "acme-dev"

    def test_returns_none_when_not_set(self, monkeypatch):
        _clear_stack_env(monkeypatch)
        sc = self._stage({"dev": {}})
        assert sc.stack_name is None

    def test_env_var_wins(self, monkeypatch):
        monkeypatch.setenv("POLYRIS_STACK", "override")
        sc = self._stage({"dev": {"stack_name": "config"}})
        assert sc.stack_name == "override"

    def test_stage_view_reads_the_requested_stage_not_default(self, monkeypatch):
        # A bug worth pinning: `PolyrisConfig.namespace` used to read from
        # DEFAULT_STAGE even when --stage prod was passed. _StageConfig fixes
        # that — verify stack_name follows the same rule.
        _clear_stack_env(monkeypatch)
        parent = _cfg(
            {
                "dev": {"stack_name": "acme-dev"},
                "prod": {"stack_name": "acme-prod"},
            },
            default_stage="dev",
        )
        sc_prod = _StageConfig(parent, "prod")
        assert sc_prod.stack_name == "acme-prod"


# ─────────────────────────────────────────────────────────────────────
#  _warn_conflicts
# ─────────────────────────────────────────────────────────────────────


class TestWarnConflicts:
    def test_prints_warning_when_cli_overrides_config(self, capsys):
        deploy_mod._warn_conflicts(
            cli={"region": "us-west-2"},
            config={"region": "us-east-1"},
        )
        out = capsys.readouterr().out
        assert "region us-west-2 overrides" in out
        assert "us-east-1" in out

    def test_silent_when_cli_matches_config(self, capsys):
        deploy_mod._warn_conflicts(
            cli={"region": "us-east-1"},
            config={"region": "us-east-1"},
        )
        assert capsys.readouterr().out == ""

    def test_silent_when_cli_arg_not_provided(self, capsys):
        # CLI arg == None means the user didn't pass it — config wins,
        # no override happened, no warning.
        deploy_mod._warn_conflicts(
            cli={"region": None, "profile": None},
            config={"region": "us-east-1", "profile": "my-dev"},
        )
        assert capsys.readouterr().out == ""

    def test_silent_when_config_missing(self, capsys):
        # config doesn't have the key at all — CLI is the only source,
        # so no "override" to warn about.
        deploy_mod._warn_conflicts(
            cli={"region": "us-west-2"},
            config={},
        )
        assert capsys.readouterr().out == ""

    def test_warns_per_conflicting_field(self, capsys):
        deploy_mod._warn_conflicts(
            cli={"region": "us-west-2", "profile": "one-off"},
            config={"region": "us-east-1", "profile": "normal"},
        )
        out = capsys.readouterr().out
        assert "region us-west-2" in out
        assert "profile one-off" in out


# ─────────────────────────────────────────────────────────────────────
#  _print_deploy_summary
# ─────────────────────────────────────────────────────────────────────


class TestPrintDeploySummary:
    def test_prints_every_field_and_stack_hint(self, capsys):
        deploy_mod._print_deploy_summary(
            dag_id="daily_orders",
            stage="dev",
            config_file=None,
            stack_name="acme-dev",
            namespace="acme",
            region="us-east-1",
            profile="my-dev",
            account="123456789012",
            pipeline_stack="acme-dev-polyris-daily_orders",
        )
        out = capsys.readouterr().out
        assert "daily_orders" in out
        assert "stage:" in out and "dev" in out
        assert "platform stack:" in out and "acme-dev" in out
        # The hint that ties the platform stack to CFN outputs is what makes the
        # summary *educational*, not just decorative — pin it.
        assert "CloudFormation outputs" in out
        assert "acme" in out and "us-east-1" in out
        assert "my-dev" in out
        assert "acme-dev-polyris-daily_orders" in out

    def test_names_the_config_file_and_the_account(self, capsys, tmp_path):
        """ADR #134: which config.py applied, and which account the credentials reach,
        are on screen before the first write — a fall-back to defaults is visible."""
        cfg = tmp_path / "config.py"
        deploy_mod._print_deploy_summary(
            dag_id="x", stage="dev", config_file=cfg, stack_name="acme-dev", namespace="acme",
            region="us-east-1", profile="my-dev", account="944861944755", pipeline_stack="acme-dev-polyris-x",
        )
        out = capsys.readouterr().out
        assert f"config:          {cfg}" in out and "account:         944861944755" in out
        deploy_mod._print_deploy_summary(
            dag_id="x", stage="dev", config_file=None, stack_name="acme-dev", namespace="acme",
            region="us-east-1", profile=None, account="902743479182", pipeline_stack="acme-dev-polyris-x",
        )
        assert "config:          none" in capsys.readouterr().out

    def test_a_named_config_that_cannot_be_used_stops_polyris_deploy_before_aws(self, monkeypatch, mocker, capsys, tmp_path):
        """F17: POLYRIS_CONFIG left pointing at a deleted file; the deploy went on to the
        default account. It stops now, before any AWS call."""
        session = mocker.patch.object(deploy_mod.boto3, "Session")
        (tmp_path / "dag.py").write_text(
            "from polyris import DAG, task\n"
            "with DAG('f17-named-config-guard', schedule=None) as dag:\n"
            "    @task.sfn(arn='arn:aws:states:us-east-1:123456789012:stateMachine:s')\n"
            "    def t():\n"
            "        pass\n"
            "    t()\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("POLYRIS_CONFIG", str(tmp_path / "gone" / "config.py"))
        monkeypatch.setattr("sys.argv", ["polyris-deploy", "--stage", "dev"])
        deploy_mod.polyris_config.reset()
        with pytest.raises(SystemExit) as exit_info:
            deploy_mod.main()
        assert exit_info.value.code == 1
        assert "does not exist" in capsys.readouterr().out
        session.assert_not_called()

    def test_shows_default_placeholder_when_profile_none(self, capsys):
        deploy_mod._print_deploy_summary(
            dag_id="x",
            stage="dev",
            config_file=None,
            stack_name="acme-dev",
            namespace="acme",
            region="us-east-1",
            profile=None,
            account="123456789012",
            pipeline_stack="acme-dev-polyris-x",
        )
        assert "(default)" in capsys.readouterr().out

    def test_colors_header_bold_and_identifiers_cyan_when_tty(self, mocker, capsys):
        """Lock in the visible-coloring contract per polyris/CLAUDE.md.

        Without this test, removing any individual `_c(...)` call would still
        leave all 2495 other tests green — the user complaint that drove the
        coloring change ("output not colored") would silently return.
        """
        from polyris._ansi import BOLD, CYAN
        mocker.patch("sys.stdout.isatty", return_value=True)
        deploy_mod._print_deploy_summary(
            dag_id="daily_orders",
            stage="prod",
            config_file=None,
            stack_name="acme-prod",
            namespace="acme",
            region="us-east-1",
            profile="my-prod",
            account="123456789012",
            pipeline_stack="acme-prod-polyris-daily_orders",
        )
        out = capsys.readouterr().out
        assert BOLD in out, "Deploy target header must be BOLD"
        # Every identifier value must be wrapped in CYAN
        for identifier in (
            "daily_orders", "prod", "acme-prod", "acme", "us-east-1",
            "my-prod", "acme-prod-polyris-daily_orders",
        ):
            assert f"{CYAN}{identifier}" in out, f"identifier {identifier!r} must be CYAN"

    def test_no_ansi_codes_when_not_a_tty(self, mocker, capsys):
        """CI logs, pipes, redirect-to-file must stay plain-text."""
        mocker.patch("sys.stdout.isatty", return_value=False)
        deploy_mod._print_deploy_summary(
            dag_id="x", stage="dev", config_file=None, stack_name="s", namespace="n",
            region="r", profile="p", account="123456789012", pipeline_stack="ps",
        )
        assert "\x1b[" not in capsys.readouterr().out


# ─────────────────────────────────────────────────────────────────────
#  _fail_no_stack_name
# ─────────────────────────────────────────────────────────────────────


class TestFailNoStackName:
    def test_exits_nonzero_with_actionable_message(self, capsys):
        with pytest.raises(SystemExit) as exc:
            deploy_mod._fail_no_stack_name("dev")
        assert exc.value.code == 1
        out = capsys.readouterr().out
        # The message must name the config key AND point at the alternative CLI
        # flag — otherwise the user is left guessing where to put the fix.
        assert "stack_name" in out
        assert "dev" in out
        assert "--stack" in out
        assert "<namespace>-<stage>" in out  # the platform stack polyris-up created
        assert "samconfig.toml" not in out    # a polyris-up user has none

    def test_recommends_polyris_init_when_no_config_py_exists(self, mocker, capsys):
        # A brand-new project has no config.py yet; telling the user to "add
        # stack_name to your config.py" is useless when the file doesn't
        # exist. Point them at polyris-init instead.
        mocker.patch("polyris.config._find_project_config", return_value=None)
        with pytest.raises(SystemExit):
            deploy_mod._fail_no_stack_name("dev")
        out = capsys.readouterr().out
        assert "polyris-init --project" in out
        assert "--stack" in out  # still show the CLI-alternative escape hatch


# ─────────────────────────────────────────────────────────────────────
#  _read_sam_stack
# ─────────────────────────────────────────────────────────────────────


class TestReadSamStack:
    def test_returns_outputs_and_params_dicts(self, mocker):
        session = mocker.MagicMock()
        cfn = session.client.return_value
        cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "Description": "Polyris platform v1.5.0",
                    "Outputs": [
                        {"OutputKey": "StartRunFunctionArn", "OutputValue": "arn:wrap"},
                        {"OutputKey": "PipelineRegistryTable", "OutputValue": "reg"},
                    ],
                    "Parameters": [
                        {"ParameterKey": "Stage", "ParameterValue": "dev"},
                        {"ParameterKey": "Namespace", "ParameterValue": "acme"},
                    ],
                }
            ]
        }
        outputs, params, version = deploy_mod._read_sam_stack(session, "acme-dev")

        assert version == "1.5.0"
        assert outputs == {
            "StartRunFunctionArn": "arn:wrap",
            "PipelineRegistryTable": "reg",
        }
        assert params == {"Stage": "dev", "Namespace": "acme"}
        session.client.assert_called_once_with("cloudformation")
        cfn.describe_stacks.assert_called_once_with(StackName="acme-dev")

    def test_missing_stack_exits_with_hint(self, mocker, capsys):
        from botocore.exceptions import ClientError

        session = mocker.MagicMock()
        cfn = session.client.return_value
        cfn.describe_stacks.side_effect = ClientError(
            {"Error": {"Code": "ValidationError",
                       "Message": "Stack with id acme-dev does not exist"}},
            "DescribeStacks",
        )

        with pytest.raises(SystemExit) as exc:
            deploy_mod._read_sam_stack(session, "acme-dev")
        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "acme-dev" in out
        assert "polyris-up" in out            # tells the user the recovery
        assert "sam deploy" not in out
        assert "<namespace>-<stage>" in out   # names the value to check

    def test_other_client_errors_propagate(self, mocker):
        from botocore.exceptions import ClientError

        session = mocker.MagicMock()
        cfn = session.client.return_value
        cfn.describe_stacks.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "no perms"}},
            "DescribeStacks",
        )
        # Non-"does not exist" errors must not be swallowed (ADR #38): the
        # caller sees them.
        with pytest.raises(ClientError):
            deploy_mod._read_sam_stack(session, "acme-dev")

    def test_handles_stack_with_no_outputs_or_params(self, mocker):
        # A brand-new stack right after CREATE_IN_PROGRESS has neither
        # Outputs nor Parameters populated in describe_stacks. Guard against
        # a None-safe traversal so the reader doesn't crash on that state.
        session = mocker.MagicMock()
        cfn = session.client.return_value
        cfn.describe_stacks.return_value = {"Stacks": [{}]}
        outputs, params, version = deploy_mod._read_sam_stack(session, "acme-dev")
        assert version is None
        assert outputs == {}
        assert params == {}


# ─────────────────────────────────────────────────────────────────────
#  SAM_STACK_OUTPUT_KEYS — pin the constant so a template rename is caught
# ─────────────────────────────────────────────────────────────────────


class TestSamStackOutputKeys:
    def test_lists_the_required_outputs(self):
        # If sam/template.yaml renames one of these, this test breaks and
        # forces the reader to be updated in the same change (Principle #13).
        assert deploy_mod.SAM_STACK_OUTPUT_KEYS == (
            "StartRunFunctionArn",
            "OrchestrationRoleArn",
            "PipelineRegistryTable",
            "PipelineTokensTable",
            "AssetSubscriptionsTable",
            "PipelineSpecsTable",
            "ResultsBucket",
            "PipelineScheduleRoleArn",
        )

    def test_every_output_it_reads_is_one_the_template_has(self):
        """A rename in sam/template.yaml fails here, not at the first deploy (the review of 1.4.0)."""
        from sam_template import load_template

        import polyris.platform as platform

        outputs = set(load_template(tagged=False)["Outputs"])
        assert set(deploy_mod.SAM_STACK_OUTPUT_KEYS) <= outputs
        constants = {name: value for name, value in vars(platform).items() if name.startswith("OUTPUT_")}
        assert {name: value for name, value in constants.items() if value not in outputs} == {}
