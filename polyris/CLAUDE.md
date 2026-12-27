# polyris/CLAUDE.md — SDK coding rules

Rules specific to the `polyris/` SDK package. Apply on top of the root `CLAUDE.md`.
Each rule is here because we shipped a bug that violated it.

---

## Deploy-owned fields on `pipeline-registry` must not be written by the runtime SFN

Each column on the `pipeline-registry` row has an owner — either `polyris-deploy`
(the CLI) or the generated pipeline SFN (which refreshes metadata on every run,
including `register_only=true` self-registrations). `registered_at` means "last
polyris-deploy" and is owned by the CLI; `sfn_arn`, `description`,
`pipeline_group`, `schedule`, `asset_schedule`, and
`last_execution`, `spec_id` and `task_count` are owned by the runtime.
`format_version` (`task_spec.REGISTRY_FORMAT_FIELD`) is deploy-owned, written
with `registered_at`: the console compares it with `task_spec.FORMAT_VERSION`
to mark a pipeline "redeploy needed" (ADR #137, *Migration and upgrade*).

Rules:
1. `_build_registration_chain`'s `Register_Pipeline` state must be a DynamoDB
   `updateItem` (not `putItem`). `putItem` replaces the whole row, which would
   erase every deploy-owned field on each run — the exact bug we shipped when
   `registered_at` was being overwritten with `$now()` on every execution and
   the UI's "Deployed at X" was really "Last run at X".
2. The runtime `Register_Pipeline` state's `UpdateExpression` must only mention
   runtime-owned fields. Never add `registered_at` or any future deploy-stamp
   there.
3. Deploy-owned fields (`registered_at`, `format_version`) are written exclusively from `deploy.py`
   (`_stamp_registered_at`), as a direct boto3 `UpdateItem` on
   `pipeline-registry` right after a successful CloudFormation deploy — before
   the register_only SFN kick. Errors route through the standard
   `(ClientError, BotoCoreError)` → red `❌` → `sys.exit(1)` pattern so the
   operator sees the failure in the same style as every other deploy step.

Covered by `tests/sdk/test_deploy_registered_at.py` — both checks are pinned
there: (1) generated pipeline SFN omits `registered_at`; (2) CLI writes it via
`_stamp_registered_at`.

## Context managers that push/pop shared state must save and restore, never just clear

Any `__enter__` that overwrites shared state (e.g. `dag._current_task_group`) must
first save the *previous* value into `self` (e.g. `self.parent_group = dag._current_task_group`),
and `__exit__` must restore it (`dag._current_task_group = self.parent_group`).
Setting to `None` (or any fixed value) unconditionally breaks nesting: an inner context
manager wipes the outer group's state, so tasks written after the inner block have no group.
The field used for saving (`parent_group`) must be populated in `__enter__`, not just declared.

## Deploy file scanning: filter by locality, not by name; non-zero exits are errors

`_load_dag_from_file` must return only DAGs **defined in the loaded file**, never ones
merely imported into it: `load_pipeline` does this for every command (see "Pipeline files load
through `polyris.loader.load_pipeline`" below). The `obj.__module__` attribute does **not**
work for this — DAG instances always carry `__module__ == "polyris.dag"` regardless of where
they were instantiated.

`except SystemExit: pass` silently swallows a pipeline file calling `sys.exit(1)`, hiding
load errors. Re-raise non-zero exits: `if code != 0: sys.exit(1)`. Tolerate `exit(0)`.

A `dag_id` that two files make — in one directory or two — stops `--all` before anything is
deployed (`_run_bulk` → `_dag_ids_made_twice`, `loader.duplicate_dag_ids`), and fails
`validate --all`: each DAG is one stack, so one would replace the other. Never keep the first
and warn: across folders that silently replaced a stack. A file that fails to load (an error, a
non-zero exit, one `dag_id` twice in the file) is a failure of the batch, never a quiet skip:
`_run_bulk` counts it and exits 1, since its stack was neither deployed nor destroyed.

## Graph objects: always `@dataclass(eq=False)`

`Task`, `DAG`, and every `Step` subclass must carry `eq=False`.

A plain `@dataclass` generates value-based `__eq__` and sets `__hash__ = None`.
This breaks two things silently:

- `if x not in deps` uses value equality, so `Pass() == Pass()` is `True` — distinct
  graph edges are discarded with no error.
- Objects are unhashable — they cannot be used in sets or as dict keys.

`eq=False` restores identity-based `__eq__` and `__hash__`, which is what graph
membership checks require.

## Duplicate node IDs must be rejected at registration

`DAG.add_task` and `TaskGroup.add_task` raise `ValueError` when a second node with
the same `task_id` is added. Silent append causes topological sort to collapse both
nodes into one, making one task disappear from the execution graph.

`TaskGroup` must run the duplicate check **after** applying the group prefix
(`group_id.task_id`), not on the bare `task_id`.

## A lazily loaded config is loaded by every reader

`PolyrisConfig` loads `config.py` on first use (`_ensure_loaded()`). Every accessor that reads `_environments` or `_default_stage` — on `PolyrisConfig` and on the `_StageConfig` view — calls `_ensure_loaded()` first. The view once read `_environments` directly; `polyris-deploy --stage dev` reads only the view, so a pipeline file that never touched `config` deployed with the default AWS credentials and without `stack_name`. `test_stage_view_loads_config_py_on_its_first_read` pins it.

## A stage the command names is the stage the pipeline file reads

`polyris-deploy` deploys to `--stage`, or else to `config.py`'s `DEFAULT_STAGE`, and a pipeline file reads its own stage from `POLYRIS_STAGE` (`config.stage`, or `os.environ` as the file `polyris-init` writes does). The command sets it to the stage of the deploy before it runs a file (`config.use_stage`), and the request of each folder's process of `--all` carries it (`folder_process.main`); never the inherited environment. Until 1.3.1 a deploy to prod ran the file under the shell's stage and carried its ARNs (`TestStageReachesThePipelineFile`, `test_a_folders_files_run_under_the_stage_of_its_request`).

## A config the user names is used, or the command stops (ADR #134)

Any way `polyris.config` fails to use a config the user pointed at — `POLYRIS_CONFIG` naming a missing file, a file without `ENVIRONMENTS`, a `config.py` that does not parse or fails when run — raises `ConfigError`; `polyris-deploy` prints it and exits before any AWS call. Never turn such a failure into "no config": without one the deploy uses the default credentials and reaches another account. This class happened twice in the 1.2.0 rehearsal (F5, F17); the deploy target now also names the config file and the account.

## A plan shows what this run will install, read from what it installs

A CLI's summary before acting (`polyris-up`'s `(update, A → B)`) takes each value from the input it acts on, never from the tool's own constants. `polyris-up --archive` printed `__version__` while it installed the archive's version, so a branch build read like a rollback. `test_up_names_the_version_the_archive_installs` pins it.

## `assert` is not validation — use `raise`

`assert name is not None` is stripped by `python -O`. Any check that guards a
user-facing invariant must use an explicit `raise ValueError(...)` or
`raise TypeError(...)`. `assert` is only acceptable for internal invariants that
can never be violated through the public API.

## Decorator is the sole validation boundary

All constraint checks for a task type (required fields, type enforcement, enum
values, cross-parameter exclusivity) belong in the task decorator in `task.py`.
Generators trust what they receive.

Consequences:
- Never use `int()` / `float()` casts in generators to coerce a wrong type.
  `int(0.0625) = 0` silently produces an invalid value that passes AWS type
  validation but has wrong semantics.
- Validate the type explicitly with `isinstance()` in the decorator; raise with
  a clear message pointing to the correct parameter.
- Enum-like string parameters (`"FARGATE"/"EC2"`, `"ENABLED"/"DISABLED"`) are
  validated against a `frozenset` at the decorator level, not in the generator or
  the SFN template.
- Required `str` fields must be guarded with `if not value.strip()`, never bare
  `if not value` — the bare form accepts whitespace-only strings (`"  "`) as valid.
  For `Optional[str]` fields use `if not (field and field.strip())` to handle both
  `None` and whitespace without an `AttributeError`.
- Every `ValueError` raised by a decorator guard must name the decorator
  (`@task.sfn`, `@task.glue_job`, …), name the field, and show a concrete working
  example in the message itself.

## Unknown values in dispatch branches → raise, never silently default

Any `if/elif` chain that dispatches on a known set of values (DynamoDB operation,
S3 operation, Glue capacity model) must end with an `else: raise`. A silent
fall-through or a default that "kind of works" produces wrong AWS API behavior
with no error visible to the user.

## `ExecutionAlreadyExists` = success for idempotent SFN starts

When starting a Step Functions execution for registration or one-shot tasks, catch
`ExecutionAlreadyExists` explicitly and treat it as success (`pass`). A concurrent
deploy already completed the work; this call is a no-op. Re-raise all other
`ClientError` codes. Never use a bare `except Exception` here.

## CLI commands: accumulate failures, then `sys.exit`

A CLI command that validates a file or runs tests must:
1. Collect **all** failures before exiting — never `sys.exit(1)` on the first
   failure, which hides the rest.
2. Return a `bool` (or accumulate into a list) from the validation function.
3. Call `sys.exit(0 if success else 1)` in `main()` based on that result.

Returning `None` silently on failure causes the caller to treat failure as success.

## A direct step's call has its grant on the orchestration role

A pipeline's direct steps (`polyris/steps.py`) run in its state machine under the platform's orchestration role, on the resources the pipeline names. Every action a step's Step Functions integration needs is allowed there on any resource (`AllowDirectSteps` and `AllowTaskServices` in `sam/template.yaml`); a new step class joins `tests/sdk/test_orchestration_role_direct_steps.py`, which fails until it does. `SNSTask`, `SQSTask`, `BedrockTask` and the S3 and DynamoDB steps on a user's resources failed with AccessDenied until 1.3.1.

## `TaskConfigKey` is the single source of truth for the SDK→SFN contract

Any AWS parameter that flows from the SDK through `task_config` to the SFN
template must be declared in `TaskConfigKey` (in `constants.py`) **first**.

After adding a member: run `python -m polyris.codegen.sync_enums` to regenerate
the four downstream files. A bare string literal on either side (generator or
template) fails `tests/sdk/test_task_config_contract.py`.

## A new task field goes through the task's spec (ADR #137 §8, §9)

A run's tasks are rows that `Start_Run` writes from the pipeline's task specs; no task
field reaches a task through the pipeline's state machine any more (its registration
removes the `tasks` and `dag` that 1.2 wrote in the registry, ADR #137 §8).
A field that must reach the engine changes these places in the same commit:

1. `polyris/constants.py` → `TaskSpecKey` (then `python -m polyris.codegen.sync_enums`),
   and `generators._task_spec` / `_step_spec`, which write it.
2. If the dispatcher decides on it: `task_spec.READINESS_KEYS`, so `Start_Run` copies it
   onto each task row's `readiness`.
3. If `run_task` needs it: `run_task_input.Key` and `run_task_input.build`.

Each definition names its spec version by a fingerprint of the specs, so a spec change
moves the snapshots. Regenerate them:
```bash
SNAPSHOT_UPDATE=1 python -m pytest tests/sdk/test_asl_snapshots.py tests/sdk/test_asl_snapshots_steps.py
python -m pytest tests/sdk/test_asl_snapshots.py  # verify
```

## Tests pin AWS type contracts, not just values

After adding a parameter that carries a specific AWS type (integer, float, boolean),
write a test that asserts the type, not just the value:

```python
assert isinstance(task_config[TaskConfigKey.MAX_CAPACITY], float)
assert isinstance(task_config[TaskConfigKey.NUMBER_OF_WORKERS], int)
```

Test against `_build_task_config_and_arn` directly — no jsonata dependency needed
for type contract tests.

## Asset name derivation: keep the bucket, never strip it

`Asset("s3://bucket/path/")` must derive `name = "bucket/path"`, not `"path"`.
Stripping everything up to and including the first `/` after `://` means two
different buckets with the same key path produce identical names — they compare
equal, hash equal, and cross-wire in dependency graphs with no error.

The rule: `name = uri.rstrip('/').split('://')[-1]` and stop. Do not call
`.split('/', 1)[1]` or any equivalent that discards the bucket component.

## AssetAlias in a multi-item list wraps in AssetAny, never extends

In `normalize_asset_schedule`, when an `AssetAlias` appears inside a list with
other items, append `AssetAny(assets=item.assets)` to the outer `AssetAll`.
Never call `assets.extend(item.assets)`.

Why: `AssetAlias` semantics are OR — the pipeline triggers when ANY member fires.
`extend` flattens the alias assets into the outer AND list, silently inverting
the operator: `[alias, a]` becomes `AssetAll([b, c, a])` instead of
`AssetAll([AssetAny([b, c]), a])`.

## Flat lists of asset names use `_flatten_asset_names`, never `asset_names`

`AssetAll.asset_names` formats nested `AssetAny` groups as display strings like
`"(ns/b | ns/c)"`. A subscription row is keyed by one plain `asset_name`, so such
a string never matches a real asset.

Use `_flatten_asset_names(node)` (from `polyris/assets.py`) wherever a flat list
of leaf asset names is needed: the SFN Map `Items` of the asset-subscription
registration and the `assets` field it writes. `asset_names` is for display/repr only.

## A parameter `default_args` may set is a key of `task.DEFAULT_ARGS`

`DEFAULT_ARGS` maps each common parameter a DAG's `default_args` may set to its
fallback. `_create_task` resolves each one in one place: the task's own value, else
`default_args`, else the fallback; its signature default is `None`, which means "the
caller did not pass it". `polyris-validate` warns on a `default_args` key that is not
in `DEFAULT_ARGS`, from the same constant.

A non-None signature default makes the `default_args` fallback unreachable. That hid
`trigger_rule`, `wait_before` and `skip_on_backfill` until PR #22, and `role` until the
review of the docs (2026-12-11): a DAG's `default_args={"role": …}` was ignored, and its
tasks ran as the platform's default task role (`tests/sdk/test_default_args.py`,
`tests/sdk/test_task_roles.py` runs every role check for a role from `default_args`).
A new parameter a DAG may share joins `DEFAULT_ARGS`.

