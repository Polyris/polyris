"""
polyris deploy — CloudFormation-based pipeline deployment.

CloudFormation-based pipeline deployment.

Usage:
    # From pipeline directory
    cd pipelines/acme/daily
    polyris-deploy

    # Or with options
    polyris-deploy --stage prod
    polyris-deploy --dry-run
    polyris-deploy --destroy

Workflow:
    1. Reads dag.py (imports DAG)
    2. Resolves environment config (config.py or CLI overrides)
    3. Reads infra ARNs/tables from the SAM CloudFormation stack outputs
    4. Generates ASL JSON
    5. Generates CloudFormation template
    6. Writes the task specs to pipeline-specs, reads them back and checks them
    7. Deploys via a CloudFormation change set (boto3)
    8. Stamps the deploy-owned registry fields; calls SFN with register_only=true
"""

import hashlib
import json
import os
import sys
import argparse
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Literal, Optional, Sequence, Set, Tuple

import boto3
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    NoCredentialsError,
    ProfileNotFound,
)

from .generators import (
    SCHEDULED_TIME_FIELD,
    build_spec_version,
    generate_step_function_json,
    generate_dag_hash,
    query_date_rows,
)
from . import limits
from .assets import _flatten_asset_names
from .coordination import spec_store, task_spec
from .dag import DAG
from . import folder_process
from .loader import PipelineLoadError, duplicate_dag_ids, files_in, load_pipeline, out_of_reach_warnings, pipeline_folders
from . import resource_tags
from .cfn_changeset import (
    TEMPLATE_BODY_LIMIT,
    ChangeSetError,
    StackStillRunning,
    all_stacks,
    create_change_set,
    delete_stack,
    describe_stack,
    execute_change_set,
    start_event_watcher,
    verify_change_set_template,
)
from .executions import stack_machines, stop_running
from .platform import (
    NAMESPACE_STAGE_MAX_LEN,
    OUTPUT_ASSET_SUBSCRIPTIONS_TABLE,
    OUTPUT_CONSOLE_URL,
    OUTPUT_DEPLOY_POLICY,
    OUTPUT_ORCHESTRATION_ROLE,
    OUTPUT_REGISTRY_TABLE,
    OUTPUT_RESULTS_BUCKET,
    OUTPUT_SCHEDULE_ROLE,
    OUTPUT_SPECS_TABLE,
    OUTPUT_START_RUN,
    OUTPUT_TOKENS_TABLE,
    PARAM_NAMESPACE,
    PARAM_STAGE,
    QUERY_DATES_FROM,
    AmbiguousPlatformStack,
    default_task_role_name,
    fills_query_dates,
    is_platform_stack,
    parameters_of,
    schedule_role_export,
    select_platform_stack,
    version_from_description,
)
from . import __version__
from .config import ConfigError, use_stage
from .config import config as polyris_config
from ._ansi import c as _c, colorize_parser, BOLD, BOLD_GREEN, CYAN
from .validation import same_account_role_errors
from .resource_check import (
    check_resource_references,
    print_resource_check_result,
    check_resource_overrides,
    print_resource_override_result,
)


# =============================================================================
# CFN Template Generation
# =============================================================================


def _generate_cfn_template(
    dag: DAG,
    *,
    namespace: str,
    stage: str,
    region: str,
    role_arn: str,
    start_run_function_arn: str,
    registry_table: str,
    tokens_table: str,
    asset_subscriptions_table: str,
    schedule_role_export: str,
    log_retention_days: int = 30,
    log_level: str = "ERROR",
) -> dict:
    """Generate CloudFormation template for a single pipeline.

    The stack holds no IAM resource (ADR #142 §4): its state machine runs as the platform's
    orchestration role (``role_arn``), and its schedule starts it with the platform's schedule role,
    imported from the export named ``schedule_role_export``. The import keeps the platform from
    dropping that role while a pipeline uses it (ADR #142 §4).
    """

    full_name = f"{namespace}-{stage}-polyris-{dag.dag_id}"
    asl_json = generate_step_function_json(
        dag,
        start_run_function_arn=start_run_function_arn,
        registry_table=registry_table,
        tokens_table=tokens_table,
        asset_subscriptions_table=asset_subscriptions_table,
    )

    # Fail fast, before anything reaches AWS, if a template variable was never
    # substituted — deploying it anyway just defers the same failure to the
    # first real API call that uses the literal '${...}' string (this is
    # exactly how the asset_subscriptions_table bug surfaced: DynamoDB
    # rejected TableName='${asset_subscriptions_table}' with a
    # ValidationException, well after the stack had already deployed).
    if "${" in asl_json:
        import re

        leftover = sorted(set(re.findall(r"\$\{([a-zA-Z0-9_]+)\}", asl_json)))
        raise ValueError(
            f"The Step Functions definition of '{dag.dag_id}' holds ${{...}} that nothing substitutes: "
            f"{leftover}. polyris-validate refuses one in a task's or a step's resource; one left here is in "
            f"another field of a step (a message, a payload, a header): write the value it stands for. One "
            f"that names a platform table (tokens_table, …) is a parameter polyris did not pass: report it."
        )

    resources = {}
    outputs = {}
    # Every resource AWS can tag carries the billing tags (ADR #132). AWS::Scheduler::Schedule cannot.
    tags = resource_tags.pipeline_tags(namespace, stage, dag.dag_id)

    # Log Group
    resources["PipelineLogGroup"] = {
        "Type": "AWS::Logs::LogGroup",
        "Properties": {
            "LogGroupName": f"/{namespace}/{stage}/polyris/{dag.dag_id}",
            "RetentionInDays": log_retention_days,
            "Tags": tags,
        },
    }

    # Step Function
    resources["PipelineStateMachine"] = {
        "Type": "AWS::StepFunctions::StateMachine",
        "Properties": {
            "StateMachineName": full_name,
            "RoleArn": role_arn,
            "DefinitionString": asl_json,
            "LoggingConfiguration": {
                "Level": log_level,
                "IncludeExecutionData": False,
                "Destinations": [
                    {"CloudWatchLogsLogGroup": {"LogGroupArn": {"Fn::GetAtt": ["PipelineLogGroup", "Arn"]}}}
                ],
            },
            "Tags": tags,
        },
        "DependsOn": "PipelineLogGroup",
    }

    # EventBridge schedule (time-based) — via EventBridge Scheduler, which starts the
    # pipeline's state machine directly (ADR #55)
    # (AWS::Scheduler::Schedule), not the classic AWS::Events::Rule, which
    # AWS's own console now labels "legacy" in favor of Scheduler.
    # None for a pipeline without a schedule: manual, @once or on assets (DAG.schedule_expression).
    schedule_expr = dag.schedule_expression
    if schedule_expr:
        # Logical ID deliberately NOT "PipelineScheduleRule" (the pre-
        # migration name, when this was an AWS::Events::Rule): confirmed via
        # a real deploy attempt that CloudFormation refuses an in-place
        # resource TYPE change on the same logical ID ("Update of resource
        # type is not permitted"). Keeping a distinct name makes this an
        # add (this resource) + remove (the old Events::Rule, now absent
        # from the template) pair instead — which CloudFormation supports.
        # Do not rename this back to "PipelineScheduleRule".
        resources["PipelineSchedule"] = {
            "Type": "AWS::Scheduler::Schedule",
            "Properties": {
                "Name": f"{full_name}-schedule",
                "Description": f"Schedule for {dag.dag_id}",
                "ScheduleExpression": schedule_expr,
                "State": "DISABLED" if dag.is_paused_upon_creation else "ENABLED",
                "FlexibleTimeWindow": {"Mode": "OFF"},
                "Target": {
                    "Arn": {"Ref": "PipelineStateMachine"},
                    "RoleArn": {"Fn::ImportValue": schedule_role_export},
                    "Input": json.dumps(
                        {
                            "triggered_by": "schedule",
                            "schedule": schedule_expr,
                            # The run's date is the day the schedule fired it for, not the day it started (ADR #133).
                            SCHEDULED_TIME_FIELD: "<aws.scheduler.scheduled-time>",
                        }
                    ),
                },
            },
            "DependsOn": ["PipelineStateMachine"],
        }

    outputs["StateMachineArn"] = {
        "Description": f"ARN of {dag.dag_id} Step Function",
        "Value": {"Ref": "PipelineStateMachine"},
        "Export": {"Name": f"{namespace}-{stage}-polyris-{dag.dag_id}-arn"},
    }

    outputs["DagHash"] = {
        "Description": "DAG hash for change detection",
        "Value": generate_dag_hash(dag),
    }

    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": (f"Polyris pipeline: {dag.dag_id}. {dag.description or ''} Managed by polyris-deploy.").strip(),
        "Resources": resources,
        "Outputs": outputs,
    }


