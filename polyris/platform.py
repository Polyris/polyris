"""Platform release contract and the pure logic behind ``polyris-up`` / ``polyris-down`` (ADR #131).

Two producers and one consumer share the names in this module:

- ``scripts/build_platform_release.py`` (CI) builds the release archive:
  ``manifest.json``, a JSON template, one zip per Lambda, the Step Functions
  definitions and the prebuilt UI;
- ``polyris/up.py`` (``polyris-up``) downloads that archive, uploads it to the
  user's artifacts bucket, rewrites the template to point at the uploads and
  deploys it.

Everything here is pure (no AWS calls), so it sits under the coverage floor.
"""
from __future__ import annotations

import copy
import fnmatch
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ── Release archive contract ─────────────────────────────────────────────────

RELEASE_REPO = "Polyris/polyris"
MANIFEST_NAME = "manifest.json"
# Bump when the archive layout changes in a way an older polyris-up can't read.
MANIFEST_FORMAT = 1


def release_asset_name(version: str) -> str:
    """File name of the platform archive attached to the GitHub Release of ``v{version}``."""
    return f"polyris-platform-v{version}.zip"


def release_asset_url(version: str) -> str:
    """Download URL of the platform archive for ``version`` (no leading ``v``)."""
    return f"https://github.com/{RELEASE_REPO}/releases/download/v{version}/{release_asset_name(version)}"


# ── Stack identity ───────────────────────────────────────────────────────────

# Stack-level tag that marks a platform stack. The value is constant on
# purpose: stack tags propagate to every taggable resource, so a per-version
# value would touch every resource on every upgrade. The version lives in the
# stack Description instead (see DESCRIPTION_PREFIX).
PLATFORM_TAG_KEY = "polyris:platform"
PLATFORM_TAG_VALUE = "true"
DESCRIPTION_PREFIX = "Polyris platform v"

CAPABILITIES = ("CAPABILITY_IAM", "CAPABILITY_NAMED_IAM", "CAPABILITY_AUTO_EXPAND")

# Template parameter names polyris-up reads or sets. Pinned against
# sam/template.yaml by tests/sdk/test_platform.py.
PARAM_NAMESPACE = "Namespace"
PARAM_STAGE = "Stage"
PARAM_ENABLE_COGNITO = "EnableCognitoAuth"
PARAM_ADMIN_EMAIL = "AdminEmail"
PARAM_ARTIFACTS_BUCKET = "ArtifactsBucket"
PARAM_UI_PREFIX = "UiArtifactsPrefix"

# Template outputs polyris-up / polyris-init read.
OUTPUT_CONSOLE_URL = "ConsoleUiUrl"
# ARN of the built-in test Step Function (succeeds after ~1 s); the target of
# `polyris-init <name> --hello`.
OUTPUT_TEST_SFN_ARN = "TestQuickSfnArn"
# The tables polyris-up and polyris-down read, and the output that 1.3 adds with its engine.
OUTPUT_TOKENS_TABLE = "PipelineTokensTable"
OUTPUT_REGISTRY_TABLE = "PipelineRegistryTable"
OUTPUT_SPECS_TABLE = "PipelineSpecsTable"
OUTPUT_START_RUN = "StartRunFunctionArn"
# The table of the push consumers' subscriptions and the bucket of the tasks' results, which polyris-deploy reads.
OUTPUT_ASSET_SUBSCRIPTIONS_TABLE = "AssetSubscriptionsTable"
OUTPUT_RESULTS_BUCKET = "ResultsBucket"
#: The role every pipeline's state machine runs as; a role a task names in ``role=`` trusts it.
OUTPUT_ORCHESTRATION_ROLE = "OrchestrationRoleArn"
# The role every scheduled pipeline's schedule starts its state machine with, which 1.4 adds; a pipeline
# stack imports its export (``schedule_role_export``), so the platform cannot drop it while one does (ADR #142 §4).
OUTPUT_SCHEDULE_ROLE = "PipelineScheduleRoleArn"
# The managed policy the role that runs polyris-deploy holds (ADR #142 §2).
OUTPUT_DEPLOY_POLICY = "PipelineDeployPolicyArn"


