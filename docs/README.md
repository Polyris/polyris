# polyris Documentation

polyris runs scheduled data pipelines in your AWS account. You describe a pipeline in Python: which Glue jobs, Lambda functions, containers or queries to run, in what order and when. AWS Step Functions runs them, so there is no server to keep running. When a task fails, its run waits for you to restart it, skip it or mark it done in the web console, and goes on from there.

Where to start:

- **[Try it without AWS](getting-started/TRY_LOCALLY.md)**: write a pipeline and simulate a run on your machine, in five minutes.
- **[Install it in AWS](getting-started/QUICKSTART.md)**: from an empty account to a first run, in about 20 minutes.
- **[Write your first real pipeline](getting-started/FIRST_PIPELINE.md)**: two functions of your own, a schedule, and a failure to fix, step by step.
- **[Decide for your team](getting-started/BEFORE_YOU_ADOPT.md)**: what happens when a task fails at night, the AWS account it needs, who can do what, where your data is, versions and help.

[What it costs](getting-started/COST.md): about $2–4 a month for ten small daily pipelines. The words these docs use: [GLOSSARY.md](../GLOSSARY.md).

## Getting started

| Document | What you get |
|----------|---------|
| [TRY_LOCALLY.md](getting-started/TRY_LOCALLY.md) | Write a pipeline, check it and simulate a run on your machine, in five minutes |
| [QUICKSTART.md](getting-started/QUICKSTART.md) | Install polyris in your AWS account and run a first pipeline, in about 20 minutes |
| [FIRST_PIPELINE.md](getting-started/FIRST_PIPELINE.md) | A tutorial: your own work in a daily pipeline, data passed between tasks, a failed task fixed |
| [PROJECT_STRUCTURE.md](getting-started/PROJECT_STRUCTURE.md) | Keep several pipelines and stages together, and deploy them from CI |
| [COST.md](getting-started/COST.md) | What AWS charges per task, what an idle platform costs, and how to estimate your bill |
| [BEFORE_YOU_ADOPT.md](getting-started/BEFORE_YOU_ADOPT.md) | Deciding for a team: failures at night, the AWS account, who can do what, your data, limits, versions and help |

## How-to guides

| Document | Question it answers |
|----------|---------------------|
| [handle-a-failed-task.md](how-to/handle-a-failed-task.md) | A task failed: how do I find the cause, and should I restart it, skip it or mark it successful? |
| [configure-retries.md](how-to/configure-retries.md) | How do I set retries, backoff and jitter for a task? |
| [schedule-and-redeploy.md](how-to/schedule-and-redeploy.md) | When does the first run fire? How do I pause a schedule? What happens to running runs when I redeploy? |
| [LOCAL_TESTING.md](tools/LOCAL_TESTING.md) | How do I check a pipeline and simulate its runs in my tests and in CI? |
| [give-a-task-a-role-of-its-own.md](how-to/give-a-task-a-role-of-its-own.md) | How do I give one task rights the shared task role lacks, in the platform's account or another? |
| [manage-the-platform.md](how-to/manage-the-platform.md) | How do I upgrade polyris, change a setting, add users or a stage, or remove it? |
| [upgrade-to-1.4.md](how-to/upgrade-to-1.4.md) | How do I move a platform from 1.3 to 1.4, and who does what? |
| [REGISTRATION.md](features/REGISTRATION.md) | A deployed pipeline is missing from the console: how do I register it? |

## Features

| Document | Description |
|----------|-------------|
| [DSL.md](features/DSL.md) | Everything a `dag.py` can say: schedules, the seven task types with examples, trigger rules |
| [DATA_PASSING.md](features/DATA_PASSING.md) | How a task reads the result of the one before it and sends its own, for each task type |
| [ASSETS.md](features/ASSETS.md) | Start a pipeline, or a task, when the data it needs is there |
| [notifications.md](features/notifications.md) | What the bell in the console shows, and how to read it from a script |
| [authentication.md](features/authentication.md) | Who can sign in to the console, and how a script gets a token |

## Operations

| Document | Description |
|----------|-------------|
| [UI.md](operations/UI.md) | Find your way in the console: start, pause and stop runs, act on tasks, read why a task waits |
| [TROUBLESHOOTING.md](operations/TROUBLESHOOTING.md) | Search for the message you see: what it means, what to check and how to fix it |
| [API.md](operations/API.md) | Every route of the REST API, with its parameters and answers |

## Reference

| Document | Description |
|----------|-------------|
| [CLI.md](reference/CLI.md) | Every `polyris-*` command and its options |
| [CONFIGURATION.md](reference/CONFIGURATION.md) | The file that tells the commands your stages, namespaces and roles |
| [TELEMETRY.md](reference/TELEMETRY.md) | What the daily ping sends, when, and how to turn it off |
| [GLOSSARY.md](../GLOSSARY.md) | What run, asset, stage, decision and the other words mean |

## Deployment

| Document | Description |
|----------|-------------|
| [INFRASTRUCTURE.md](deployment/INFRASTRUCTURE.md) | Every resource polyris creates in your account, and where your data and logs are |
| [IAM_PERMISSIONS.md](deployment/IAM_PERMISSIONS.md) | Who needs which permissions to install, deploy, operate and remove, and what an author can reach |
| [CROSS_ACCOUNT_ROLES.md](deployment/CROSS_ACCOUNT_ROLES.md) | Run tasks in other AWS accounts |

## Architecture

| Document | Description |
|----------|-------------|
| [ARCHITECTURE.md](architecture/ARCHITECTURE.md) | How polyris decides what runs next, and what happens when a part of it fails |

## Contributing

| Document | Description |
|----------|-------------|
| [CONTRIBUTING.md](../CONTRIBUTING.md) | Set up a checkout and send a change |
| [DEVELOPMENT.md](tools/DEVELOPMENT.md) | Tests, checks, CI, and how the console is built |
| [FROM_SOURCE.md](deployment/FROM_SOURCE.md) | Deploy polyris from a checkout |
| [BACKEND.md](architecture/BACKEND.md) | The console API and its tables |
| [RELEASE.md](deployment/RELEASE.md) | Release process and the platform archive `polyris-up` installs |
| [AGENTIC_WORKFLOW.md](tools/AGENTIC_WORKFLOW.md) | The coding-agent workflow and its guards |
| [Design decisions](decisions/README.md) | Why the code is the way it is: the ADRs in force |
| [TRADEMARK.md](reference/TRADEMARK.md) | Trademark and branding policy |