# =============================================================================
# Registration
# =============================================================================


def _stamp_registered_at(
    session: "boto3.Session",
    registry_table: str,
    dag_id: str,
) -> None:
    """Write the deploy-owned fields on pipeline-registry: registered_at, the "last
    deploy" timestamp, and the format the pipeline was deployed with
    (``task_spec.REGISTRY_FORMAT_FIELD``), which the console compares with the
    format it reads to mark a pipeline that needs a redeploy (ADR #137, *Migration and upgrade*).

    This is the authoritative writer for both. The pipeline SFN's
    own Register_Pipeline state deliberately does NOT touch them, so
    every normal run leaves them alone and the UI's "Deployed at X" stays
    anchored to the actual deploy, not the last execution start.

    First-ever deploy: the registry row doesn't exist yet; UpdateItem upserts
    with just pipeline_name + registered_at. The subsequent register_only SFN
    run fills in sfn_arn / tasks / dag / schedule / asset_schedule via its own
    UpdateItem — the two writes merge into the same row.
    """
    ddb = session.client("dynamodb")
    try:
        ddb.update_item(
            TableName=registry_table,
            Key={"pipeline_name": {"S": dag_id}},
            UpdateExpression="SET registered_at = :now, #format = :format",
            ExpressionAttributeNames={"#format": task_spec.REGISTRY_FORMAT_FIELD},
            ExpressionAttributeValues={
                ":now": {"S": datetime.now(timezone.utc).isoformat()},
                ":format": {"N": str(task_spec.FORMAT_VERSION)},
            },
        )
    except (ClientError, BotoCoreError) as e:
        print(f"\n❌ Could not record deploy time for '{dag_id}' on '{registry_table}': {e}")
        sys.exit(1)


#: The calls polyris-deploy makes on pipeline-specs, which its role must be allowed (IAM_PERMISSIONS.md).
SPECS_TABLE_ACTIONS = ("dynamodb:PutItem", "dynamodb:BatchWriteItem", "dynamodb:BatchGetItem", "dynamodb:Query")


def _write_specs(session: "boto3.Session", specs_table: str, version: task_spec.Version) -> None:
    """Write the pipeline's task specs, read them back and check them, before any change set (ADR #137 §8).

    A text is written once per hash and a version only names its texts. A failure of
    any step stops the deploy before CloudFormation is touched, so a definition never
    names a spec version the table does not hold whole.
    """
    print(f"\nWriting {version.task_count} task spec(s) to {_c(specs_table, CYAN)}...")
    ddb = session.client("dynamodb")
    try:
        written = spec_store.write(ddb, specs_table, version)
        spec_store.verify(ddb, specs_table, version)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        print(f"\n❌ Could not write the task specs of '{version.pipeline}' to {specs_table}: {e}")
        if code in ("AccessDeniedException", "AccessDenied", "UnauthorizedOperation"):
            print(f"   The role that runs polyris-deploy needs {', '.join(SPECS_TABLE_ACTIONS)} on "
                  f"{specs_table} (see IAM_PERMISSIONS.md).")
        print("   Nothing was deployed.")
        sys.exit(1)
    except (task_spec.SpecError, BotoCoreError) as e:
        print(f"\n❌ The task specs of '{version.pipeline}' could not be confirmed in {specs_table}: {e}")
        print("   Nothing was deployed.")
        sys.exit(1)
    print(f"  ✅ Spec version {_c(version.spec_id, CYAN)}: {written} new text(s), read back and checked")