#: The names the platform exports under its prefix (``platform_prefix``). A pipeline's stack exports its state
#: machine's ARN as ``{namespace}-{stage}-polyris-{dag_id}-arn``, so no dag_id may make one of them.
PLATFORM_EXPORTS: Tuple[str, ...] = (
    "task-read-policy", "task-write-policy", "console-api-url", "schedule-role-arn", "orchestration-role-arn",
    "pipeline-registry-table", "start-run-function-arn", "pipeline-specs-table", "pipeline-tokens-table",
    "asset-subscriptions-table", "results-bucket", "cognito-pool-id", "cognito-client-id", "test-quick-arn",
    "test-failure-arn", "console-url", "console-ui-bucket", "console-distribution-id")


def schedule_role_export(namespace: str, stage: str) -> str:
    """The name under which the platform ``{namespace}-{stage}`` exports its schedule role's ARN."""
    return f"{platform_prefix(namespace, stage)}schedule-role-arn"

# ── The platform's own state machines and functions ─────────────────────────


@dataclass(frozen=True)
class PlatformNames:
    """The end of the name of each of the platform's state machines and Lambda functions, after
    the platform's prefix (``platform_prefix``).

    One source for every place that names them: the template names its resources so, and every
    deny list of a role or policy that a pipeline or its author holds names them so
    (``tests/sdk/test_platform_names.py`` walks the template to both).
    """

    #: ``run_task``: one attempt of a task's work (ADR #137 §1).
    run_task: str = "dep-run-task-helper"
    #: ``bulk_backfill``: starts a range of runs.
    bulk_backfill: str = "bulk-backfill"
    #: The three test state machines, a demo pipeline's tasks (``polyris-init --hello``).
    test_machines: Tuple[str, ...] = ("test-quick", "test-success", "test-failure")
    #: The functions a pipeline's state machine invokes: they stay invocable by the roles a pipeline holds.
    pipeline_functions: Tuple[str, ...] = ("start-run", "notify")
    #: The functions only the platform invokes: every role a pipeline holds is denied them.
    internal_functions: Tuple[str, ...] = (
        "console-api", "reconcile", "asset-fanout", "sweeper", "ui-bootstrap", "bucket-cleanup")

    @property
    def engine_machines(self) -> Tuple[str, ...]:
        """The engine's state machines, which no pipeline may start, stop or redrive."""
        return (self.run_task, self.bulk_backfill)

    @property
    def state_machines(self) -> Tuple[str, ...]:
        """Every state machine of the platform."""
        return self.engine_machines + self.test_machines

    @property
    def functions(self) -> Tuple[str, ...]:
        """Every Lambda function of the platform."""
        return self.pipeline_functions + self.internal_functions


PLATFORM_NAMES = PlatformNames()


def platform_machine(machine_name: str) -> Optional[str]:
    """The platform state machine whose name ``machine_name`` ends like, of any namespace, or None.

    Every role and policy that a pipeline or its author holds denies the platform's machines by the end
    of their names (``*-polyris-{name}``), so a name that ends so is a platform machine's to all of them.
    """
    return next((machine for machine in PLATFORM_NAMES.state_machines
                 if machine_name.endswith(f"-polyris-{machine}")), None)


def reserved_machine(dag_id: str) -> Optional[str]:
    """The platform state machine whose name a pipeline named ``dag_id`` would end in, or None.

    A pipeline's state machine is ``{namespace}-{stage}-polyris-{dag_id}``; such a pipeline could be
    neither deployed nor scheduled (``platform_machine``).
    """
    return platform_machine(f"-polyris-{dag_id}")


def reserved_export(dag_id: str) -> Optional[str]:
    """The platform export that the stack of a pipeline named ``dag_id`` would export under too, or None.

    A pipeline of the platform's namespace and stage would make CloudFormation refuse the platform's own
    export (``PLATFORM_EXPORTS``), or the pipeline's, whichever comes second.
    """
    return next((export for export in PLATFORM_EXPORTS if export == f"{dag_id}-arn"), None)


def reserved_dag_id(dag_id: str) -> Optional[str]:
    """What of the platform a pipeline named ``dag_id`` would take the name of, or None."""
    machine = reserved_machine(dag_id)
    if machine:
        return f"the platform's state machine {machine} (<namespace>-<stage>-polyris-{machine})"
    export = reserved_export(dag_id)
    return f"the platform's export <namespace>-<stage>-polyris-{export}" if export else None


