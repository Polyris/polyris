# Manage the platform

How to upgrade polyris, change its settings, add users and stages, and remove it. Assumes you installed it with `polyris-up` ([QUICKSTART.md](../getting-started/QUICKSTART.md)). All options: [CLI.md](../reference/CLI.md#polyris-up).

## Upgrade

Install the newer polyris, then run `polyris-up` again:

```bash
curl -fsSL https://github.com/Polyris/polyris/releases/latest/download/install.sh | bash
polyris-up
```

It updates the stack in place and keeps its settings:

- **First, the checks.** They run before it uploads or changes anything ([what they may refuse](upgrade-to-1.4.md#what-the-checks-may-refuse)).
- **Nothing new?** It reports "already up to date".
- **A failed update** rolls itself back.
- **An older polyris** won't roll back a newer platform unless you pass `--allow-downgrade`. The `polyris-up` of 1.4 or newer never takes a platform on 1.4 or newer below 1.4 ([why](upgrade-to-1.4.md#no-way-back-below-14)).

Go one minor version at a time. If you are further behind, install the next one first: name its tag with `POLYRIS_REF`, as [Upgrade to 1.4](upgrade-to-1.4.md#steps) does.

When the release notes ask for it, add `--disable-rollback`. A failed update then keeps what it already changed instead of rolling back; fix the cause its events name and run the same command again.

If a change would replace or remove a DynamoDB table, S3 bucket, the Cognito user pool or the admin user, `polyris-up` lists it and asks before continuing. Without a terminal (CI) it stops unless you pass `--accept-data-loss`; `--yes` never covers data loss.

From 1.2: upgrade to 1.3 first, with the `polyris-up` of 1.3: follow [its guide](https://github.com/Polyris/polyris/blob/v1.3.2/docs/how-to/upgrade-1.2-to-1.3.md). From 1.3: follow [Upgrade to 1.4](upgrade-to-1.4.md).

## Change a setting

Set one template parameter and keep the rest:

```bash
polyris-up --param EnablePitr=true
```

`Namespace` and `Stage` can't be changed this way — they name every resource.

## Turn telemetry off

The platform sends one anonymous ping a day to the polyris maintainers ([what it sends](../reference/TELEMETRY.md)). Turn it off in the console, Settings → Telemetry, or with:

```bash
polyris-up --telemetry disable
```

`DO_NOT_TRACK=1` does the same for a `polyris-up` run without the flag. The setting written last wins, and `polyris-up` without the flag keeps it through upgrades. `polyris-up --telemetry enable` turns it back on.

`polyris-up --telemetry disable` is a full `polyris-up` run: when your polyris is newer than the platform, it upgrades the platform as well. To change only the setting, use Settings → Telemetry.

## Add console users

The first admin comes from `polyris-up --admin-email`. Add more in the AWS console (Cognito → user pool `<namespace>-<stage>-polyris-console` → **Create user**), or with the AWS CLI:

```bash
aws cognito-idp admin-create-user \
  --user-pool-id <CognitoUserPoolId stack output> \
  --username teammate@acme.com \
  --user-attributes Name=email,Value=teammate@acme.com Name=email_verified,Value=true
```

Cognito emails the temporary password. API and CI access: [authentication.md](../features/authentication.md).

> **Note:** `polyris-up --admin-email` on an existing stack replaces the admin user — the previous one is deleted. Use the steps above for extra users.

## Add a stage

Run `polyris-up` once per stage:

```bash
polyris-up --namespace acme --stage prod --admin-email you@acme.com
```

With several platforms in one region, name the one you mean: `polyris-up --stack acme-prod`. A new platform's stack name may not contain `-polyris-`, the form of a pipeline's stack. For pipelines, add the stage to `pipelines/config.py` ([PROJECT_STRUCTURE.md](../getting-started/PROJECT_STRUCTURE.md#stages)); then `polyris-deploy --stage prod`.

## Track costs

The resources in a polyris stack carry `polyris:` tags ([which, and what can't be tagged](../deployment/INFRASTRUCTURE.md#tags)). To split your AWS bill by them:

1. Sign in to the account that pays the bill: the management account, if you use AWS Organizations.
2. In the Billing and Cost Management console, open **Cost allocation tags**, select the `polyris:` keys and choose **Activate**. A key is listed once a resource carries it, which can take AWS up to 24 hours.
3. In Cost Explorer, group or filter by a tag: `polyris:stage` compares your stages, `polyris:component` the platform with your pipelines.

Most orchestration cost is state transitions of the platform's shared state machines, so it counts as `platform`. `polyris:pipeline` covers a pipeline's own state machine and log group.

## Install from AWS CloudShell

CloudShell already has your console credentials, so you need nothing on your machine. Its built-in Python is 3.9; install a newer one first:

```bash
sudo dnf install -y python3.11
```

CloudShell keeps only your home directory between sessions: after it restarts, run that command again before using `polyris-*`.

## Switch a stack created with `sam deploy`

`polyris-up` doesn't pick up stacks created with `sam deploy` on its own (they carry no `polyris:platform` tag); for their namespace it stops and prints the command to use:

```bash
polyris-up --stack myorg-dev
```

It keeps the stack's parameters, tags it, and from then on installs the UI itself — `ui/deploy.sh` is no longer needed for that stack.

## Recover an interrupted install

If an install stopped before CloudFormation started creating resources, run `polyris-up` again; it finishes the install. If the first create failed and rolled back, remove the stack with `polyris-down --stack <name>`, fix the cause shown in its events, and install again.

## Remove polyris

> **Warning:** deletion is permanent, and polyris exports nothing first. The run history goes with the platform.

To keep the run history, back up its tables. A DynamoDB backup stays in your account after its table is deleted, until you delete it:

```bash
aws dynamodb create-backup --table-name acme-dev-polyris-pipeline-tokens --backup-name acme-dev-runs       # runs, tasks, outputs
aws dynamodb create-backup --table-name acme-dev-polyris-task-events --backup-name acme-dev-timelines   # tasks' timelines
```

Before you go on, wait until `aws dynamodb list-backups` shows both as `AVAILABLE`. Restoring one makes a new table.

Then remove the pipelines and the platform:

```bash
cd hello-world && polyris-destroy      # each pipeline first, from its directory
polyris-down                           # then the platform
```

`polyris-down` refuses while pipelines are still deployed on the platform. CloudFormation can't delete the platform's schedule role while a scheduled pipeline's stack imports it.

Then it shows what it deletes and asks you to type the stack name:

- **The DynamoDB tables** (run history, pipeline registry), always.
- **The results bucket.** While it holds objects (the templates `polyris-deploy` uploads for large pipelines, each kept 30 days), `polyris-down` stops; re-run with `--delete-data`.

At the end it also deletes the artifacts bucket, when no other platform is left in the region.
