# Upgrade to 1.4

How to move a platform from 1.3 to 1.4, in the order that breaks no deploy. From 1.4 on, an upgrade is one command: [Manage the platform](manage-the-platform.md#upgrade).

## What changes

1.4 splits the work between two people:

- **The infrastructure engineer** installs and updates the platform with `polyris-up`, and is the only one who creates IAM roles.
- **Pipeline authors** deploy with `polyris-deploy` under a managed policy that the platform now creates, `<namespace>-<stage>-polyris-deploy-policy`. It cannot create or change an IAM role or policy.

Every scheduled pipeline starts with one schedule role of the platform instead of a role of its own.

## Steps

Do them in this order: a 1.3 `polyris-deploy` under the new policy can't create a scheduler role, and a 1.4 `polyris-deploy` can't schedule a pipeline on a 1.3 platform.

1. **Update the platform.** Install polyris 1.4.0 and run `polyris-up`. Its checks run first; fix what they list ([below](#what-the-checks-may-refuse)) and run it again.

   ```bash
   curl -fsSL https://github.com/Polyris/polyris/releases/latest/download/install.sh | POLYRIS_REF=v1.4.0 bash
   polyris-up
   ```

   At its end it prints the deploy policy, and the order of the next steps:

   ```text
   ⚠ Pipeline authors need the new deploy policy: attach acme-dev-polyris-deploy-policy (arn:aws:iam::123456789012:policy/acme-dev-polyris-deploy-policy) to their role or CI role, next to the permissions they hold now.
   ```

2. **Attach the deploy policy** to every pipeline author's role and to each CI role that deploys pipelines. Keep the policy they hold now attached for the moment, so that no `polyris-deploy` of 1.3 breaks:

   ```bash
   aws iam attach-role-policy --role-name pipeline-deployer --policy-arn arn:aws:iam::123456789012:policy/acme-dev-polyris-deploy-policy
   ```

3. **Move the authors to polyris 1.4.0:** each author installs it as in step 1, and each CI job pins it.
4. **Redeploy each scheduled pipeline** with polyris 1.4.0, while its author still holds the old policy, or under your own credentials.

   - The redeploy moves its schedule to the platform's schedule role and deletes the pipeline's own scheduler role, which the deploy policy may not do.
   - A `polyris-destroy` of such a pipeline deletes that role too, and needs the same permissions.
   - If you redeploy them all yourself, detach the old policy right after step 3.

5. **Detach the old policy**, the one written for earlier releases. Until then, an author can still create any role named `*-polyris-*-scheduler-role`, at any path, with any trust and policy.

   Then review what it could have made. Each role this lists must have the path `/` and be held by a pipeline stack:

   ```bash
   aws iam list-roles --query "Roles[?contains(RoleName, '-polyris-') && ends_with(RoleName, '-scheduler-role')].[Path,RoleName]" --output text
   aws cloudformation describe-stack-resources --physical-resource-id <role name>
   ```

   The list covers every platform of the account. Delete a role that no stack holds: a redeploy under the deploy policy alone left it behind, or somebody planted it. Detach its managed policies first. Its CloudTrail events (`CreateRole`, `PutRolePolicy`, `AttachRolePolicy`, `UpdateAssumeRolePolicy`) say who made it.

   Roles under `/polyris-tasks/` are yours alone, so delete any you did not create:

   ```bash
   aws iam list-roles --path-prefix /polyris-tasks/ --query "Roles[].RoleName" --output text
   ```

The pipelines keep running all along.

**If a scheduled pipeline is redeployed too late**, after the old policy is gone, it leaves its own scheduler role behind for the review above. Two things can then fail ([TROUBLESHOOTING.md](../operations/TROUBLESHOOTING.md)):

- if that redeploy fails, CloudFormation cannot roll its schedule back;
- while the pipeline's stack still holds that role, `polyris-destroy` stops in `DELETE_FAILED`.

Make the move with `polyris-up`: a `sam deploy` from a checkout skips its checks. A task whose `role=` names a role of the platform's account outside the path `/polyris-tasks/` stops the update until it is fixed ([below](#what-the-checks-may-refuse)).

## What the checks may refuse

`polyris-up` stops before it changes anything and prints what to fix. Fix it, then run `polyris-up` again.

| It says | Fix |
|---|---|
| `… runs v1.2.x, and polyris 1.4.0 upgrades a platform from 1.3 only.` | Upgrade to 1.3 first: install polyris 1.3, run its `polyris-up` ([its guide](https://github.com/Polyris/polyris/blob/v1.3.2/docs/how-to/upgrade-1.2-to-1.3.md)), then run this one |
| `N task(s) of deployed pipelines run as a role of this account outside /polyris-tasks/, which polyris 1.4.0 refuses:` and a line per task | Create each role again under `/polyris-tasks/` with the same trust and permissions: IAM can't move one, and `polyris-up` prints the command. Point the task's `role=` at the new ARN. Redeploy the pipeline with `polyris-deploy` 1.3, the platform's version: 1.4 deploys a scheduled pipeline only to a platform of 1.4 ([give-a-task-a-role-of-its-own.md](give-a-task-a-role-of-its-own.md)) |
| `polyris-up may not call <action> on <resource>, which its checks before any change need.` | Grant the action to the role that runs `polyris-up` ([IAM_PERMISSIONS.md](../deployment/IAM_PERMISSIONS.md#the-checks-before-any-change)) |
| `N deployed pipeline(s) have a dag_id that polyris 1.4.0 reserves for the platform:` and a line per pipeline | A platform of 1.4 starts no pipeline named like one of its state machines, and its update fails on a pipeline that exports `<namespace>-<stage>-polyris-schedule-role-arn`, its own export. Destroy the pipeline with `polyris-deploy --destroy` and deploy it under another `dag_id` |
| `Could not read the task specs of pipeline <name>: …` | Redeploy that pipeline |

## No way back below 1.4

Once a platform runs 1.4 or newer, the `polyris-up` of 1.4 or newer installs no release below 1.4 over it, with or without `--allow-downgrade`. Its scheduled pipelines start with the platform's schedule role, which an older release does not have.

Don't run an older `polyris-up` with `--allow-downgrade`: it does not know this. CloudFormation stops it only once a scheduled pipeline has been redeployed on 1.4, since it keeps the role's export while a pipeline's stack imports it.

A failed update to 1.4 rolls itself back to 1.3 as any failed update does.