# ── The roles a task may run as (ADR #142 §6) ───────────────────────────────────────

#: The IAM path of the roles of the platform's account that a task's ``role=`` may name. Only whoever creates
#: IAM roles can give a role a path, so an author reaches no role that nobody made for pipelines.
TASK_ROLE_PATH = "/polyris-tasks/"
#: The end of the name of the platform's default task role, which runs a task whose ``role=`` is ``"same"``.
DEFAULT_TASK_ROLE = "default-task-role"


def default_task_role_name(namespace: str, stage: str) -> str:
    """The name of the default task role of the platform ``{namespace}-{stage}``."""
    return f"{platform_prefix(namespace, stage)}{DEFAULT_TASK_ROLE}"


def refused_task_role(role: Optional[str], *, account: str, default_task_role: Optional[str] = None) -> bool:
    """Whether a task's ``role=`` names a role of the platform's ``account`` that polyris may not use (ADR #142 §6).

    A role of another account, a role under ``TASK_ROLE_PATH`` and the platform's default task role
    (``default_task_role``, its name) pass; so does anything that is no IAM ARN (``"same"``). With
    ``default_task_role`` None, the platform is unknown (``polyris-validate``), and the default task
    role of any platform passes; ``polyris-deploy`` knows it and checks again.
    """
    parts = (role or "").split(":", 5)
    if len(parts) != 6 or parts[0] != "arn" or parts[2] != "iam" or parts[4] != account:
        return False
    resource = parts[5]
    if resource.startswith("role" + TASK_ROLE_PATH):
        return False
    if default_task_role is None:
        return re.fullmatch(rf"role/[^/]+-polyris-{DEFAULT_TASK_ROLE}", resource) is None
    return resource != f"role/{default_task_role}"


def task_role_refusal(task_id: str, role: str) -> str:
    """Why ``refused_task_role`` refused a task's role, and what to do about it."""
    parts = role.split(":", 5)
    partition, account, name = parts[1], parts[4], parts[5].rsplit("/", 1)[-1]
    return (f"Task '{task_id}': role {role} is in the platform's account, and polyris may use only roles of this "
            f"account under the path {TASK_ROLE_PATH}. Ask your platform admin to create the role under that path "
            f"(docs: Give a task a role of its own) and use its ARN, e.g. "
            f"arn:{partition}:iam::{account}:role{TASK_ROLE_PATH}{name}. Roles in other accounts work as before.")

# AWS caps IAM role names at 64 characters. The longest role in the template
# is "{Namespace}-{Stage}-polyris-sweeper-schedule-role" (31 fixed
# characters), so Namespace + Stage may use at most 33. Every other named
# resource (functions, buckets, state machines) fits within that. (Until 1.3
# the query-subscriptions role made it 30.)
NAMESPACE_STAGE_MAX_LEN = 33

# S3 bucket names allow lowercase letters, digits and hyphens here; both parts
# end up inside "{Namespace}-{Stage}-polyris-*" bucket names.
_NAME_PART_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
# The stack name "{Namespace}-{Stage}" must start with a letter (CloudFormation).
_NAMESPACE_START_RE = re.compile(r"^[a-z]")


def default_stack_name(namespace: str, stage: str) -> str:
    """Name of a new platform stack."""
    return f"{namespace}-{stage}"


def platform_bucket_names(namespace: str, stage: str) -> Tuple[str, str]:
    """Globally unique bucket names the template creates (results, console UI)."""
    prefix = f"{namespace}-{stage}-polyris"
    return f"{prefix}-results", f"{prefix}-console-ui"


def artifacts_bucket_name(account_id: str, region: str) -> str:
    """Per-account, per-region bucket polyris-up uploads release artifacts to."""
    return f"polyris-artifacts-{account_id}-{region}"


def version_from_description(description: Optional[str]) -> Optional[str]:
    """The platform version recorded in a stack Description, or None."""
    if not description or not description.startswith(DESCRIPTION_PREFIX):
        return None
    rest = description[len(DESCRIPTION_PREFIX):]
    return rest.split()[0] if rest.split() else None


