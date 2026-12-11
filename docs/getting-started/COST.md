# What polyris costs

polyris itself is free and open source. You pay AWS for what it uses in your account, and almost all of that is charged per task that runs: there is no server to keep on between runs.

A small deployment, 10 pipelines that run once a day with about 10 tasks each, costs **about $2–4 a month** for orchestration: $1.20 for the runs, and the rest is room for retries, the console, logs and storage.

## What a run costs

| Part | What you pay for | Cost |
|---|---|---|
| Step Functions | about 14 state transitions per task and 6 per run, at $0.025 per 1,000 | $0.00035 per task |
| DynamoDB | reads and writes of the run's and its tasks' rows | $0.00003 per task |
| Lambda | the functions that decide when each task starts | under $0.00001 per task |

Together, **about $0.40 per 1,000 tasks**. To estimate your own bill, multiply the tasks you run in a month by $0.0004. If your runs have only a few tasks each, add $0.00015 per run.

| Deployment | Tasks a month | Runs cost, a month |
|---|---|---|
| 10 pipelines, daily, 10 tasks each | 3,000 | $1.20 |
| 100 pipelines, daily, 20 tasks each | 60,000 | $24 |
| 50 pipelines, hourly, 10 tasks each | 360,000 | $144 |

**What changes the number:**

- **Retries and restarts.** Each one costs about as much as the task's first attempt.
- **Dependencies.** A task adds one transition for each upstream task it reads.

**What doesn't:** how long a task takes. A task that waits an hour for its Glue job, for its data or for your decision costs about the same as one that takes a minute.

## What it costs when nothing runs

About $0.10 a month: a Lambda function checks for late tasks every five minutes. On top of that come storage in DynamoDB and S3, CloudWatch Logs, and the requests of an open console. They are small for most deployments, and they grow with your run history and traffic.

[Point-in-time recovery](../how-to/manage-the-platform.md#change-a-setting) of the tables is off by default; AWS charges for it by the size of the tables.

## With the AWS Free Tier

If your AWS account is new, its [Free Tier credits](https://aws.amazon.com/free/) should cover a small polyris deployment for the first months. In any account, one small daily pipeline costs next to nothing: AWS gives a number of Step Functions transitions free each month. Your tasks' own work uses the same credits.

## What is not in these numbers

Your tasks' own work: the Glue jobs, Lambda functions, containers, queries and state machines that your pipelines start. AWS bills them as it does without polyris, and polyris adds nothing on top.

## See what you pay

Every stack of polyris carries `polyris:` tags, so AWS Cost Explorer can show the cost of each installation and stage: [Track costs](../how-to/manage-the-platform.md#track-costs).

*These are estimates at AWS list prices in us-east-1 as of November 2026, without the AWS Free Tier. The per-task numbers come from runs measured on polyris's test stand. Check the AWS pricing pages for current prices.*