## A check of a pipeline belongs in `validate_asl_from_dag`

`polyris-validate`, `polyris-deploy`, and the validation and dry run of `polyris-local`
all call it. A check that one command makes alone is missing from the others: only
`polyris-local` sorted the graph, so a circle of tasks was "Valid" and deployable
(`tests/sdk/test_validation_structure.py`).

What a command finds shows in every mode: plain, `-v`, `--json` and `--all`. `_validate_dags`
dropped the warnings, so plain `polyris-validate` said "Valid" about a pipeline that
`polyris-deploy` warned about
(`test_validate_shows_a_warning_without_v_and_the_file_stays_valid`). A function that prints
when `verbose=True` prints its findings on every way out: `polyris-validate -v` ended in exit
code 1 without a word when the file did not load or a check raised
(`test_every_mode_says_once_why_a_file_is_not_valid`).

A check that only warns never makes a pipeline invalid. `validate_asl_from_dag` turns any
exception into an error, so a check that reads the user's own code catches whatever that
code raises. From Python 3.14 `inspect.signature` evaluates annotations: a name imported
under `TYPE_CHECKING` raised `NameError` there, and a valid pipeline could not be deployed
(`test_a_function_that_runs_without_arguments_is_no_warning`).

Whatever walks the graph takes the rows of a run (`generators.rows_of`, `rows_in_order`):
the tasks, and the Glue, Lambda, Athena and ECS steps (`steps.WRAPPER_STEP_TYPES`), which
have dependencies as tasks do. The first version of this check sorted the tasks alone, and
`a >> step >> a` stayed "Valid"; the mock run of `polyris-local` skipped every task after a
step (`test_a_task_after_a_glue_step_runs`); `polyris-output --graph` ended in an
`AttributeError` on one (`test_a_step_is_drawn_as_a_task_is`).