def validate_namespace_stage(namespace: str, stage: str) -> List[str]:
    """Return every problem with a Namespace/Stage pair (empty list = valid)."""
    errors: List[str] = []
    for label, value in (("Namespace", namespace), ("Stage", stage)):
        if not _NAME_PART_RE.match(value or ""):
            errors.append(
                f"{label} {value!r} must use only lowercase letters, digits and hyphens, "
                f"and start and end with a letter or digit (it becomes part of S3 bucket names)."
            )
    if namespace and _NAME_PART_RE.match(namespace) and not _NAMESPACE_START_RE.match(namespace):
        errors.append(f"Namespace {namespace!r} must start with a letter (it starts the stack name).")
    total = len(namespace or "") + len(stage or "")
    if total > NAMESPACE_STAGE_MAX_LEN:
        errors.append(
            f"Namespace + Stage is {total} characters; the limit is {NAMESPACE_STAGE_MAX_LEN} "
            f"(IAM role names would exceed 64 characters)."
        )
    return errors


class AmbiguousPlatformStack(Exception):
    """More than one platform stack in the region and none was named."""

    def __init__(self, names: List[str]):
        super().__init__(", ".join(names))
        self.names = names


def is_platform_stack(stack: Mapping[str, Any]) -> bool:
    """True when a describe_stacks entry carries the platform tag."""
    return any(
        t.get("Key") == PLATFORM_TAG_KEY and t.get("Value") == PLATFORM_TAG_VALUE
        for t in stack.get("Tags") or []
    )


def is_platform_shaped(stack: Mapping[str, Any]) -> bool:
    """True for a Polyris platform stack of any origin: tagged by polyris-up, or deployed
    from source with `sam deploy` (recognised by the platform's own parameters).

    Guards every command that changes or deletes a stack it was pointed at by
    name, so `--stack my-app` can't adopt or delete an unrelated stack.
    """
    if is_platform_stack(stack):
        return True
    params = {p.get("ParameterKey") for p in stack.get("Parameters") or []}
    return {PARAM_NAMESPACE, PARAM_STAGE, PARAM_ENABLE_COGNITO} <= params


# Stacks that exist but are no usable platform: a failed first create, or a
# delete that is running or failed. Discovery skips them unless asked.
DEAD_STACK_STATUSES = frozenset({
    "ROLLBACK_COMPLETE", "ROLLBACK_FAILED", "ROLLBACK_IN_PROGRESS",
    "DELETE_IN_PROGRESS", "DELETE_FAILED", "DELETE_COMPLETE", "CREATE_FAILED",
})
# A stack whose first change set never ran: it has no resources or outputs yet.
REVIEW_STATUS = "REVIEW_IN_PROGRESS"


def select_platform_stack(
    stacks: Iterable[Mapping[str, Any]], *, include_dead: bool = False, include_review: bool = True,
) -> Optional[str]:
    """Pick the single platform stack from describe_stacks entries.

    Returns None when there is none. Never guesses: two or more raise
    AmbiguousPlatformStack, and the caller asks for an explicit name.
    Dead stacks (failed create, deleting) are skipped unless ``include_dead``
    — so a failed `acme-prod` doesn't make every command for `acme-dev`
    ambiguous; ``include_review=False`` also skips stacks with no resources yet.
    """
    def wanted(stack: Mapping[str, Any]) -> bool:
        status = stack.get("StackStatus", "")
        if status in DEAD_STACK_STATUSES and not include_dead:
            return False
        return include_review or status != REVIEW_STATUS

    names = sorted(s["StackName"] for s in stacks if is_platform_stack(s) and wanted(s))
    if len(names) > 1:
        raise AmbiguousPlatformStack(names)
    return names[0] if names else None