def _register_pipeline(
    sfn_arn: str,
    dag_id: str,
    region: str,
    profile: Optional[str] = None,
):
    """Trigger pipeline registration via Step Function."""
    session = boto3.Session(profile_name=profile, region_name=region)
    sfn = session.client("stepfunctions")
    suffix = uuid.uuid4().hex[:8]
    raw_name = f"{dag_id}-register-{suffix}"
    execution_name = raw_name[:80]

    print(f"  Registering pipeline {dag_id}...")
    try:
        sfn.start_execution(
            stateMachineArn=sfn_arn,
            name=execution_name,
            input=json.dumps({"register_only": True, "triggered_by": "polyris-deploy"}),
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ExecutionAlreadyExists":
            pass  # idempotent — a concurrent deploy registered first; this one is a no-op
        else:
            raise
    print("  ✅ Registration triggered")


def denies_pass_role(text: str) -> bool:
    """Whether an AWS error text is a refused ``iam:PassRole``, as IAM words it in an API error or a
    stack event ("... is not authorized to perform: iam:PassRole on resource ...")."""
    return "iam:PassRole" in text and ("not authorized" in text or "AccessDenied" in text)


def _pass_role_denied(cfn, stack_name: str, error: Exception) -> str:
    """The refused ``iam:PassRole`` a failed deploy failed on, in its error or in a stack event of its last
    operation, or "". A role that lacks the platform's deploy policy fails there (ADR #142 §2), and so does
    the rollback of a pipeline's first redeploy on 1.4 to its own scheduler role (§7)."""
    if denies_pass_role(str(error)):
        return str(error)
    try:
        events = cfn.describe_stack_events(StackName=stack_name).get("StackEvents", [])
    except (ClientError, BotoCoreError) as e:
        print(f"   (could not read the stack's events: {e})")
        return ""
    for event in events:  # newest first, back to the start of the last operation
        reason = event.get("ResourceStatusReason") or ""
        if denies_pass_role(reason):
            return reason
        if (event.get("ResourceType") == "AWS::CloudFormation::Stack"
                and event.get("ResourceStatusReason") == "User Initiated"):
            break
    return ""


# =============================================================================
# Config resolution + pre-deploy summary
# =============================================================================

# Names of the CloudFormation Outputs the platform stack exports for pipeline
# deploys. See sam/template.yaml. Kept as a constant so the reader here and any
# tests import the same names — a rename in the template that misses this
# constant is caught immediately (Principle #13).
SAM_STACK_OUTPUT_KEYS = (
    OUTPUT_START_RUN,
    OUTPUT_ORCHESTRATION_ROLE,
    OUTPUT_REGISTRY_TABLE,
    OUTPUT_TOKENS_TABLE,
    OUTPUT_ASSET_SUBSCRIPTIONS_TABLE,
    OUTPUT_SPECS_TABLE,
    OUTPUT_RESULTS_BUCKET,
    OUTPUT_SCHEDULE_ROLE,
)


def _read_sam_stack(session: "boto3.Session", stack_name: str) -> Tuple[dict, dict, Optional[str]]:
    """Return ({OutputKey: OutputValue}, {ParameterKey: ParameterValue}, version) for the platform stack.

    The version is None for a stack ``polyris-up`` did not install.

    Raises ClientError with a wrapped, actionable message when the stack does
    not exist — the user's likely mistake is that the platform was never installed
    here (``polyris-up``), or the name in config.py is stale.
    """
    cfn = session.client("cloudformation")
    try:
        stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    except ClientError as e:
        if "does not exist" in str(e):
            print(f"\n❌ Platform stack '{stack_name}' not found in this account/region.")
            print("   Two things to check:")
            print(f"     1) Is the platform installed here? {_c('polyris-up', CYAN)} installs it.")
            print("     2) Do stack_name in your config.py, or --stack, name it: <namespace>-<stage>?")
            sys.exit(1)
        raise
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs") or []}
    params = {p["ParameterKey"]: p["ParameterValue"] for p in stack.get("Parameters") or []}
    return outputs, params, version_from_description(stack.get("Description"))


def _warn_conflicts(*, cli: dict, config: dict) -> None:
    """Print a warning per CLI arg that overrides a config.py value.

    The user asked for explicit visibility (not a hard reject): we still deploy
    with the CLI value — an occasional one-off override is legitimate — but the
    override is loud. A silent override is what caused the "wrong region" class
    of mistakes.
    """
    for key, cli_val in cli.items():
        if cli_val is None:
            continue
        cfg_val = config.get(key)
        if cfg_val is None or cli_val == cfg_val:
            continue
        print(f"⚠️  --{key} {cli_val} overrides config.py ({cfg_val}). Continuing.")


def _print_deploy_summary(
    *,
    dag_id: str,
    stage: str,
    config_file: Optional[Path],
    stack_name: str,
    namespace: str,
    region: str,
    profile: Optional[str],
    account: str,
    pipeline_stack: str,
) -> None:
    """Print the resolved deploy target before the first AWS write.

    Shown once per deploy so the operator sees, at a glance, exactly what will
    happen — including which config.py applied and which account the credentials
    reach (ADR #134). Consistent field ordering (dag → stage → config → stack →
    namespace → region → profile → account → pipeline stack) so tests can pin
    the exact format.
    """
    print("")
    print(_c("── Deploy target ──────────────────────────────────────────────────", BOLD))
    print(f"   dag:             {_c(dag_id, CYAN)}")
    print(f"   stage:           {_c(stage, CYAN)}")
    print(f"   config:          {_c(str(config_file) if config_file else 'none', CYAN)}")
    print(f"   platform stack:  {_c(stack_name, CYAN)}    ← reads CloudFormation outputs from here")
    print(f"   namespace:       {_c(namespace, CYAN)}")
    print(f"   region:          {_c(region, CYAN)}")
    print(f"   profile:         {_c(profile or '(default)', CYAN)}")
    print(f"   account:         {_c(account, CYAN)}")
    print(f"   pipeline stack:  {_c(pipeline_stack, CYAN)}")
    print(_c("───────────────────────────────────────────────────────────────────", BOLD))


def _explicit_region(cli_region: Optional[str], stage_config) -> Optional[str]:
    """Region named explicitly: --region > POLYRIS_REGION/AWS_REGION > config.py. None if nothing names one.

    When this is None the deploy uses the AWS profile's own region (``aws
    configure``), so a project without config.py deploys where its profile
    points rather than silently to us-east-1. us-east-1 stays the last resort.
    """
    return (cli_region or os.environ.get("POLYRIS_REGION") or os.environ.get("AWS_REGION")
            or stage_config.get("region"))


#: EventBridge Scheduler caps a schedule's name at 64 characters.
SCHEDULE_NAME_MAX_LEN = 64


def _check_name_lengths(dag: DAG, namespace: str, stage: str) -> None:
    """Exit before any AWS write when IAM role names or the pipeline's schedule name would be too long."""
    _ns_stage_total = len(namespace) + len(stage)
    if _ns_stage_total > NAMESPACE_STAGE_MAX_LEN:
        print(
            f"\n❌ Namespace+Stage too long — cannot deploy '{dag.dag_id}':\n"
            f"   namespace={namespace!r} ({len(namespace)} chars) + "
            f"stage={stage!r} ({len(stage)} chars) = {_ns_stage_total} chars (limit {NAMESPACE_STAGE_MAX_LEN}).\n"
            f"   IAM role names would exceed 64 chars with the polyris suffix. "
            f"Shorten namespace or stage before deploying."
        )
        sys.exit(1)

    # Only a time-triggered DAG has a schedule: {namespace}-{stage}-polyris-{dag_id}-schedule.
    if dag.schedule_expression:
        schedule_name = f"{namespace}-{stage}-polyris-{dag.dag_id}-schedule"
        if len(schedule_name) > SCHEDULE_NAME_MAX_LEN:
            _dag_id_budget = SCHEDULE_NAME_MAX_LEN - len(schedule_name) + len(dag.dag_id)
            print(
                f"\n❌ DAG ID too long for this namespace+stage — cannot deploy '{dag.dag_id}':\n"
                f"   '{schedule_name}' = {len(schedule_name)} chars "
                f"(EventBridge Scheduler limit {SCHEDULE_NAME_MAX_LEN}).\n"
                f"   With namespace={namespace!r} + stage={stage!r} ({_ns_stage_total} chars), "
                f"dag_id must be at most {_dag_id_budget} chars (currently {len(dag.dag_id)}).\n"
                f"   Shorten the dag_id before deploying."
            )
            sys.exit(1)


def _keep_existing_pipeline_stack(session: "boto3.Session", legacy: str, adopted: str) -> bool:
    """True when the pipeline already runs as ``legacy`` and ``adopted`` doesn't exist.

    Renaming would deploy a second copy next to it (both schedules firing)
    and make polyris-destroy target a stack that isn't there.
    """
    cfn = session.client("cloudformation")
    try:
        return describe_stack(cfn, legacy) is not None and describe_stack(cfn, adopted) is None
    except (ClientError, BotoCoreError) as e:
        print(f"\n❌ Could not check existing pipeline stacks: {e}")
        sys.exit(1)


def _platform_naming(platform: dict, *, namespace: str, stage: str, cli_stage: Optional[str]) -> Tuple[str, str]:
    """Namespace/stage for a project without config.py, taken from the discovered platform stack.

    POLYRIS_NAMESPACE and --stage / POLYRIS_STAGE still win when set.
    """
    params = parameters_of(platform)
    if not os.environ.get("POLYRIS_NAMESPACE") and params.get(PARAM_NAMESPACE):
        namespace = params[PARAM_NAMESPACE]
    if not (cli_stage or os.environ.get("POLYRIS_STAGE")) and params.get(PARAM_STAGE):
        stage = params[PARAM_STAGE]
    return namespace, stage


def _discover_platform_stack(session: "boto3.Session", region: str) -> Tuple[Optional[str], Optional[dict]]:
    """Find the platform stack by the tag polyris-up puts on it (ADR #131).

    Returns (name, describe_stacks entry), or (None, None).
    Used only when neither --stack nor config.py names one. Never guesses:
    several platform stacks in the region is an error that asks for --stack.
    Stacks deployed with ``sam deploy`` carry no tag and are not found here;
    they keep working through config.py's stack_name.
    """
    stacks: list = []
    try:
        stacks = all_stacks(session.client("cloudformation"))
        name = select_platform_stack(stacks, include_review=False)  # no outputs yet
    except AmbiguousPlatformStack as e:
        print(f"\n❌ Several Polyris platform stacks in {region}: {', '.join(e.names)}.")
        print("   Pick one with --stack <name>, or set stack_name in config.py.")
        sys.exit(1)
    except (ClientError, BotoCoreError) as e:
        print(f"\n❌ Could not list CloudFormation stacks to find the platform: {e}")
        sys.exit(1)
    if not name:
        return None, None
    print(f"Found platform stack {_c(name, CYAN)} (installed by polyris-up).")
    return name, next(s for s in stacks if s.get("StackName") == name)


def _fail_no_stack_name(stage: str) -> None:
    """Exit with a clear message when stack_name cannot be resolved.

    The user has stage=X but nothing tells polyris which platform stack to read
    outputs from. The error names the exact config.py field to add and the
    stack's name, <namespace>-<stage>. Also handles
    the case where config.py doesn't exist yet — the "add stack_name" hint
    is useless there, so we recommend polyris-init instead.
    """
    from polyris.config import _find_project_config

    has_config = _find_project_config() is not None

    print(f"\n❌ No platform stack resolved for stage '{stage}'.")
    print("   No platform stack installed by polyris-up was found in this region either.")
    print(f"   New install? Run {_c('polyris-up', CYAN)}. Wrong region? Pass --region.")
    print("")
    if has_config:
        print("   Add stack_name to your config.py:")
        print("")
        print("       ENVIRONMENTS = {")
        print(f"           \"{stage}\": {{")
        print("               \"stack_name\": \"<namespace>-<stage>\",   # the stack polyris-up created")
        print("               ...")
        print("           }")
        print("       }")
        print("")
        print("   Or pass --stack <namespace>-<stage> on the CLI.")
    else:
        print("   No config.py was found walking up from the current directory.")
        print("   Create one with:")
        print("")
        print("       polyris-init --project")
        print("")
        print("   then set stack_name in ENVIRONMENTS to the platform stack,")
        print("   <namespace>-<stage>. Or pass --stack <namespace>-<stage> to")
        print("   polyris-deploy directly.")
    sys.exit(1)


#: What the history of a run that polyris-destroy stopped says.
DESTROY_STOP_ERROR = "Polyris.Destroy"
DESTROY_STOP_CAUSE = "polyris-destroy stopped this run to delete its pipeline."


def destroy_stack(session, stack_name: str) -> None:
    """Delete a pipeline's stack, stopping its running runs until the stack is gone (ADR #137 §4).

    A run keeps its execution open until every task of it is final, and CloudFormation deletes the
    pipeline's state machine only once its executions have ended; until the state machine is
    deleting, its schedule can still start a run. The engine stops the tasks of each stopped run.
    Exits 1 when the deletion fails, or when the runs cannot be listed or stopped: before the
    delete, that changes nothing.
    """
    cfn = session.client("cloudformation")
    sfn = session.client("stepfunctions")
    seen: Set[str] = set()
    try:
        machines = stack_machines(cfn, stack_name)
    except (ClientError, BotoCoreError) as e:
        print(f"\n❌ Could not read the resources of {stack_name}: {e}")
        sys.exit(1)

    def stop_runs() -> None:
        for _, run in stop_running(sfn, machines, error=DESTROY_STOP_ERROR, cause=DESTROY_STOP_CAUSE, seen=seen):
            print(f"   Stopped run {_c(run['name'], CYAN)} "
                  f"(started {run['startDate'].astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC)")

    stop_narration = start_event_watcher(cfn, stack_name)
    try:
        delete_stack(cfn, stack_name=stack_name, while_deleting=stop_runs)
    except (ChangeSetError, ClientError, BotoCoreError) as e:
        print(f"\n❌ Could not delete {stack_name}: {e}")
        sys.exit(1)
    finally:
        stop_narration()
    if seen:
        print("   The engine stops the tasks of each stopped run at its next check of the run.")
    print(_c(f"✅ Stack deleted: {stack_name}", BOLD_GREEN))


def unregister_pipeline(session, pipeline: str, *, registry_table: Optional[str], subscriptions_table: Optional[str],
                        assets: Sequence[str]) -> bool:
    """Remove a destroyed pipeline from the console: its row in ``pipeline-registry``, by which the console lists
    it, and its subscriptions to the assets its schedule names (``asset-subscriptions``). A destroyed pipeline stayed
    listed until someone deleted its row by hand. Deleting a row that is gone already succeeds, so a second run of
    ``polyris-destroy`` finishes the job; returns False, after it says why, when a delete is refused."""
    ddb = session.client("dynamodb")
    try:
        if registry_table:
            ddb.delete_item(TableName=registry_table, Key={"pipeline_name": {"S": pipeline}})
        if subscriptions_table:
            for asset in assets:
                ddb.delete_item(TableName=subscriptions_table,
                                Key={"asset_name": {"S": asset}, "pipeline_name": {"S": pipeline}})
    except (ClientError, BotoCoreError) as e:
        print(f"\n❌ The stack is gone, but {pipeline} could not be removed from the console: {e}")
        print("   Grant dynamodb:DeleteItem on the pipeline-registry and asset-subscriptions tables "
              f"(docs/deployment/IAM_PERMISSIONS.md), then run {_c('polyris-destroy', CYAN)} again.")
        return False
    print(f"   Removed {_c(pipeline, CYAN)} from the console.")
    return True


# =============================================================================
# Main deploy function
# =============================================================================


def deploy_pipeline(
    dag: DAG,
    *,
    stage: Optional[str] = None,
    region: Optional[str] = None,
    dry_run: bool = False,
    destroy: bool = False,
    log_level: str = "ERROR",
    log_retention_days: int = 30,
    profile: Optional[str] = None,
    stack: Optional[str] = None,
):
    """Deploy a single DAG via CloudFormation.

    All arguments after ``dag`` are keyword-only.
    """

    # Validate the DAG before touching AWS — fail fast on structural errors, the
    # same check polyris-validate runs. Deploying an invalid DAG only fails later
    # (or ships a broken pipeline), so gate here. Skipped on destroy: we only
    # need dag_id to construct the stack name, not a valid pipeline definition.
    if not destroy:
        from polyris.validation import validate_asl_from_dag

        is_valid, validation_errors, validation_warnings = validate_asl_from_dag(dag, verbose=False)
        if not is_valid:
            print(f"\n❌ Validation failed for '{dag.dag_id}' — not deploying:")
            for err_msg in validation_errors:
                print(f"   - {err_msg}")
            print("   Fix the errors above (or run polyris-validate) and retry.")
            sys.exit(1)
        for warning in validation_warnings:
            print(f"⚠️  {dag.dag_id}: {warning}")

    # ── Resolve config ────────────────────────────────────────────────────
    # Priority per field: CLI arg > env var > config.py > default.
    # Pipeline naming (namespace / stage) is INDEPENDENT of the SAM stack's
    # own Namespace / Stage — config.py owns pipeline naming, the SAM stack
    # only provides ARNs / table names / bucket via CFN outputs.
    cli_region = region
    cli_profile = profile
    cli_stack = stack

    cli_stage = stage
    stage = stage or polyris_config.stage
    stage_config = polyris_config.for_stage(stage)

    profile = profile or stage_config.profile
    # None when nothing names a region; the AWS session below then falls back
    # to the profile's own region (see _explicit_region).
    explicit_region = _explicit_region(region, stage_config)
    namespace = stage_config.namespace

    stack_name_from_config = stage_config.stack_name
    # May still be None here: without --stack or config.py stack_name, the
    # platform stack is discovered by tag once the AWS session exists (ADR #131).
    sam_stack_name = cli_stack or stack_name_from_config

    # Without config.py, a pipeline on a platform installed by polyris-up
    # takes its namespace/stage from that platform (below) — discovered or
    # named with --stack — so two platforms in one account can't produce
    # colliding pipeline stack names. Stacks deployed with `sam deploy`
    # (untagged) keep the pre-ADR-131 naming, and so does any pipeline that
    # already exists under it.
    from polyris.config import _find_project_config

    config_file = _find_project_config()
    adopt_platform_naming = config_file is None

    # IAM name guards — skipped on destroy (stack deletion needs only dag_id for
    # the stack name; no IAM roles are created, so length checks are irrelevant).
    if not destroy and not adopt_platform_naming:
        _check_name_lengths(dag, namespace, stage)

    pipeline_stack = f"{namespace}-{stage}-polyris-{dag.dag_id}"

    _warn_conflicts(
        cli={
            "region": cli_region,
            "profile": cli_profile,
            "stack": cli_stack,
        },
        config={
            "region": stage_config.get("region"),
            "profile": stage_config.profile,
            "stack": stack_name_from_config,
        },
    )

    # ── AWS session + credentials check ──────────────────────────────────
    try:
        session = boto3.Session(profile_name=profile, region_name=explicit_region)
        region = session.region_name or "us-east-1"
        if not session.region_name:
            session = boto3.Session(profile_name=profile, region_name=region)
        caller_identity = session.client("sts").get_caller_identity()
    except ProfileNotFound as e:
        print(f"❌ AWS profile not found: {e}")
        print("   Check ~/.aws/config for available profiles.")
        sys.exit(1)
    except NoCredentialsError as e:
        print(f"❌ No AWS credentials found: {e}")
        if not profile:
            print("   Tip: try polyris-deploy --profile <your-profile>")
        sys.exit(1)
    except ClientError as e:
        print(f"❌ AWS credentials error: {e}")
        sys.exit(1)
    except BotoCoreError as e:
        print(f"❌ AWS error: {e}")
        sys.exit(1)

    platform = None
    if not sam_stack_name:
        sam_stack_name, platform = _discover_platform_stack(session, region)
        if not sam_stack_name:
            _fail_no_stack_name(stage)
    elif adopt_platform_naming:
        try:
            platform = describe_stack(session.client("cloudformation"), sam_stack_name)
        except (ClientError, BotoCoreError) as e:
            print(f"\n❌ Could not read platform stack {sam_stack_name}: {e}")
            sys.exit(1)
    if adopt_platform_naming and platform and is_platform_stack(platform):
        platform_stage = parameters_of(platform).get(PARAM_STAGE)
        if cli_stage and platform_stage and cli_stage != platform_stage:
            print(f"\n❌ --stage {cli_stage}, but platform {sam_stack_name} is stage {platform_stage}.")
            print("   Install that stage first (polyris-up --stage ...), or name its platform with --stack.")
            sys.exit(1)
        file_stage = os.environ.get("POLYRIS_STAGE")
        new_namespace, new_stage = _platform_naming(platform, namespace=namespace, stage=stage, cli_stage=cli_stage)
        if not cli_stage and not file_stage and new_stage:
            # No --stage and no config.py: the stage is the platform's, known only now, after the
            # pipeline file ran without POLYRIS_STAGE (config.use_stage). Say so.
            print(f"   stage {_c(new_stage, CYAN)} comes from the platform stack; the pipeline file ran "
                  f"without POLYRIS_STAGE. If it reads its stage, deploy with --stage {new_stage}.")
        adopted = f"{new_namespace}-{new_stage}-polyris-{dag.dag_id}"
        if adopted != pipeline_stack and _keep_existing_pipeline_stack(session, pipeline_stack, adopted):
            print(f"Keeping pipeline stack {_c(pipeline_stack, CYAN)}: it was deployed before polyris named "
                  f"pipelines after their platform.")
        else:
            namespace, stage, pipeline_stack = new_namespace, new_stage, adopted
    assert sam_stack_name  # narrow Optional for mypy after the exit above
    if not destroy and adopt_platform_naming:
        _check_name_lengths(dag, namespace, stage)

    _print_deploy_summary(
        dag_id=dag.dag_id,
        stage=stage,
        config_file=config_file,
        stack_name=sam_stack_name,
        namespace=namespace,
        region=region,
        profile=profile,
        account=caller_identity["Account"],
        pipeline_stack=pipeline_stack,
    )

    # Guard: verify we're deploying to the expected account
    expected_account = stage_config.get("account_id")
    if expected_account:
        actual_account = caller_identity["Account"]
        if actual_account != expected_account:
            print(f"❌ Account mismatch for stage '{stage}':")
            print(f"   Expected: {expected_account} (from config.py)")
            print(f"   Actual:   {actual_account} (from credentials)")
            print("   Check your --profile or AWS credentials.")
            sys.exit(1)

    # ── Read infra config from the SAM stack outputs ─────────────────────
    # Only ARNs, table names, and bucket are pulled from SAM — those must
    # match the real infra to work. The SAM stack's own Namespace / Stage
    # are cosmetic (they name SAM's own resources); pipeline naming lives
    # in config.py.
    print(f"\nReading platform stack outputs from {_c(sam_stack_name, CYAN)}...")
    outputs, platform_params, platform_version = _read_sam_stack(session, sam_stack_name)

    start_run_arn = outputs.get(OUTPUT_START_RUN)
    role_arn = outputs.get(OUTPUT_ORCHESTRATION_ROLE)
    registry_table = outputs.get(OUTPUT_REGISTRY_TABLE)
    tokens_table = outputs.get(OUTPUT_TOKENS_TABLE)
    asset_subscriptions_table = outputs.get(OUTPUT_ASSET_SUBSCRIPTIONS_TABLE)
    specs_table = outputs.get(OUTPUT_SPECS_TABLE)
    results_bucket = outputs.get(OUTPUT_RESULTS_BUCKET)
    console_url = outputs.get(OUTPUT_CONSOLE_URL)

    # A scheduled pipeline's schedule runs as the platform's schedule role, which 1.4 adds: this
    # check is what tells a 1.4 polyris-deploy against an older platform (ADR #142 §4).
    scheduled = bool(dag.schedule_expression)
    required = (OUTPUT_ORCHESTRATION_ROLE,) + (() if destroy else (
        (OUTPUT_SPECS_TABLE, OUTPUT_START_RUN) + ((OUTPUT_SCHEDULE_ROLE,) if scheduled else ())))
    missing = [k for k in required if not outputs.get(k)]
    if missing:
        print(f"❌ Platform stack '{sam_stack_name}' is missing required outputs.")
        print(f"   Missing outputs: {', '.join(missing)}")
        print(f"   The platform is older than this polyris ({__version__}). Ask whoever installs the platform "
              f"to run {_c(f'polyris-up {__version__}', CYAN)}.")
        sys.exit(1)
    assert role_arn  # narrowed by the check above

    stack_name = pipeline_stack

    # Destroy
    if destroy:
        print(f"\nDestroying stack: {_c(stack_name, CYAN)}")
        if not dry_run:
            destroy_stack(session, stack_name)
            assets = _flatten_asset_names(dag._asset_schedule) if dag.is_asset_triggered else []
            if not unregister_pipeline(session, dag.dag_id, registry_table=registry_table,
                                       subscriptions_table=asset_subscriptions_table, assets=assets):
                sys.exit(1)
        else:
            print(f"[dry-run] Would delete stack: {_c(stack_name, CYAN)}, stop its running runs, "
                  f"and remove {_c(dag.dag_id, CYAN)} from the console")
        return

    # An older platform does not fill a query's dates (ADR #144): refuse before any write.
    dated = query_date_rows(dag)
    if dated and not fills_query_dates(platform_version):
        print(f"\n❌ The Athena query of {', '.join(dated)} names a date of the run, which needs platform "
              f"{'.'.join(map(str, QUERY_DATES_FROM))} or newer. '{sam_stack_name}' is {platform_version}. "
              f"Ask whoever installs the platform to run {_c('polyris-up', CYAN)}.")
        sys.exit(1)

    # A task's role= of the platform's account outside /polyris-tasks/ (ADR #142 §6): the account is known now,
    # and so is the platform's own default task role.
    role_errors = same_account_role_errors(
        dag, account=caller_identity["Account"],
        default_task_role=default_task_role_name(platform_params.get(PARAM_NAMESPACE, ""),
                                                 platform_params.get(PARAM_STAGE, "")))
    if role_errors:
        for message in role_errors:
            print(f"\n❌ {message}")
        sys.exit(1)

    # Check that referenced AWS resources exist before committing to a deploy.
    # Runs in both normal and --dry-run paths (consistent with STS + CFN calls
    # already made above). Skipped for --destroy (no resources to verify).
    try:
        _rc = check_resource_references(dag, session, region)
    except ValueError as e:
        print(f"\n❌ Resource check configuration error: {e}")
        sys.exit(1)
    print_resource_check_result(_rc)
    if _rc.errors:
        sys.exit(1)
    try:
        _ro = check_resource_overrides(
            dag, session, region, failed_refs=_rc.failed_refs, region_warned=_rc.region_warned
        )
    except Exception as e:  # noqa: BLE001
        # Advisory-only: a code bug or unexpected AWS error in the override check
        # must never abort the deploy. Broad except is intentional — the check is
        # non-critical and all its AWS calls are already narrowed internally.
        print(f"\n  ⚠  Override check failed unexpectedly ({type(e).__name__}): {e}")
        traceback.print_exc()
    else:
        print_resource_override_result(_ro)

    # Generate template
    print(f"\nGenerating CloudFormation template for: {_c(dag.dag_id, CYAN)}")
    template = _generate_cfn_template(
        dag=dag,
        namespace=namespace,
        stage=stage,
        region=region,
        role_arn=role_arn,
        start_run_function_arn=start_run_arn or "",
        registry_table=registry_table or "",
        tokens_table=tokens_table or "",
        asset_subscriptions_table=asset_subscriptions_table or "",
        schedule_role_export=schedule_role_export(platform_params.get(PARAM_NAMESPACE, ""),
                                                  platform_params.get(PARAM_STAGE, "")),
        log_level=log_level,
        log_retention_days=log_retention_days,
    )

    # The definition as it is sent, with the platform's real names (ADR #137 §8).
    definition = template["Resources"]["PipelineStateMachine"]["Properties"]["DefinitionString"]
    definition_errors = limits.definition_errors(definition)
    if definition_errors:
        print(f"\n❌ {dag.dag_id}: {definition_errors[0]}")
        sys.exit(1)
    specs = build_spec_version(dag)

    # Write template to temp file
    template_path = Path(f"/tmp/polyris-{dag.dag_id}-{stage}.json")
    template_path.write_text(json.dumps(template, indent=2))
    print(f"  Template: {_c(str(template_path), CYAN)}")

    if dry_run:
        print(f"\n[dry-run] Would deploy stack: {_c(stack_name, CYAN)}")
        print(f"  Resources: {list(template['Resources'].keys())}")
        print(f"  DAG hash: {_c(generate_dag_hash(dag), CYAN)}")
        print(f"  Would write spec version: {_c(specs.spec_id, CYAN)} ({specs.task_count} task(s))")
        return

    # The specs first, read back and checked: only then the change set (ADR #137 §8).
    assert specs_table  # required above for every deploy that is not a destroy
    _write_specs(session, specs_table, specs)

    # Deploy via a CloudFormation change set — boto3 only, no `aws` CLI
    # (ADR #131). Templates over CloudFormation's inline limit go through the
    # results bucket, as `aws cloudformation deploy --s3-bucket` used to do.
    print(f"\nDeploying stack: {_c(stack_name, CYAN)}")
    cfn = session.client("cloudformation")
    template_body = json.dumps(template)
    source: dict = {"template_body": template_body}
    if len(template_body.encode()) > TEMPLATE_BODY_LIMIT:
        if not results_bucket:
            print(f"\n❌ Template is {len(template_body.encode())} bytes (inline limit {TEMPLATE_BODY_LIMIT}) "
                  "and the platform stack has no ResultsBucket output to upload it to.")
            sys.exit(1)
        # A key nobody can predict, and the change set's template checked against what was uploaded:
        # another writer of the prefix cannot have CloudFormation run a template of theirs with this
        # caller's rights (ADR #142 §8).
        digest = hashlib.sha256(template_body.encode()).hexdigest()[:16]
        key = f"cfn-pipeline-templates/{stack_name}-{digest}-{uuid.uuid4().hex}.json"
        session.client("s3").put_object(Bucket=results_bucket, Key=key, Body=template_body.encode())
        source = {"template_url": f"https://{results_bucket}.s3.{region}.amazonaws.com/{key}"}

    stop_narration = start_event_watcher(cfn, stack_name)
    try:
        # The stack holds no IAM resource, so it needs no capability. Its first update from a
        # pipeline deployed before 1.4 deletes the stack's own scheduler role, which needs none
        # either (ADR #142 §7, §11).
        change_set = create_change_set(cfn, stack_name=stack_name, capabilities=[], **source)
        if change_set is None:
            print("  No changes to deploy — the stack already matches this DAG.")
        else:
            if "template_url" in source:
                verify_change_set_template(cfn, stack_name=stack_name, change_set=change_set, uploaded=template_body)
            execute_change_set(cfn, stack_name=stack_name, change_set=change_set)
    except StackStillRunning as e:
        print(f"\n❌ The deploy is not finished. {e}")
        sys.exit(1)
    except (ChangeSetError, ClientError, BotoCoreError) as e:
        print(f"\n❌ CloudFormation deploy failed: {e}")
        denied = _pass_role_denied(cfn, stack_name, e)
        if "-scheduler-role" in denied:
            # The pipeline's own scheduler role from before 1.4: only the deploy permissions of 1.3, or the
            # infrastructure engineer's, may pass it back to its schedule (ADR #142 §7).
            print("   The rollback could not give the schedule back the pipeline's own scheduler role from before "
                  "1.4. The infrastructure engineer finishes it under the install permissions, since the deploy "
                  "policy does not grant cloudformation:ContinueUpdateRollback: "
                  f"{_c(f'aws cloudformation continue-update-rollback --stack-name {stack_name} --resources-to-skip PipelineSchedule', CYAN)}. "
                  "Then fix the first failure its events name, and deploy again (docs/operations/TROUBLESHOOTING.md).")
        elif denied:
            policy = outputs.get(OUTPUT_DEPLOY_POLICY)
            print(f"   The role that runs polyris-deploy may not pass the platform's roles. Attach the platform's "
                  f"deploy policy to it: {_c(policy, CYAN) if policy else 'polyris-up prints its name'}.")
        sys.exit(1)
    finally:
        stop_narration()

    # Explicitly (re-)enforce the schedule's enabled/disabled state.
    #
    # A CloudFormation change set only diffs the new template against what
    # CloudFormation tracked as the LAST-applied template — it does not
    # re-verify the live resource's actual configuration. So if someone
    # manually disables this schedule via the AWS Console (bypassing CFN), a
    # later `polyris-deploy` with no other template changes reports "No
    # changes to deploy" and leaves the manual change in place — a
    # `polyris-deploy` should bring the environment back to the DAG's
    # declared intent, not just whatever CloudFormation's changeset diff
    # happens to notice. This call runs unconditionally, so it also fixes
    # dag.is_paused_upon_creation having no effect on a fresh deploy (the
    # template's own State property, fixed above, only matters for a
    # from-scratch resource create — CloudFormation doesn't re-apply an
    # unchanged property on an update).
    if dag.schedule_expression:
        schedule_name = f"{stack_name}-schedule"
        scheduler_client = session.client("scheduler")
        desired_state: Literal["DISABLED", "ENABLED"] = "DISABLED" if dag.is_paused_upon_creation else "ENABLED"
        try:
            # EventBridge Scheduler's update_schedule is a full replace, not a
            # toggle — fetch the schedule CFN just deployed and resubmit it
            # unchanged apart from State, rather than re-deriving Target/
            # FlexibleTimeWindow independently here (which would risk a
            # second copy of that construction drifting from the template).
            current = scheduler_client.get_schedule(Name=schedule_name)
            if current.get("State") != desired_state:
                scheduler_client.update_schedule(
                    Name=schedule_name,
                    GroupName=current.get("GroupName", "default"),
                    ScheduleExpression=current["ScheduleExpression"],
                    FlexibleTimeWindow=current["FlexibleTimeWindow"],
                    Target=current["Target"],
                    State=desired_state,
                )
        except Exception as e:
            print(f"⚠️  Could not set schedule state for '{schedule_name}': {e}")

    # Get SFN ARN from stack outputs
    cfn = session.client("cloudformation")
    pipeline_cfn = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in pipeline_cfn.get("Outputs", [])}
    sfn_arn = outputs.get("StateMachineArn")

    # Register pipeline
    if sfn_arn and registry_table:
        # Stamp registered_at first — this is the only writer of that field.
        # The SFN's Register_Pipeline state no longer touches it, so a
        # registration failure (which still writes a _notify_warn_ record)
        # does not need to roll back this timestamp: CFN deploy already
        # succeeded, which is what "Deployed at" claims.
        _stamp_registered_at(session, registry_table, dag.dag_id)
        _register_pipeline(sfn_arn, dag.dag_id, region, profile=profile)

    print(f"\n{_c(f'✅ {dag.dag_id} deployed successfully!', BOLD_GREEN)}")
    if console_url:
        print("\n   Open the Polyris console to view and trigger your pipeline:")
        print(f"   {_c(f'→ {console_url}', CYAN)}")
    print(f"\n   Stack: {stack_name}")


