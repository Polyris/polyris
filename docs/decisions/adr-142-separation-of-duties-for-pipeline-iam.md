---
area: deploy
accepted: 2026-11-26
revised: 2026-12-27
amends: "#131, #132, #140"
---
# ADR #142 — Separation of duties: authors deploy pipelines under a platform policy and create no IAM

## Context

Until 1.3.2 whoever deployed a pipeline also wrote IAM. The deploy permissions the docs gave as JSON allowed `iam:CreateRole`, `PutRolePolicy` and `UpdateAssumeRolePolicy` on `*-polyris-*-scheduler-role` and `iam:PassRole` of that name, so an author could create a role of any trust and policy under that name and pass it: an IAM escalation. Each scheduled pipeline's stack made its own scheduler role, which is why the deploy needed those actions. The orchestration role could be assumed by EventBridge, EventBridge Scheduler and API Gateway, could assume any role of its own account, read any secret, invoke the platform's internal functions, start `run_task` and `bulk_backfill` with input it chose, and change any EventBridge rule. The console started any state machine whose name was close to a pipeline's. `start-run`, `notify` and `ui-bootstrap` acted on fields of their event. The default task role could not run an EMR step and could write the platform's files.

## Decision

### 1. Two people, and only one of them writes IAM

The infrastructure engineer installs and updates the platform with `polyris-up` and creates every IAM role. The pipeline author deploys with `polyris-deploy` and holds no IAM write action. The author's workflow stays "write `dag.py`, run `polyris-deploy`"; the infrastructure engineer attaches one managed policy once.

### 2. The deploy policy is a resource of the platform stack