# ── Manifest ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Manifest:
    """``manifest.json`` at the root of the platform archive.

    ``functions`` maps a template logical id (an ``AWS::Serverless::Function``)
    to the zip of its built code; ``state_machines`` maps a logical id (an
    ``AWS::Serverless::StateMachine``) to its definition file. Paths are
    relative to the archive root.
    """

    version: str
    template: str
    ui: str
    functions: Dict[str, str] = field(default_factory=dict)
    state_machines: Dict[str, str] = field(default_factory=dict)
    format: int = MANIFEST_FORMAT

    def to_dict(self) -> Dict[str, Any]:
        return {
            "format": self.format,
            "version": self.version,
            "template": self.template,
            "ui": self.ui,
            "functions": dict(sorted(self.functions.items())),
            "state_machines": dict(sorted(self.state_machines.items())),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Manifest":
        """Validate deserialized JSON (Principle #37) and build a Manifest."""
        if not isinstance(data, dict):
            raise ValueError(f"manifest.json must be an object, got {type(data).__name__}")
        fmt = data.get("format")
        if fmt != MANIFEST_FORMAT:
            raise ValueError(
                f"Release archive format {fmt!r} is not supported by this polyris "
                f"(expected {MANIFEST_FORMAT}). Install the polyris version that matches the release."
            )
        for key in ("version", "template", "ui"):
            if not isinstance(data.get(key), str) or not data[key]:
                raise ValueError(f"manifest.json: '{key}' must be a non-empty string")
        maps: Dict[str, Dict[str, str]] = {}
        for key in ("functions", "state_machines"):
            value = data.get(key)
            if not isinstance(value, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items()
            ):
                raise ValueError(f"manifest.json: '{key}' must map logical ids to file paths")
            maps[key] = dict(value)
        return cls(
            version=data["version"],
            template=data["template"],
            ui=data["ui"],
            functions=maps["functions"],
            state_machines=maps["state_machines"],
        )


# ── S3 keys ──────────────────────────────────────────────────────────────────


def artifact_key(version: str, kind: str, digest: str, name: str) -> str:
    """S3 key for one uploaded artifact.

    The content digest is part of the key: CloudFormation only updates a
    Lambda's code when its S3 key changes, so an unchanged key would leave a
    rebuilt function running its old code.
    """
    return f"v{version}/{kind}/{digest[:16]}/{name}"


def ui_prefix(version: str, digest: str) -> str:
    """Key prefix for the uploaded UI (passed as the UiArtifactsPrefix parameter)."""
    return f"v{version}/ui-{digest[:16]}"


# ── Template rewrite ─────────────────────────────────────────────────────────


# SAM properties that may point at a local file or directory.
LOCAL_PATH_PROPERTIES = ("CodeUri", "ContentUri", "DefinitionUri")


def rewrite_template(
    template: Mapping[str, Any],
    *,
    bucket: str,
    function_keys: Mapping[str, str],
    state_machine_keys: Mapping[str, str],
    version: str,
) -> Dict[str, Any]:
    """Point every Lambda ``CodeUri`` and state machine ``DefinitionUri`` at S3.

    This is what ``aws cloudformation package`` does, keyed by logical id.
    Also stamps the version into the stack Description. Raises ValueError if
    a key names a missing resource, or if any local path is left unmapped —
    deploying a template with a local path fails late and obscurely.
    """
    out = copy.deepcopy(dict(template))
    resources = out.get("Resources") or {}
    for prop, resource_type, keys in (
        ("CodeUri", "AWS::Serverless::Function", function_keys),
        ("DefinitionUri", "AWS::Serverless::StateMachine", state_machine_keys),
    ):
        for logical_id, key in keys.items():
            resource = resources.get(logical_id)
            if not resource or resource.get("Type") != resource_type:
                raise ValueError(f"Template has no {resource_type} named {logical_id!r}")
            resource.setdefault("Properties", {})[prop] = {"Bucket": bucket, "Key": key}
    unmapped = sorted(
        f"{lid}.{prop}" for lid, res in resources.items()
        if str(res.get("Type", "")).startswith("AWS::Serverless::")
        for prop in LOCAL_PATH_PROPERTIES
        if isinstance((res.get("Properties") or {}).get(prop), str)
        and not res["Properties"][prop].startswith("s3://")
    )
    if unmapped:
        raise ValueError(
            f"No artifact for local path(s): {', '.join(unmapped)}. The release archive packages only "
            f"AWS::Serverless::Function code and AWS::Serverless::StateMachine definitions; "
            f"extend scripts/build_platform_release.py and this function for a new kind."
        )
    out["Description"] = f"{DESCRIPTION_PREFIX}{version}"
    return out


# ── Parameters ───────────────────────────────────────────────────────────────


# Parameters --param may not set. Namespace/Stage name every resource (changing
# them on an existing stack replaces all of it) and are validated through
# --namespace/--stage; the artifact locations belong to polyris-up itself.
RESERVED_PARAMS = frozenset({PARAM_NAMESPACE, PARAM_STAGE, PARAM_ARTIFACTS_BUCKET, PARAM_UI_PREFIX})


def parse_param_overrides(items: Iterable[str]) -> Dict[str, str]:
    """Parse repeated ``--param Key=Value`` flags."""
    result: Dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"--param expects Key=Value, got {item!r}")
        if key.strip() in RESERVED_PARAMS:
            raise ValueError(f"--param can't set {key.strip()}: use --namespace / --stage for a new install; "
                             f"the others are managed by polyris-up")
        result[key.strip()] = value
    return result