# =============================================================================
# CLI entry point
# =============================================================================


def _load_dag_from_file(path: Path) -> list:
    """The DAG(s) a pipeline file defines, through the one loader every CLI uses (ADR #139).

    Imports pipeline file purely for DAG extraction.
    Pipeline files should not contain AWS calls at module level.
    A file that does not load, or that defines one dag_id twice, prints why and exits 1.
    """
    try:
        return load_pipeline(path).dags
    except PipelineLoadError as e:
        print(f"❌ Error loading pipeline: {e}")
        sys.exit(1)


def _discover_dags_in_dir(dir_path: Path, failed: "Optional[List[Path]]" = None) -> "List[Tuple[Path, DAG]]":
    """Find every DAG in every .py file directly inside dir_path (non-recursive).

    Only the folder's pipeline files are loaded (``loader.files_in``: dag.py, or a file that
    imports ``DAG``, ``dag`` or ``Pipeline`` from polyris), as ``polyris-validate --all`` does: a
    Glue script next to dag.py is never run, and the files left out are listed. A pipeline file with zero DAG objects contributes nothing
    and is silently skipped — that's expected, not an error.
    A file that fails to *load* (syntax error, import error, an accidental
    top-level AWS call raising, one dag_id twice) is reported and skipped, rather
    than aborting the whole batch — _load_dag_from_file calls sys.exit(1) on load
    failure, which is exactly right for the single-file CLI path but wrong here.
    It is added to ``failed`` when given, so the batch can count it as a failure:
    a skipped file leaves its stack as it was.
    """
    found: "List[Tuple[Path, DAG]]" = []
    files = files_in(dir_path)
    if files.others:
        print(f"  (not pipeline files, not run: {', '.join(p.name for p in files.others)})")
    for py_file in files.pipelines:
        try:
            dags = _load_dag_from_file(py_file)
        except SystemExit:
            print(f"  ⚠️  Skipping {py_file} (failed to load)")
            if failed is not None:
                failed.append(py_file)
            continue
        # A dag_id made by two files never gets here: _run_bulk refuses the run first
        found.extend((py_file, dag) for dag in dags)
    return found


