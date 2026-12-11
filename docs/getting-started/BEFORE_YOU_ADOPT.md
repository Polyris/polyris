# Before your team adopts polyris

For whoever decides whether a team runs its pipelines on polyris: a short answer to each question, and where to read more.

## Does it fit your work?

polyris starts work that already has a place in AWS: Glue jobs, Lambda functions, ECS containers, Batch jobs, Athena queries, EMR steps and Step Functions state machines. It decides when each one starts, passes data between them, and keeps the run open for your decision when one fails.

It runs none of your Python: the body of a task in `dag.py` doesn't run in AWS. If your work is Python scripts, put them into a Lambda function, a Glue job or a container first ([task types](../features/DSL.md#task-types)).

[Assets](../features/ASSETS.md), which start a pipeline or a task once its data is there, are experimental: their API may change, and we don't recommend them for production.

## What happens when a task fails at night?

Once its retries are used up, the run waits for someone to restart the task, skip it, or mark it successful or failed. After 5 hours without a decision, the task fails.

The console shows it under the bell. polyris sends no email, chat message or page, so either someone looks at the console, or a script of yours [reads the notifications](../features/notifications.md#reading-notifications-programmatically).

## Which AWS account does it need?

One of its own, and not your organization's management account. Whoever deploys a pipeline can, through it:

- start the account's Glue jobs, Lambda functions, state machines and containers, and give a container any role made for containers;
- read and write the account's S3 and DynamoDB data, polyris's own records included;
- use any role in another account that trusts this one.

So let only people you trust with all of that deploy pipelines. The deploy policy itself cannot change IAM, or update or delete the platform's stack ([what an author can reach](../deployment/IAM_PERMISSIONS.md#what-a-pipeline-author-can-reach)).

Teams that must not reach each other's pipelines or data need a platform each, in separate accounts. The same goes for stages: dev and prod fit in one account, but it doesn't keep their authors apart. A task reaches data in another account with [a role there](../deployment/CROSS_ACCOUNT_ROLES.md).

polyris doesn't install in GovCloud or the China regions.

## Who gets which access?

| Who | What they need |
|---|---|
| Whoever installs, upgrades and removes the platform | Permissions close to an administrator's, for that time |
| Whoever deploys pipelines | The deploy policy that comes with the platform |
| Whoever runs pipelines and acts on failed tasks | A user of the console, with an email and a password. Every user sees everything and can do everything there |

[The exact permissions](../deployment/IAM_PERMISSIONS.md). What your security team will ask:

- **Is the console on the internet?** Yes, with its API, and sign-in, on by default, protects both. Without signing in, anyone who knows the address can read whether the platform is healthy, how many tasks ran today with which status, and how many pipelines there are, but no pipeline's name and none of its data.
- **Multi-factor sign-in?** It is off, and the console can't register an authenticator app ([security settings](../features/authentication.md#security-settings)).
- **Does the console call anyone else?** No. Beyond your platform it calls only Cognito, to sign users in.
- **Does anything leave your account?** Once a day the platform sends the polyris maintainers an anonymous ping: counts and fixed values, never a name, an ARN or the data of your pipelines. A new install turns it on, and `polyris-up --telemetry disable` or **Settings → Telemetry** turns it off ([what it sends](../reference/TELEMETRY.md)).

## Where is your data, and for how long?

Everything polyris stores is in your AWS account, encrypted at rest with keys that AWS owns. No setting takes a key of your own.

- **Runs and their tasks** are kept for a year and 90 days. The console lists the runs of the last 90 days, and finds an older one by its date.
- **What each task returned** is kept for a year, or until the same date runs again. Every user of the console and every pipeline author can read it, so let a task return the name of a secret or the path of a file, never a secret or personal data.
- **Backups** are off. `polyris-up --param EnablePitr=true` turns on point-in-time recovery for the runs and the list of pipelines; [the other tables have none](../deployment/INFRASTRUCTURE.md#dynamodb-tables-8).
- **When you remove polyris**, all of it is deleted. polyris exports nothing first, so [back up the tables](../how-to/manage-the-platform.md#remove-polyris) if you need the history.

The other kinds of data are in [How long data is kept](../deployment/INFRASTRUCTURE.md#how-long-data-is-kept).

## What does it cost?

About $2–4 a month for ten small pipelines that run once a day, and what AWS charges for the work your tasks start: [What polyris costs](COST.md).

## How large can it get?

A pipeline can have up to 2,000 tasks. That limit comes from simulated runs and AWS's quotas, not from a live run of that size ([every limit](../features/DSL.md#pipeline-limits)).

## What if a part of polyris fails?

polyris records each run in DynamoDB and checks the running ones again on a schedule, so a lost event makes a task late, by about 40 minutes at most, but doesn't lose it. What polyris can't repair shows under the bell in the console. How it works: [ARCHITECTURE.md](../architecture/ARCHITECTURE.md).

## How do you leave?

`polyris-destroy` removes a pipeline, and `polyris-down` the platform ([Remove polyris](../how-to/manage-the-platform.md#remove-polyris)). Your Glue jobs, functions, containers and queries stay as they are. The pipelines stop: you rebuild their schedules and the order of their tasks elsewhere.

## Versions, fixes and help

- **Who makes it.** polyris is open source under the [Apache License 2.0](../../LICENSE), and QuintaGroup maintains it.
- **Fixes**, security fixes included, come in the latest release only.
- **Upgrades** go one minor version at a time, for example from 1.3 to 1.4. `polyris-up` checks the platform before it changes anything, and by default a failed upgrade rolls itself back. A platform on 1.4 or newer can't go back below 1.4. The [CHANGELOG](../../CHANGELOG.md) says what each release breaks.
- **Questions and bugs** go to [GitHub Issues](https://github.com/Polyris/polyris/issues) or polyris@quintagroup.com. We promise no response time.
- **A vulnerability** is reported privately, as [SECURITY.md](../../SECURITY.md) says. We confirm it within three business days.