## An operand is connected in full, or refused

`>>`, `<<` and a task's arguments take what they connect from one place, `polyris/wiring.py`.
A class that stands for tasks or steps derives from `Wired` and says which of them it begins
and ends with. It defines no operator of its own; only `Label`, which stands between two
others and connects nothing itself, does. `connect` raises `TypeError` on an item it does not
know, and a task group that holds no task raises `ValueError`. An argument may be any value,
so `held_in` searches the containers it lists and passes over the rest.

Each class had its own operators and its own `isinstance` checks, and many pairs of operands
lost their connection without a word. `[a(), b()] >> c`, with a Glue step or a task without
its brackets on the right, started all three at once. A task group held only what was defined
in it, so the tasks of a file in Airflow's style, defined first and called in the group, were
not connected at all. `polyris-validate` called both valid (`tests/sdk/test_wiring.py` tries
every pair).

A task belongs to one group: the one it is defined in, or else first used in (`Task._use`).
In polyris a second `orders()` is the same task, written to name a dependency. The first fix
put it into every group that called it, and files whose graphs were right got a circle.

## Whether a pipeline has a schedule is `DAG.schedule_expression`

A preset can stand for no schedule (`@once`), so `dag.schedule` being set says nothing.
Every decision that depends on a schedule (the template's schedule, the schedule role
it imports, the name-length guard, the state enforcement after a deploy) reads
`DAG.schedule_expression`, which is `None` for manual, `@once` and asset schedules.
`@once` made a `PipelineSchedule` with a null expression until the review of the docs
(`test_only_a_pipeline_with_a_schedule_expression_has_a_schedule`).