BulkResult = Tuple[str, str, bool, Optional[str]]


def deploy_directory(
    dir_name: str,
    *,
    select: Optional[str],
    stage: Optional[str],
    region: Optional[str],
    dry_run: bool,
    destroy: bool,
    log_level: str,
    log_retention_days: int,
    profile: Optional[str],
    stack: Optional[str] = None,
) -> "List[BulkResult]":
    """Deploy or destroy every DAG in one directory, in this process; one result per DAG.

    ``_run_bulk`` runs it in the directory's own process (``polyris.folder_process``, command
    ``deploy``).

    Each DAG's deploy_pipeline() call is isolated with its own try/except, so one failure —
    a validation error, an AWS error, anything that would sys.exit(1) in the single-pipeline
    path — is recorded and the next DAG still runs.
    """
    action = "destroy" if destroy else "deploy"
    results: "List[BulkResult]" = []
    dir_path = Path(dir_name)
    if not dir_path.is_dir():
        print(f"❌ Not a directory: {dir_name}")
        results.append((dir_name, "-", False, "not a directory"))
        return results

    print(f"\n=== {dir_name} ===")
    unloadable: "List[Path]" = []
    dags = _discover_dags_in_dir(dir_path, unloadable)
    # A file that did not load is a failure of the batch, never a quiet skip: its stack
    # was neither deployed nor destroyed.
    results.extend((dir_name, f.name, False, "failed to load") for f in unloadable)

    if select:
        dags = [(f, d) for f, d in dags if d.dag_id == select]
        if not dags:
            print(f"  (no DAG '{select}' here — skipping)")
            return results

    if not dags:
        print("  (no DAGs found — skipping)")
        return results

    for py_file, dag in dags:
        print(f"  → {action}ing '{dag.dag_id}' (from {py_file.name})")
        try:
            deploy_pipeline(
                dag=dag,
                stage=stage,
                stack=stack,
                region=region,
                dry_run=dry_run,
                destroy=destroy,
                log_level=log_level,
                log_retention_days=log_retention_days,
                profile=profile,
            )
            results.append((dir_name, dag.dag_id, True, None))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
            if code == 0:
                results.append((dir_name, dag.dag_id, True, None))
            else:
                results.append((dir_name, dag.dag_id, False, f"exited with code {code}"))
        except Exception as e:  # pragma: no cover -- defensive: deploy_pipeline's own
            # error paths all go through sys.exit, this guards
            # against a future change that raises instead
            results.append((dir_name, dag.dag_id, False, str(e)))
    return results