def resolve_parameters(
    *,
    template_params: Iterable[str],
    existing: Optional[Mapping[str, str]],
    values: Mapping[str, str],
) -> List[Dict[str, Any]]:
    """Build CloudFormation ``Parameters`` for create or update.

    - ``values`` are what this run sets explicitly (flags, prompts, artifact
      locations). Every key must be a template parameter.
    - On update (``existing`` is the current stack's parameters), every other
      parameter the stack already has keeps its value (``UsePreviousValue``),
      so the stack itself is the only record of the user's choices.
    - Parameters new in this template version and not set are left out, so
      they take their template default.
    """
    known = set(template_params)
    unknown = sorted(set(values) - known)
    if unknown:
        raise ValueError(f"Unknown template parameter(s): {', '.join(unknown)}")
    params: List[Dict[str, Any]] = [
        {"ParameterKey": k, "ParameterValue": v} for k, v in sorted(values.items())
    ]
    for key in sorted(set(existing or {}) & known - set(values)):
        params.append({"ParameterKey": key, "UsePreviousValue": True})
    return params


# ── Change-set guards ────────────────────────────────────────────────────────

# Resources whose replacement or removal destroys user data or access. A
# change set that touches one of these needs explicit confirmation. The admin
# user is here because changing AdminEmail replaces (deletes) the previous one.
DATA_RESOURCE_TYPES = frozenset({
    "AWS::DynamoDB::Table", "AWS::S3::Bucket", "AWS::Cognito::UserPool", "AWS::Cognito::UserPoolUser",
})


def replaced_data_resources(change_set: Mapping[str, Any]) -> List[str]:
    """Data-holding resources a change set would replace or remove, as display strings."""
    risky = []
    for change in change_set.get("Changes", []):
        rc = change.get("ResourceChange", {})
        if rc.get("ResourceType") not in DATA_RESOURCE_TYPES:
            continue
        if rc.get("Action") == "Remove" or rc.get("Replacement") in ("True", "Conditional"):
            risky.append(f"{rc.get('LogicalResourceId')} ({rc.get('ResourceType')}, {rc.get('Action')})")
    return risky


def platform_tags(existing: Optional[Mapping[str, Any]]) -> List[Dict[str, str]]:
    """The stack's current tags with the platform tag set (a change set replaces all stack tags)."""
    tags = [dict(t) for t in (existing or {}).get("Tags", []) if t.get("Key") != PLATFORM_TAG_KEY]
    tags.append({"Key": PLATFORM_TAG_KEY, "Value": PLATFORM_TAG_VALUE})
    return tags


def parameters_of(stack: Mapping[str, Any]) -> Dict[str, str]:
    """A describe_stacks entry's parameters as {key: value}."""
    return {p["ParameterKey"]: p.get("ParameterValue", "") for p in stack.get("Parameters") or []}


# ── Versions ─────────────────────────────────────────────────────────────────

# A release, and the pre-release it may be (PEP 440): 1.3.0a1 < 1.3.0b1 < 1.3.0rc1 < 1.3.0.
_VERSION_RE = re.compile(r"(\d+(?:\.\d+)*)(?:(a|b|rc)(\d+))?")
_PRE_RELEASE = {"a": 0, "b": 1, "rc": 2}
_FINAL = (3, 0)