## An AWS override polyris reads is in the API's own spelling

`run_task` adds its `POLYRIS_*` variables to each container under an ECS task's
`ContainerOverrides` (Step Functions' PascalCase), and nowhere else. The DSL's example
showed camelCase `containerOverrides`, which reached no container: `polyris-validate`
refuses that spelling and warns when no container is named
(`tests/sdk/test_validation_ecs_overrides.py`). A check that reads a user's AWS
parameters reads the spelling the service takes, and refuses another one it would ignore.

## `@dag` decorator must forward `**kwargs` to `DAG()`

The `dag()` function in `helpers.py` accepts `**kwargs` to stay compatible with
`DAG` fields added in the future. Every call to `DAG(...)` inside its `wrapper`
must end with `**kwargs` — omitting it silently drops any field not listed
explicitly in the decorator signature (e.g. `group`, `variables`, `tags`).
The user sees no error; the field just resets to its
dataclass default.

## All DynamoDB write states in `_build_registration_chain` must carry Retry + Catch

`Register_Pipeline` and `WriteSubscription` (inside
`Register_Asset_Subscriptions` Map) are DynamoDB write states.
An error on any of them that outlasts its retries aborts the entire
registration flow before tasks start and, without a `_notify_warn_` Catch
path, the failure is invisible in the UI.

Every DynamoDB SDK integration state in `_build_registration_chain` must:
1. Carry `_STANDARD_DYNAMODB_RETRY` as its `Retry`: no retry of a failed
   condition, an expression error or an oversized payload, then `States.ALL`
   for up to two minutes (root `CLAUDE.md`, *SFN Templates — Common
   Pitfalls*, 8). Until 1.4.0 it named four errors and retried them for seven
   seconds, so a 5xx with another name skipped the write.
2. Carry a `Catch` that routes to its corresponding `Warn_*` state, which
   writes a `_notify_warn_` record to `tokens_table` and then continues
   to the next registration step rather than failing the execution.

`_STANDARD_DYNAMODB_RETRY` (a module-level constant in `generators.py`) is the
single shared definition for every DynamoDB state the platform writes in a
pipeline's state machine — the warnings and the marks of a failed direct step
too; don't inline a one-off retry.
`test_every_platform_dynamodb_state_retries_any_error_but_an_answer_for_minutes`
checks each of them.

## Wrapper step retry policy lives in `_add_retry_config`, not duplicated inline

`_build_task_config_and_arn` (Task path) and `_build_step_config_and_arn` (wrapper-step
path) must both call `_add_retry_config` to thread the retry contract into
`task_config`. Never inline the `if task.retries: task_config[...] = ...` block
again — that's the duplication that caused `LambdaTask(retries=3)` used as a
wrapper step to silently receive zero retries.

When adding new retry-related fields to `task_config` (new `TaskConfigKey`
members): update `_add_retry_config` only, and both paths pick up the change
automatically.

## DDB `REMOVE` clauses target top-level attributes only — nested-JSON keys are silent no-ops

DynamoDB's `UpdateExpression` `REMOVE #a, #b, #c` operates on **top-level item
attributes**, not on keys nested inside a JSON string stored in one attribute.
If the SFN template Marshall stringifies a `result` dict and stores it in a
single `result` attribute, `REMOVE #manually_resolved` (aimed at
`result._manually_resolved`) does nothing — the field is a JSON key inside a
serialized string, not a DDB attribute. Item passes through untouched, no error,
no log, and the reset-on-rerun contract the REMOVE was meant to enforce silently
fails.

**Why:** hit in 1.0.0 wrapper Init_Output_Row — the reset-on-rerun REMOVE
clause listed `_manually_resolved`, `_operator`, `_reason`, `_pipeline_execution`,
`_resolution`. All five are fields the console_api marker writer stores as
top-level DDB attributes on the canonical row (correct), and the same names
also appear inside `result` on some code paths (misleading). The wrapper's
REMOVE targeted the top-level marker fields — the fix was to prune the list
to fields that are actually top-level on the row the wrapper writes
(`push_count` was the only one that fit that shape after review).

**How to apply:** for every attribute name in a `REMOVE` clause, verify it is
a top-level DDB attribute on the item being updated — not a JSON key inside a
stringified blob. If you want to strip a key from inside a JSON blob, that's
a read-modify-write on the client side, not a DDB `REMOVE`. When the same name
exists at both levels (top attribute AND JSON key), the REMOVE only touches the
attribute — document that explicitly in a comment so the next reader doesn't
assume symmetry.

## Task-config string fields are passed verbatim — no Jinja / JSONata templating

`query_string` (Athena), `batch_parameters` (Batch), and other string-valued
task-config fields are forwarded to the AWS service call literally. There is
no runtime templating layer — a `{{ variable }}` (Airflow-style Jinja) or
`{% $states.input.variables.x %}` (JSONata) placeholder in the string reaches
the service verbatim and either breaks the SQL parser (Athena:
`InvalidRequestException — line 1:N: mismatched input '{'`) or is treated as
a literal parameter value (Batch).

**Why:** the SDK docstring for `@task.athena_query` shows
`query_string="SELECT * FROM sales WHERE date = '{{ ds }}'"` as an example —
which is misleading. That syntax is Airflow's, and polyris doesn't inherit it.
Hit live in 1.0.0 smoke-testing pipeline-17 (`summary_athena`) — the query
`WHERE silver_count > {{ variables.silver_threshold }}` failed at position 85
with `mismatched input '>'` because the `{` bytes went straight to Athena.

**How to apply:** interpolate at DAG-definition time using plain Python
f-strings or `.format()`, not template syntax. If the value must vary at
runtime (per-run date, upstream xcom output), route it through
`variables=` on the DAG — visible in the Console, still constant per-run.
Or wrap the service call in a Lambda that does the substitution before
invoking Athena/Batch. Never rely on `{{ }}` or `{% %}` inside
`query_string` / `batch_parameters` / similar until the SDK grows a real
templating layer.

```python
# WRONG — sent to Athena verbatim, fails with InvalidRequestException
@task.athena_query(
    query_string="SELECT ... WHERE x > {{ variables.threshold }}",
    ...
)

# RIGHT — interpolated at DAG-build time
THRESHOLD = 100
@task.athena_query(
    query_string=f"SELECT ... WHERE x > {THRESHOLD}",
    ...
)
```

The SDK docstring for `@task.athena_query` should either be updated to reflect
this or the SDK should grow a real Jinja layer that renders task-config strings
at compile time. Both are follow-ups.

## Glue Python install: pythonshell = `--extra-py-files` (S3 wheel only), Spark = also wheel — `git+URL` doesn't work reliably

AWS Glue's Python-install mechanisms are subtly different from stock pip and
have version-specific quirks. The safe rule: **install polyris (or any custom
package) into Glue jobs via an S3 wheel referenced by `--extra-py-files`.**

**Details:**

- **`--extra-py-files`** (accepted by both pythonshell and glueetl/Spark) — S3
  URI pointing to `.whl`, `.egg`, or `.py`. **Works reliably.** Wheels don't
  enforce `requires-python` from `pyproject.toml` when built by our custom
  builder (which omits that metadata), so this also side-steps Glue-version
  vs Python-version mismatches. This is the pattern all our Glue jobs
  (`XcomAggregateGlueJob`, `XcomAllAggregatePyshellGlueJob`,
  `XcomAllTransformSparkGlueJob`) use.
- **`--additional-python-modules`** (glueetl-only) — comma-separated list of
  pip requirements. Documented as "no spaces allowed in the value". PEP 508
  direct-URL syntax (`polyris @ git+https://...`) fails at LAUNCH ERROR with
  `Invalid requirement: '@'` because Glue tokenizes on whitespace and pip
  sees a bare `@`. Compact form (`polyris@git+...` no spaces) is also
  unreliable — not officially supported syntax. Plain PyPI names
  (`polyris==1.0.0`) work if the package is published, but even then Glue
   5.0's pip may fail on `requires-python` mismatches. Best used only for
  well-behaved PyPI packages, never for git URLs.
- **VCS URLs in general** — Glue does not officially support git/hg/svn URLs
  in either mechanism. Anecdotal reports of `--additional-python-modules`
  accepting them exist, but hit our tokenization bug in 1.0.0 pipeline-17
  smoke-test.

**How to apply:**
- Any polyris Glue job that needs the SDK: use `--extra-py-files` +
  `XcomPolyrisWheel` (the CFN Custom Resource that builds the wheel from
  the vendored `polyris/` subtree). Reuse this — don't duplicate the builder.
- If you need to install *only PyPI packages* in a Spark job (no polyris),
  `--additional-python-modules pkg==1.0,other==2.0` (no spaces, no VCS) is
  fine.
- ECS/Batch containers CAN use `pip install polyris @ git+...` in their
  bootstrap Command — pip there is stock, no Glue wrapper interposed.
  See `XcomAllComputeTaskDefinition` / `XcomAllRenderJobDefinition`.
- Never mix — Glue always S3 wheel, containers always git+URL (or pre-built
  image), so consistency in each surface is easy to follow.

## `SCHEDULE_PRESETS` ↔ `infer_cron_cadence` coupling (Principle #28)

`SCHEDULE_PRESETS` in `constants.py` defines what schedule strings polyris emits to
EventBridge; `infer_cron_cadence` in `granularity.py` must correctly parse every one
of them. The parity gate is `TestSchedulePresetsParity` in
`tests/sdk/test_granularity.py` — it imports `SCHEDULE_PRESETS` directly and asserts
the expected granularity for each value.

**When adding a preset:** add a row to `TestSchedulePresetsParity`. A new preset whose
expression `infer_cron_cadence` cannot parse will fail that test immediately.

**When changing a preset expression:** the parity test fails until `infer_cron_cadence`
is updated to handle the new form — the coupling is enforced, not advisory.

**A preset fires at the start of its period:** the hour, 00:00 UTC, Monday 00:00 UTC (an ISO week), the 1st of the month. A `rate(...)` counts from when the schedule was created, so `@daily` ran at the time of day of the deploy until 1.3.1 (`test_each_preset_fires_at_the_start_of_its_period`).

**Sub-daily rate/step cadences return `None`, never `"hourly"`:** `rate(N hours)` and
`*/N` in the hours cron field for N>1 fire every N hours (sub-daily). Returning
`"hourly"` would cause backfill expansion to create 24 partitions per day instead of
24/N, over-expanding by N×. Only `rate(1 hour)`, `hour == "*"`, and `hour == "*/1"`
map to `"hourly"`.

## `--json` callers must pass `effective_verbose = args.verbose and not args.json`

Any code path that combines `--json` with `--verbose` must suppress verbose prints so
JSON consumers receive clean stdout. Never pass `args.verbose` directly to functions
that print progress text (`validate_all`, `_validate_single`, `validate_asl_from_dag`)
when `args.json` may also be True — compute `effective_verbose = args.verbose and not
args.json` once after `parse_args()` and thread it through all call sites.

A function that prints to stdout when `verbose=True` is called by `main()` with
`args.verbose=True` and `args.json=True` produces mixed text + JSON output that breaks
any caller doing `json.loads(output)`. `_validate_single` prints progress when
`verbose=True` and produces no stdout when `verbose=False`. Callers must pass
`verbose=False` when `--json` is active so that JSON consumers receive clean stdout.

## Dynamic imports of user code must catch `(Exception, SystemExit)`, not just `Exception`

`SystemExit` is a `BaseException` subclass — it does not inherit from `Exception` and is
not caught by `except Exception`. Any code that calls `spec.loader.exec_module()` on a
user-supplied file must catch `SystemExit` as well. For a pipeline file that code is
`polyris.loader.open_pipeline`, so its callers catch `PipelineLoadError`:

```python
try:
    dags = load_pipeline(file_path).dags
except PipelineLoadError as e:  # an error, a non-zero sys.exit, a dag_id made twice
    errors.append(f"{file_path}: {e}")
```

**Why:** A pipeline file that calls `sys.exit()` at module level (e.g., it imports a module
that calls argparse and exits on `--help`) raises `SystemExit` from inside `exec_module`.
With `except Exception` only, the `SystemExit` propagates through all callers and kills the
CLI process with the pipeline's own exit code and zero diagnostic output. Hit in
`validate_all`, `_validate_single`, and `_run_test` before 1.0.3.

**How to apply:** `polyris.loader.load_pipeline` is the one place that runs a user's pipeline
file; it turns a non-zero `SystemExit` and any exception into a `PipelineLoadError` and lets
`sys.exit(0)` end the file normally. Callers catch `PipelineLoadError`. The rule stands for any
other `exec_module` on a file path the user provided — not on modules we control internally.

## Pipeline files load through `polyris.loader.load_pipeline` (ADR #139)

Every command that runs a pipeline file — `polyris-validate` (and `--test`), `polyris-deploy`,
`polyris-output`, `polyris-local` — calls `load_pipeline(path)` and uses its `.dags`, or keeps
the file open with `open_pipeline(path)` while it runs task bodies (`polyris-local`, `--test`).
Never run a pipeline file another way: `tests/sdk/test_loader.py` fails when a module of
`polyris/` other than `loader.py` (and `config.py`, which runs the project's `config.py`) calls
`exec_module` or `spec_from_file_location`.

A DAG belongs to the file unless an `import` made it: `recording_dags` records it when it is
made (`DAG.__post_init__`), and `_made_in_an_import` looks for an import in progress
(`importlib._bootstrap._find_and_load`) between it and the loader. One `dag_id` made twice is a
`PipelineLoadError` for every command.

`--all` (validate and deploy) finds files one way — `loader.pipeline_folders`, `files_in`,
`is_pipeline_file` (`dag.py` by name; otherwise the file's code, parsed with `ast` from its
bytes, imports `DAG`, `dag` or `Pipeline` from polyris — read from the text, comments aside,
only when it does not parse) — and loads each folder in its own
process through `polyris.folder_process` only. Never isolate folders by forgetting modules in
one process, and never pass a folder's process anything through the environment: the request
and answer are JSON files on its command line. The parent never loads a pipeline file itself.
`sigterm_stops_children` belongs to the parent only: in a folder's process SIGTERM keeps its
default, or the process goes on deploying after it was stopped.

**Why:** each command had its own loader and its own rule, and a file passed validation and
then could not be deployed (F18 and the files like it, up to 1.2.2). Each local fix — of the
loader, of the isolation between folders, of the file rule — failed the next review until the
model changed (Principle #42).

## Asset `&` / `|` algebra routes through `_combine_and` / `_combine_or` — never per-class dispatch

All `__and__`, `__or__`, `__rand__`, `__ror__` methods on every asset combinator class
(`Asset`, `AssetRef`, `AssetConsecutiveRef`, `AssetAll`, `AssetAny`, `AssetAlias`) must
delegate to the module-level `_combine_and(left, right)` or `_combine_or(left, right)` helpers
in `polyris/assets.py`. Per-class dispatch (each class handling only a subset of operand types)
caused asymmetry: `a & (b | c)` raised `TypeError` even though `AssetAll`'s docstring listed
nested `AssetAny` as a supported case.

Rules:
- `_combine_and`: flattens `AssetAll` operands (AND is associative); normalises `AssetAlias` →
  `AssetAny(alias.assets)` as a leaf (alias semantics are OR — keeping it as an opaque leaf
  would write the alias name string into EventBridge patterns, which never match any real event);
  keeps all other types as leaves.
- `_combine_or`: flattens `AssetAny` operands (OR is associative) AND flattens `AssetAlias`
  members directly into the result list (alias IS an OR of its members, so alias's assets become
  peer members of the outer `AssetAny`); keeps all other types as leaves.
- For invalid operand types (`int`, `str`, …): return `NotImplemented` — Python then raises `TypeError`.
  Do NOT add `# type: ignore[return-value]` to `return NotImplemented` in dunder methods — mypy
  treats this as legal and the suppression will be flagged as unused (`warn_unused_ignores = true`).
- `_ALGEBRA_TYPES` (defined after all classes in `assets.py`) is the single authoritative set of valid
  operand types. Method bodies look this up at call time — it is safe to reference it inside class
  bodies defined before the tuple is assigned.
- `__rand__` and `__ror__` are required on every class; without them Python cannot resolve symmetric
  expressions like `(b | c) & a` when `AssetAny.__and__` is absent.
- All `other:` parameter annotations on `__and__`/`__or__`/`__rand__`/`__ror__` must be `Any` — the
  guard `isinstance(other, _ALGEBRA_TYPES)` is the runtime boundary; narrower annotations lie to
  callers and will become stale again as new operand types are added.

## Graph traversal over tasks and assets must be iterative, never recursive

`sorted_nodes` (dag.py) and `discover` (upstream_resolver.py) — and any future DFS over task
or asset graphs — must use an explicit stack, not recursion. Python's default recursion limit is 1000;
a linear pipeline with ~1000 tasks hits `RecursionError` with no useful diagnostic.

Standard iterative pattern for post-order DFS with cycle detection:

```python
stack: list[tuple[Node, bool]] = [(start, False)]
while stack:
    node, finalizing = stack[-1]
    if finalizing:
        stack.pop()
        path.pop()
        state[node] = 2
        result.append(node)
        continue
    if state[node] == 2:
        stack.pop()
        continue
    if state[node] == 1:  # cycle
        raise ...
    state[node] = 1
    path.append(node)
    stack[-1] = (node, True)  # in-place mutation — only one finalizing entry per node
    for child in reversed(children(node)):  # reversed so first child is processed first (LIFO)
        stack.append((child, False))
```

Invariant: `path` is always empty when a new root's traversal begins — every `append` on first
visit is matched by a `pop` in the `finalizing=True` branch.

Regression gate: deep-chain tests (`test_topological_sort_survives_deep_chain`,
`TestDeepChain::test_discover_survives_deep_chain`) explicitly call `sys.setrecursionlimit(100)`
before the traversal to prove the iterative path is taken regardless of the runtime's default limit.

## `_add_dependency` is the only write path for `Task.dependencies` and `Step.dependencies`

`Task.dependencies` and `Step.dependencies` each have a companion `_dependency_set: Set[Any]` for
O(1) membership. Both fields carry `init=False` so they cannot be populated via the dataclass
constructor. The only legal write path is `_add_dependency(dep)`, which keeps list and set in sync
and is idempotent (double-wiring the same edge is a no-op).

Direct `.append()` bypasses the set and causes silent duplicates. Only one place bypasses it
intentionally: `tests/sdk/test_asl_snapshots_steps.py` — to inject a step dependency that would
be rejected by `_add_dependency`'s normal DAG context, precisely to test the generator's rejection
of that shape.

When writing tests that build dependency graphs directly (without DAG context), always use
`task._add_dependency(dep)` — never `task.dependencies.append(dep)`.

## CLI color output goes through `_ansi.c()` — never raw ANSI codes, never third-party libs

All terminal color output in CLI tools (`local.py`, `validation.py`, `output.py`, etc.) must use
`from ._ansi import c, BOLD, ...` and call `c(text, *codes)`. The helper checks `sys.stdout.isatty()`
and strips codes automatically when stdout is a pipe or CI environment.

Color conventions:
- Headers / section titles: `BOLD`
- Identifiers (DAG name, task name, file path being acted on): `CYAN`
- Success: `BOLD_GREEN`
- Errors / failure: `RED`
- Warnings / non-default config: `YELLOW`

Never import `colorama`, `rich`, `click.style`, or any third-party color library.
Never write raw `\033[...m` escape codes outside `_ansi.py`.

CLI output is plain terminal text, not Markdown: never wrap a command in backticks — a terminal
prints them literally. Highlight it instead: `f"Run {c('polyris-destroy', CYAN)} first"`.
`tests/sdk/test_cli_output_no_markdown.py` enforces this for `up.py`, `cfn_changeset.py`
and `platform.py`; extend its `MODULES` list when you add a CLI module.

---

## `stamp()`-style tools that vendor a module must guard against non-source installs

Any tool that copies a module out of the installed wheel (like `polyris-build-lambda` copying
`polyris/xcom.py`) must verify the resolved `__file__` path has a `.py` suffix before copying.

A compiled-only wheel sets `module.__file__` to the `.pyc` in `__pycache__/`. Copying bytecode
as a `.py` file produces a Lambda that crashes at import with `SyntaxError: source code string
cannot contain null bytes` — no indication the file was bytecode.

```python
if src.suffix != '.py' or not src.exists():  # pragma: no cover
    raise FileNotFoundError(
        f"Cannot locate source at {src!r}. "
        "Ensure polyris is installed with source (not a compiled-only wheel)."
    )
```

The copied snapshot is tied to the installed version. Print the stamped version on success so
users can assert it in CI. There is no mechanical guard against drift — document this in the
command's help text and docstring (see ADR #124).

## `_CANNOT_VERIFY_CODES` and `_ACCESS_DENIED_CODES` in resource_check.py are distinct sets — never collapse them

`_CANNOT_VERIFY_CODES` means "could not verify — route to warning, do not abort". `_ACCESS_DENIED_CODES`
is the IAM-only subset where the fix is "add an IAM permission". Throttle codes, transient outages
(`ServiceUnavailableException`), and expired credentials belong **only** in `_CANNOT_VERIFY_CODES`.

The IAM action hint in `print_resource_check_result` is gated on `result.access_denied`, not
`result.warnings`. This prevents throttle errors from telling the operator to change their IAM
policy — which would be wrong guidance.

**Rule:** when adding a new error code to either set, ask: "is the fix to add an IAM permission?"
If yes → both sets. If no (throttle, KMS state, network, transient) → `_CANNOT_VERIFY_CODES` only.