def _check_dag_ids(target_dirs: "List[str]", select: Optional[str],
                   stage: Optional[str] = None) -> "Tuple[List[str], dict]":
    """The dag_ids (``select`` alone, when given) that two files across ``target_dirs`` make,
    and the directories whose dag_ids could not be read, with why.

    Each directory's files load in its own process, under ``stage``, without deploying. A file that does not
    load is reported by the deploy that follows; a directory whose process ended without
    answering is not deployed, since its dag_ids were not checked."""
    made: "List[Tuple[str, str]]" = []
    unchecked: "dict" = {}
    folders = [(d, [str(p) for p in files_in(d).pipelines]) for d in target_dirs if Path(d).is_dir()]
    folders = [(d, files) for d, files in folders if files]
    print(f"Checking the dag_ids of {len(folders)} folder(s)...")
    for dir_name, files in folders:
        answer = folder_process.run("collect", {"files": files, "stage": stage}, output="none")
        if answer.error is not None:
            unchecked[dir_name] = answer.error
            continue
        made += [(d["dag_id"], d["file_path"]) for d in answer.payload["infos"]
                 if select is None or d["dag_id"] == select]
    return duplicate_dag_ids(made), unchecked


def _run_bulk(
    target_dirs: "List[str]",
    *,
    select: Optional[str],
    stage: Optional[str],
    region: Optional[str],
    dry_run: bool,
    destroy: bool,
    log_level: str,
    log_retention_days: int,
    profile: Optional[str],
    stack: Optional[str] = None,
) -> None:
    """Deploy or destroy every DAG found across target_dirs (--all / --only).

    Each directory runs in its own Python process (``polyris.folder_process``), so nothing one
    folder imports reaches the next (ADR #139). First every directory's dag_ids are collected,
    each in its own process too: a dag_id that two files make stops the run before anything is
    deployed, since each DAG is one stack and one would replace the other. A summary prints at
    the end regardless of outcome; the process exits non-zero if anything failed, so this is
    safe to use as a CI/script gate.
    """
    options = dict(select=select, stage=stage, region=region, dry_run=dry_run, destroy=destroy,
                   log_level=log_level, log_retention_days=log_retention_days, profile=profile, stack=stack)
    results: "List[BulkResult]" = []
    target_dirs = sorted(set(target_dirs))  # --only a a: one directory, deployed once
    with folder_process.sigterm_stops_children():
        twice, unchecked = _check_dag_ids(target_dirs, select, stage)
        if twice:
            for message in twice:
                print(f"❌ {message}")
            print(f"\nNothing was {'destroyed' if destroy else 'deployed'}: give each DAG its own dag_id.")
            sys.exit(1)
        for dir_name in target_dirs:
            if not Path(dir_name).is_dir():
                results += deploy_directory(dir_name, **options)  # type: ignore[arg-type]  # options holds deploy_directory's own keywords
                continue
            if dir_name in unchecked:
                print(f"\n=== {dir_name} ===\n  ❌ its dag_ids could not be checked: {unchecked[dir_name]}")
                results.append((dir_name, "-", False, f"not deployed: its dag_ids could not be checked ({unchecked[dir_name]})"))
                continue
            answer = folder_process.run("deploy", {"dir_name": dir_name, **options})
            results += [tuple(r) for r in answer.payload] if answer.error is None else [(dir_name, "-", False, answer.error)]

    succeeded = [r for r in results if r[2]]
    failed = [r for r in results if not r[2]]

    print(f"\n=== Summary: {len(succeeded)} succeeded, {len(failed)} failed ===")
    for dir_name, dag_id, _, error in failed:
        print(f"  ❌ {dir_name}/{dag_id}: {error}")
    for dir_name, dag_id, _, _ in succeeded:
        print(f"  ✅ {dir_name}/{dag_id}")

    sys.exit(1 if failed else 0)