def parse_version(version: Optional[str]) -> Optional[Tuple[Tuple[int, ...], Tuple[int, int]]]:
    """A key that orders versions as PEP 440 does: the release, then the pre-release it is.

    '1.2.0' → ((1, 2, 0), (3, 0)); '1.3.0rc1' → ((1, 3, 0), (2, 1)), which sorts
    before '1.3.0'. None for anything else (e.g. '0.0.0-dev').
    """
    match = _VERSION_RE.fullmatch(version or "")
    if not match:
        return None
    release = tuple(int(part) for part in match.group(1).split("."))
    return release, ((_PRE_RELEASE[match.group(2)], int(match.group(3))) if match.group(2) else _FINAL)


def release_series(version: Optional[str]) -> Optional[Tuple[int, int]]:
    """'1.3.0' and '1.3.0rc1' → (1, 3): the minor release a version belongs to. None when unknown."""
    parsed = parse_version(version)
    if parsed is None:
        return None
    major, minor = (parsed[0] + (0,))[:2]
    return major, minor


def is_downgrade(deployed: Optional[str], installing: str) -> bool:
    """True when ``installing`` is an older release than ``deployed``. Unknown versions never block."""
    old, new = parse_version(deployed), parse_version(installing)
    return old is not None and new is not None and new < old


#: The oldest release this polyris-up updates: a platform on 1.2 upgrades to 1.3 first (ADR #137, *Migration and upgrade*), and a release
#: below it is not installed. A stack deployed with ``sam deploy`` names no version; the output 1.3 adds tells.
UPGRADES_FROM = (1, 3)
#: The release no platform goes back below once it runs it (ADR #142 §4): its pipelines schedule with the platform's
#: schedule role, which an older release does not have. CloudFormation's lock on the role's export, which every
#: scheduled pipeline imports, holds the same line for an older polyris-up.
NO_ROLLBACK_BELOW = (1, 4)


def upgrades(version: Optional[str], outputs: Iterable[str]) -> bool:
    """Whether a platform (its stack's version and outputs) or a release (its manifest's version and its
    template's outputs) is one this polyris-up updates or installs: 1.3 or newer (``UPGRADES_FROM``)."""
    series = release_series(version)
    return series >= UPGRADES_FROM if series is not None else OUTPUT_START_RUN in set(outputs)


def rolls_back_below_floor(deployed: Optional[str], installing: str) -> bool:
    """Whether installing ``installing`` would take a platform that runs 1.4 or newer below 1.4. No flag allows
    it (``NO_ROLLBACK_BELOW``). Unknown versions never block."""
    old, new = release_series(deployed), release_series(installing)
    return old is not None and new is not None and old >= NO_ROLLBACK_BELOW > new


def platform_prefix(namespace: str, stage: str) -> str:
    """What the names of a platform's state machines and of its pipelines' stacks start with."""
    return f"{namespace}-{stage}-polyris-"


def outputs_of(stack: Mapping[str, Any]) -> Dict[str, str]:
    """A describe_stacks entry's outputs as {key: value}."""
    return {o["OutputKey"]: o.get("OutputValue", "") for o in stack.get("Outputs") or []}


#: What no new platform stack's name may contain: every grant of the deploy policy on pipeline stacks is on
#: ``*-polyris-*``, which would then cover the platform's own stack (ADR #142 §8). The deploy policy also
#: denies its own platform's stack by its id, which covers a platform named so before 1.4.
PIPELINE_INFIX = "-polyris-"


def new_platform_name_errors(stack_name: str) -> List[str]:
    """Every problem with the name of a new platform stack (empty list = valid)."""
    if PIPELINE_INFIX in stack_name:
        return [f"A platform stack may not be named {stack_name!r}: a name containing {PIPELINE_INFIX!r} is the "
                f"form of a pipeline's stack, which the authors' deploy policy may change."]
    return []


# ── The scheduler roles that the pipelines of 1.3 made (ADR #142 §7, §8) ──
#
# Until 1.4 each scheduled pipeline's stack made its own scheduler role. The deploy policy of 1.4 may pass and
# delete such roles for one release, so that a pipeline's first redeploy removes its old role, and polyris-up
# refuses while any role of that name is not exactly what polyris-deploy made: one planted there would be passed.