`${Namespace}-${Stage}-polyris-deploy-policy` (`AWS::IAM::ManagedPolicy`, output `PipelineDeployPolicyArn`) holds what `polyris-deploy` needs. It changes with the platform, so no release asks users to edit a policy by hand. It allows CloudFormation and Step Functions on `*-polyris-*` and log groups under `/*/*/polyris/`, and denies the first two on the platform's own stack (`${AWS::StackId}`) and on the platform's state machines of any platform, `CreateStateMachine` included. It names the platform's own tables and results prefix exactly. It sets up the log delivery of a pipeline's state machine (`logs:*LogDelivery`, and the log groups' resource policy), which AWS asks of whoever creates a state machine that logs (`test_the_author_may_set_up_the_log_delivery_of_a_pipelines_state_machine`). Its name and `Description` never change (Principle #33). A `polyris-deploy` refused `iam:PassRole` names the policy to attach. `tests/sdk/test_deploy_policy.py`.

### 3. A role an author may pass is named, with the one service it goes to

The deploy policy passes two roles: the orchestration role to `states.amazonaws.com`, the schedule role to `scheduler.amazonaws.com` (`test_each_role_the_author_may_pass_goes_to_one_service`). The roles a pipeline runs as pass a role only to `ecs-tasks.amazonaws.com`, which the ECS task and step need (`test_the_roles_a_pipeline_runs_as_pass_a_role_to_ecs_tasks_alone`).

### 4. One schedule role, exported

Pipeline stacks hold no IAM resource, and `polyris-deploy` asks for no IAM capability. Every scheduled pipeline's schedule starts its state machine with the platform's `${Namespace}-${Stage}-polyris-schedule-role`, trusted only by EventBridge Scheduler of the account, allowed to start `*-polyris-*` and denied the platform's machines. The platform exports its ARN as `${Namespace}-${Stage}-polyris-schedule-role-arn`, and each scheduled pipeline stack imports it (`Fn::ImportValue`), so CloudFormation keeps the role while a pipeline uses it. The required-outputs check asks for the output only for a scheduled pipeline. The schedule's name, `{pipeline stack}-schedule`, takes the 64-character limit the stack's scheduler role had: namespace, stage and `dag_id` together at most 45 characters (`tests/sdk/test_platform_iam.py`, `tests/sdk/test_schedule_rule_state.py`, `tests/sdk/test_deploy_validation_gate.py`).

### 5. The roles a pipeline runs as are fenced off from the platform

The orchestration role is trusted by Step Functions of its account alone. It and the default task role never invoke the platform's internal functions, never start, stop or redrive `run_task` or `bulk_backfill`, and never reach the platform's API tokens, specs, dependency pointers, console files, release artifacts or pipeline templates, of any platform in the account. The orchestration role reads only EventBridge connections' secrets (`events!connection/*`) and changes only the managed rules of the `.sync` integrations (`rule/StepFunctions*`).

The engine's roles (the dispatcher, the sweeper, AssetFanout) stop no execution of a platform machine but `run_task`. The console role starts `*-polyris-*` and never `run_task`, and Run starts only a registered pipeline.

`start-run` refuses an execution that is not one of its pipeline's registered state machine, and one whose registered machine is named like a platform's. `notify` takes a pipeline's channels and their config from the registry and rebuilds a failure from the task row the event's execution names, which must be the event's pipeline's and, for an alert, wait for a decision: an alert's task and date are the row's, and no link or config comes from the event. The event still chooses which of its pipeline's waiting rows an alert names, and its error text (§10). `ui-bootstrap` and `bucket-cleanup` take what they act on from their environment (`test_coordination_start_run_lambda.py`, `sam/lambdas/notify/test_notify.py`, `tests/backend/test_ui_bootstrap.py`, `sam/lambdas/bucket_cleanup/test_bucket_cleanup.py`).

What holds is these denials and checks: a direct step of a pipeline can still write the tokens table (run rows included), the registry, `asset-events`, `task-events` and `asset-subscriptions`, since `DenyDirectStepsOnPlatformData` covers only `api-tokens`, `pipeline-specs` and `dep-subscriptions` (§10). Every deny list and the reserved `dag_id` suffixes come from one constant, `platform.PLATFORM_NAMES`, walked to the template by `tests/sdk/test_platform_names.py`.

### 6. Same-account roles fail closed, except under `/polyris-tasks/`

The orchestration role denies `sts:AssumeRole` on every role of its account (`StringEqualsIfExists` on `aws:ResourceAccount`, so a request without the key is denied) except the default task role and `role/polyris-tasks/*`. A task's `role=` names a role of another account or a role of the platform's account under that path; a role gets its path when it is created, so only whoever creates IAM roles can put one there, once the deploy permissions of 1.3 are detached (§7). `polyris-validate` (with `account_id`) and `polyris-deploy` (always) refuse any other role of the platform's account (`tests/sdk/test_task_roles.py`).

### 7. Pipelines from before 1.4 move once, under the permissions their authors held

The deploy policy grants no IAM action. A scheduled pipeline deployed before 1.4 holds its own scheduler role, which its first redeploy on 1.4 deletes, and which a failed redeploy passes back to its schedule. That redeploy runs while its author still holds the deploy permissions of 1.3, which may get, delete and pass `*-polyris-*-scheduler-role`, or under the infrastructure engineer's credentials; a `polyris-destroy` of such a pipeline needs the same. The old permissions are detached once every scheduled pipeline is redeployed, or right away if the engineer redeploys them all. Under the deploy policy alone, CloudFormation leaves the old role behind, a failed redeploy cannot roll its schedule back to it, and a destroy stops on it. So 1.4 is the one breaking step: nothing of the move is left for a later release (`test_the_author_holds_no_iam_action_but_passing_two_named_roles`).

Until they are detached, the old permissions still let an author make any role named `*-polyris-*-scheduler-role`, at any path (`*` matches `/`), with any trust and policy, so the 1.3 escalation closes only then, and such a role under `/polyris-tasks/` would be one a task may take. After the detach, the engineer reviews the roles of that name: each must have the path `/` and be held by a pipeline stack. Any other, left behind or planted, is deleted with its managed policies (the 1.3 permissions detach none). The engineer also reviews the roles under `/polyris-tasks/`, which they alone create (`docs/how-to/manage-the-platform.md`, *Upgrade to 1.4.0*).

The checks are `polyris-up`'s: a `sam deploy` from a checkout skips them, so the move to 1.4 goes through `polyris-up` (from a checkout, `polyris-up --archive`).

### 8. `polyris-up` checks before it changes anything, and never goes below 1.4

Before any upload it refuses a platform below 1.3 (ADR #137, *Migration and upgrade*), a task of a deployed pipeline whose role this platform refuses (§6, read from each pipeline's current spec version), a deployed pipeline whose `dag_id` the platform reserves (named like its state machines, or exporting one of its exports, `platform.reserved_dag_id`) (`tests/sdk/test_up.py`, `tests/sdk/test_platform.py`). No release below 1.4 replaces 1.4 or newer, whatever the flags (`platform.rolls_back_below_floor`); while a scheduled pipeline imports the export of §4, CloudFormation holds the same line for an older `polyris-up`.

A new platform's stack name may not contain `-polyris-`, the form of a pipeline's stack. After an update that crosses into 1.4, `polyris-up` prints what the authors need, in order: attach the deploy policy next to the old permissions, move to the 1.4 CLI, redeploy each scheduled pipeline, detach the old permissions (§7).

`polyris-down` refuses while a stack imports the export. Every artifact is uploaded on every run, the template under a key nobody can predict, and a change set whose template is not the one uploaded is deleted (`cfn_changeset.verify_change_set_template`); `polyris-deploy` checks its uploaded template the same way.

### 9. Every work state of `run_task` has its actions on the default task role

`tests/sdk/test_run_task_work_iam.py` holds each work state's calls, EMR's `AddJobFlowSteps`, `DescribeStep` and `CancelSteps` among them, to a grant on the default task role. The role creates and ends no EMR cluster.

### 10. One platform is one trust domain; isolation is an account

The shared pipeline role orchestrates the account's workloads and data, so an author reaches any Glue job, Batch job, ECS task, EMR cluster, Lambda and state machine of the account, the account's data through the direct steps, every EventBridge connection through `HttpTask`, the CloudWatch Logs resource policies of the region (§2), any role of another account that trusts this one, and any role under `/polyris-tasks/`. Authors of one platform can disturb each other's pipelines and the platform's run rows, registry and facts: denial of service or confusion, never IAM escalation. Every `*-polyris-*` pattern spans the account, so two platforms in one account do not keep their authors apart; isolation is a separate account. `IAM_PERMISSIONS.md` states this residual.

The registry is one of the rows a pipeline's steps can write: the console's Run, a push start of `asset-fanout`, its retry by the sweeper and `bulk_backfill` start the state machine a pipeline's registry entry names, and only `start-run` refuses one named like a platform's. A rewritten entry can start `bulk_backfill` or a test state machine with a pipeline's input, which fails. The console may start no `run_task`, but `asset-fanout` and the sweeper may, since their passes of the dispatcher start it: a rewritten entry of a pipeline scheduled on an asset makes them start `run_task` with that pipeline's run input. `run_task` runs as the orchestration role, which the pipeline's own steps already hold, so it reaches nothing those steps do not. Closing one table to a pipeline's steps would leave the others open, so isolation stays a separate platform in its own account.

### 11. What the release's live smoke verifies

The tests check the template and the code; these are AWS's behaviour, checked in a dev account before the 1.4.0 tag:

- the `sts:AssumeRole` deny's `StringEqualsIfExists` on `aws:ResourceAccount`: a same-account role outside `/polyris-tasks/` is denied, one under it and one of another account are assumed;
- a pipeline's first redeploy on 1.4, under the deploy policy and the permissions of 1.3, deletes its old scheduler role with no IAM capability; under the deploy policy alone it ends `UPDATE_COMPLETE` with the role left behind, a failed one ends `UPDATE_ROLLBACK_FAILED` on `PipelineSchedule`, which `continue-update-rollback --resources-to-skip PipelineSchedule` finishes, and a destroy ends `DELETE_FAILED` on the role;
- `Fn::ImportValue` of the schedule role's export needs no permission of the caller beyond the deploy policy;
- whether the deploy policy's `logs:PutResourcePolicy` and log-delivery actions can be narrowed from `log-group:*` and `*`;
- the deletion of the deploy policy at `polyris-down` while authors' roles hold it, and the installer actions it needs;
- what `ListImports` answers for an export that does not exist (`polyris-down` of 1.4 on a platform of 1.3): `polyris-down` reads "is not imported by any stack" as no importer, and stops on any other answer;
- that a schedule starts its pipeline with the shared schedule role, under its `aws:SourceAccount` condition;
- that `bulk_backfill` deploys and runs as written: its `Catch` to a `Pass`, and `NOT contains(counted_partitions, :key)` on a record without the attribute, so a backfill with one failed partition ends `partial` with the right counts;
- the order in which a failed update rolls back `UiBootstrap` and its function, so a platform rolled back to 1.3 keeps the UI of 1.3.

## Consequences

- Breaking for users: the role that runs `polyris-deploy` needs the new policy, a same-account `role=` outside `/polyris-tasks/` is refused, a 1.4 `polyris-deploy` cannot schedule a pipeline on a 1.3 platform, a 1.3 `polyris-deploy` under the new policy cannot create its scheduler role, a rule or API that reused the orchestration role needs its own role, and no platform goes back below 1.4. The CHANGELOG and `manage-the-platform.md` give the order that avoids each.
- A role under `/polyris-tasks/` is reachable by every pipeline of its platform: the path decides which roles pipelines may use, not which pipeline.
- An allowlist of the accounts `role=` may name is not built (Principle #18).
- ADR #140: the orchestration role is assumable by Step Functions of its account alone, and a deployer runs only `*-polyris-*` stacks and state machines, never the platform's. ADR #131: `polyris-up` checks before any change, uploads every artifact and verifies its template. ADR #132: a pipeline's resources are its state machine, log group and schedule.

## Alternatives

- **A role per pipeline**, written by `polyris-deploy`: least privilege per pipeline, and an author who writes IAM, which this decision removes. Rejected, as Airflow (MWAA), Dagster and Prefect also run pipelines under one shared role.
- **A permissions boundary with `iam:CreateRole` for authors:** a boundary policy every author's role must carry and every created role must have; one mistake in the boundary or its condition is an escalation, and each new task type widens it. Rejected for the named roles of §3.
- **A CloudFormation service role for pipeline stacks:** the stack's rights move from the author to a role CloudFormation assumes, but the author can pass that role to any stack of the name pattern, so the reach stays and the policy is harder to read.
- **A migration grant for one release:** the deploy policy of 1.4 passing and deleting `*-polyris-*-scheduler-role`, with `polyris-up` refusing while a role of that name was not the one `polyris-deploy` made, and 1.5 removing both. Rejected on 2026-11-29: a second breaking step in 1.5 and some 300 lines of code that served one release, for what the permissions of 1.3 the authors still hold already do.
- **ABAC on resource tags:** the tasks' resources are the user's own, untagged by polyris, and an author who can tag a resource could grant themselves access.