_DEPLOY_EXAMPLES = """
Examples:
  polyris-deploy                          # Deploy from current directory (uses DEFAULT_STAGE)
  polyris-deploy --stage prod             # Deploy to prod (config.py picks stack_name, region, profile)
  polyris-deploy --stack polyris-dev      # Read outputs from this platform stack
  polyris-deploy --dry-run                # Preview without deploying
  polyris-deploy --destroy                # Remove pipeline stack
  polyris-deploy --file my_dag.py         # Deploy specific file

  # Bulk (run from the parent directory containing pipeline subdirectories):
  polyris-deploy --all                        # Deploy every subdirectory
  polyris-deploy --only dir1 dir2             # Deploy just these subdirectories
  polyris-deploy --destroy --all              # Destroy every subdirectory
  polyris-deploy --only dir1 --select my-dag  # Bulk + pick one DAG per directory
"""

_DESTROY_EXAMPLES = """
Examples:
  polyris-destroy                         # Remove the pipeline of dag.py (uses DEFAULT_STAGE)
  polyris-destroy --stage prod            # Remove it from prod
  polyris-destroy --all                   # Remove the pipeline of every subdirectory
  polyris-destroy --dry-run               # Show what would be removed
"""


def main(force_destroy: bool = False) -> None:
    parser = argparse.ArgumentParser(
        description=("Remove a Polyris pipeline: its stack, its running runs and its entry in the console"
                     if force_destroy else "Deploy Polyris pipeline via CloudFormation"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_DESTROY_EXAMPLES if force_destroy else _DEPLOY_EXAMPLES,
    )
    parser.add_argument("--stage", help="Deployment stage (default: from config.py DEFAULT_STAGE); the pipeline file reads it as POLYRIS_STAGE")
    parser.add_argument(
        "--stack",
        help="The platform stack to read outputs from (default: from config.py ENVIRONMENTS[stage].stack_name)",
    )
    parser.add_argument("--region", help="AWS region (default: from config.py ENVIRONMENTS)")
    parser.add_argument("--file", default=None, help="Pipeline file (default: dag.py). Not used with --all/--only.")
    parser.add_argument("--dry-run", action="store_true", help="Preview without deploying")
    parser.add_argument("--destroy", action="store_true",
                        help=argparse.SUPPRESS if force_destroy else "Remove pipeline stack")
    parser.add_argument("--log-level", default="ERROR", choices=["ALL", "ERROR", "FATAL", "OFF"])
    parser.add_argument("--log-retention", type=int, default=30, help="Log retention in days")
    parser.add_argument(
        "--select", help="Select specific DAG by ID (for multi-DAG files); combinable with --all/--only"
    )
    parser.add_argument("--profile", help="AWS profile name (from ~/.aws/credentials)")

    bulk_group = parser.add_mutually_exclusive_group()
    bulk_group.add_argument(
        "--all",
        action="store_true",
        help="Bulk mode: deploy/destroy every folder in the current directory (hidden ones, caches and the source of polyris itself aside)",
    )
    bulk_group.add_argument(
        "--only", nargs="+", metavar="DIR", help="Bulk mode: deploy/destroy only the listed subdirectories"
    )

    colorize_parser(parser)
    args = parser.parse_args()
    destroy = args.destroy or force_destroy
    try:
        _dispatch(args, destroy)
    except ConfigError as e:
        print(f"❌ {e}")
        sys.exit(1)


def _dispatch(args: argparse.Namespace, destroy: bool) -> None:
    """Deploy or destroy what the arguments name: the listed directories, or one pipeline file."""

    # Before any pipeline file runs: a stage that config.py lacks has no roles either, so a file or a task that
    # names one was blamed for the stage.
    polyris_config.for_stage(args.stage or polyris_config.stage).check()

    if args.all or args.only:
        if args.file is not None:
            print("❌ --file is not used with --all/--only — each directory's .py files are discovered automatically")
            sys.exit(1)
        if args.only:
            target_dirs = args.only
        else:
            target_dirs = [str(p) for p in pipeline_folders(".")]
            for warning in out_of_reach_warnings("."):
                print(f"⚠️  {warning}")
        _run_bulk(
            target_dirs,
            select=args.select,
            stage=args.stage,
            stack=args.stack,
            region=args.region,
            dry_run=args.dry_run,
            destroy=destroy,
            log_level=args.log_level,
            log_retention_days=args.log_retention,
            profile=args.profile,
        )
        return

    # Find pipeline file
    pipeline_file = Path(args.file or "dag.py")
    if not pipeline_file.exists():
        print(f"❌ Pipeline file not found: {pipeline_file}")
        sys.exit(1)

    # Load DAGs, under the stage of the deploy (config.use_stage)
    use_stage(args.stage)
    print(f"Loading pipeline: {_c(str(pipeline_file), CYAN)}")
    dags = _load_dag_from_file(pipeline_file)

    if not dags:
        print("❌ No DAG found in pipeline file")
        sys.exit(1)

    # Select DAG
    if args.select:
        dags = [d for d in dags if d.dag_id == args.select]
        if not dags:
            print(f"❌ DAG '{args.select}' not found")
            sys.exit(1)

    if len(dags) > 1 and not args.select:
        print(f"Found {len(dags)} DAGs: {[d.dag_id for d in dags]}")
        print("Destroying all..." if destroy else "Deploying all...")

    # Deploy each DAG
    for dag in dags:
        deploy_pipeline(
            dag=dag,
            stage=args.stage,
            stack=args.stack,
            region=args.region,
            dry_run=args.dry_run,
            destroy=destroy,
            log_level=args.log_level,
            log_retention_days=args.log_retention,
            profile=args.profile,
        )


def main_destroy() -> None:
    """Entry point for `polyris-destroy` — identical to `polyris-deploy --destroy`."""
    main(force_destroy=True)


if __name__ == "__main__":
    main()