#: The roles the migration grant covers, as the deploy policy names them (``*`` matches a path too).
SCHEDULER_ROLE_PATTERN = "role/*-polyris-*-scheduler-role"
#: The logical ids of the scheduler role and of the state machine it starts in a pipeline stack of 1.3.
SCHEDULER_ROLE_LOGICAL_ID = "PipelineSchedulerRole"
PIPELINE_MACHINE_LOGICAL_ID = "PipelineStateMachine"
#: The service a scheduler role is passed to and trusts.
SCHEDULER_SERVICE = "scheduler.amazonaws.com"


def is_scheduler_role(arn: str) -> bool:
    """Whether an IAM role's ARN is one the migration grant covers."""
    return fnmatch.fnmatchcase(arn.split(":", 5)[-1], SCHEDULER_ROLE_PATTERN)


@dataclass(frozen=True)
class SchedulerRole:
    """What polyris-up read of a role named like a pipeline's scheduler role."""

    arn: str
    path: str
    #: Its trust policy, and its inline policies by name, as documents.
    trust: Any
    inline: Mapping[str, Any]
    #: The ARNs of the managed policies attached to it.
    attached: Sequence[str]
    #: The stack that holds it, and its logical id there; None when no stack holds it.
    stack: Optional[str] = None
    logical_id: Optional[str] = None
    #: The ARN of that stack's pipeline state machine; None when it has none.
    machine: Optional[str] = None


def _one(value: Any) -> Any:
    """A policy's value that may be one string or a list of one."""
    return value[0] if isinstance(value, list) and len(value) == 1 else value


def _only_statement(document: Any, keys: Iterable[str]) -> Optional[Mapping[str, Any]]:
    """The one statement of a policy document, if it has exactly one and it holds only ``keys`` (and a Sid)."""
    statements = document.get("Statement") if isinstance(document, Mapping) else None
    statements = [statements] if isinstance(statements, Mapping) else statements
    if not isinstance(statements, list) or len(statements) != 1 or not isinstance(statements[0], Mapping):
        return None
    statement = statements[0]
    if not set(statement) <= {"Sid", *keys} or statement.get("Effect") != "Allow":
        return None
    return statement


def scheduler_role_region(inline: Mapping[str, Any]) -> Optional[str]:
    """The region of the state machine that a scheduler role's one inline policy starts, or None."""
    if len(inline) != 1:
        return None
    statement = _only_statement(next(iter(inline.values())), ("Effect", "Action", "Resource"))
    resource = _one(statement.get("Resource")) if statement else None
    parts = resource.split(":") if isinstance(resource, str) else []
    return parts[3] if len(parts) > 3 and parts[0] == "arn" and parts[2] == "states" and parts[3] else None


def scheduler_role_problems(role: SchedulerRole) -> List[str]:
    """How a role named like a pipeline's scheduler role differs from what polyris-deploy made (empty = no way).

    polyris-deploy made it in a ``*-polyris-*`` pipeline stack, at the path ``/``, trusted by the scheduler
    alone, with one inline policy that starts that stack's state machine and nothing else, and with no managed
    policy.
    """
    problems: List[str] = []
    if (not role.stack or not fnmatch.fnmatchcase(role.stack, f"*{PIPELINE_INFIX}*")
            or role.logical_id != SCHEDULER_ROLE_LOGICAL_ID):
        problems.append("no pipeline stack made it")
    if role.path != "/":
        problems.append(f"its path is {role.path}")
    trust = _only_statement(role.trust, ("Effect", "Principal", "Action"))
    principal = trust.get("Principal") if trust else None
    if not (trust and isinstance(principal, Mapping) and set(principal) == {"Service"}
            and _one(principal["Service"]) == SCHEDULER_SERVICE and _one(trust.get("Action")) == "sts:AssumeRole"):
        problems.append("it trusts more than the scheduler")
    if role.attached:
        problems.append(f"managed policies are attached to it ({', '.join(sorted(role.attached))})")
    starts = [_only_statement(document, ("Effect", "Action", "Resource")) for document in role.inline.values()]
    if not (len(starts) == 1 and starts[0] is not None and _one(starts[0].get("Action")) == "states:StartExecution"
            and role.machine and _one(starts[0].get("Resource")) == role.machine):
        problems.append("its inline policies do more than start its pipeline's state machine")
    return problems
