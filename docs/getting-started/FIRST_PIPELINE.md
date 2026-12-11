# Your first real pipeline

In this tutorial you build a small daily pipeline over two Lambda functions of your own, pass data between them, put it on a schedule, and handle a failure. It takes about 20 minutes.

You need polyris installed in your AWS account ([QUICKSTART.md](QUICKSTART.md)) and access to the AWS console of that account. The two functions cost next to nothing to run, and the last step cleans up.

## 1. Create the work

polyris runs resources that already exist, so start with two Lambda functions. In the AWS console, open **Lambda** in the region of your platform and choose **Create function** twice. For each one, give the name below, pick a Python runtime, and create it. Then replace its code and press **Deploy**.

`orders-extract` returns the orders of a day:

```python
def lambda_handler(event, context):
    date = event["current_date"]
    orders = [{"id": 1, "amount": 40}, {"id": 2, "amount": 75}]
    print(f"{len(orders)} orders for {date}")
    return {"orders": orders}
```

`orders-report` adds them up:

```python
def lambda_handler(event, context):
    orders = event["upstream"]["extract"]["output"]["orders"]
    total = sum(order["amount"] for order in orders)
    return {"date": event["current_date"], "orders": len(orders), "total": total}
```

Two keys of `event` come from polyris:

- `current_date` is the run's date. Every task of a run gets the same one.
- `upstream` holds what the tasks before this one returned, by task name. That suits small results like these. For real data, write a file to S3 and return its path ([Size limits](../features/DATA_PASSING.md#size-limits)).

## 2. Write the pipeline

Make a folder `orders-daily` with a file `dag.py`:

```python
from datetime import timedelta

from polyris import DAG, task

with DAG(
    "orders-daily",
    schedule="cron(0 6 * * ? *)",  # every day at 06:00 UTC
    default_args={"retries": 1, "retry_delay": timedelta(minutes=1)},
) as dag:

    @task.lambda_function(function_name="orders-extract")
    def extract():
        return {"orders": [{"id": 1, "amount": 10}]}

    @task.lambda_function(function_name="orders-report")
    def report():
        return {"orders": 1, "total": 10}

    extract() >> report()
```

- Each task names the function it runs. The Python name, `extract`, is the task's name, and the key its dependants find it under.
- The bodies run only in a simulated run on your machine, where they stand in for the real work. In AWS, the Lambda functions run.
- `default_args` applies to every task: one retry, a minute after the failure.

Check it from the folder:

```bash
polyris-validate -v
polyris-local --mock
```

## 3. Deploy and run it

```bash
polyris-deploy
```

Open the polyris console, whose address `polyris-deploy` prints, find `orders-daily` and press **Run**. The dialog shows the run's input, with today's date:

```json
{"current_date": "2026-12-11"}
```

Confirm it. Both tasks turn green within seconds. Click `report` and open **Input / Output**: the input holds what `extract` returned, and the output is the report:

```json
{"date": "2026-12-11", "orders": 2, "total": 115}
```

To run another day, press **Run** again and change `current_date`.

## 4. Know when it runs next

The pipeline is already on its schedule: `polyris-deploy` created it. The next run starts at 06:00 UTC, with that day's date.

A pipeline that processes yesterday's data reads `event["previous_date"]` instead of `event["current_date"]`. A Glue job or a container gets only the run's date, and takes a day off itself. All the forms of the date: [Date variables](../features/DSL.md#date-variables).

> **Coming from Airflow:** a scheduled run's date is the day it starts, not the start of the data interval. The run of 06:00 on 11 December is dated 11 December.

## 5. Break it, and fix it

In the Lambda console, make this the first line of the function `orders-report`, and press **Deploy**:

```python
def lambda_handler(event, context):
    raise ValueError("the amount column is missing")
```

Press **Run** in polyris. `report` fails, retries once after a minute, and then waits for you: the bell in the header shows it. Click the task. **Details** shows the error. You have 5 hours to decide; after that the task fails, and you can still restart it.

Now remove the line in the Lambda console and press **Deploy** there again. In polyris, open the task's **Actions** tab and choose **Restart Task**. `report` runs again and succeeds, and the run completes. `extract` did not run twice.

What the other actions do: [Handle a failed task](../how-to/handle-a-failed-task.md).

## 6. Use your own work

Add a task for a job you already have, and run `polyris-deploy` again: polyris reads `dag.py` only then. For a Glue job:

```python
    @task.glue_job(job_name="my-orders-job")
    def load():
        pass

    extract() >> report() >> load()  # in place of the last line
```

The job gets the run's date as an argument. In its script:

```python
import sys

from awsglue.utils import getResolvedOptions

args = getResolvedOptions(sys.argv, ["POLYRIS_RUN_DATE"])
date = args["POLYRIS_RUN_DATE"]
```

For work in the platform's own account and region, you normally set up no permissions: polyris may start your Lambda functions, Glue jobs, ECS and Batch tasks, Athena queries, EMR steps and state machines. Each type has its own way to receive the date, pass data, stop and log: [Task types](../features/DSL.md#task-types) shows each with an example. Work in another account, or on data the platform may not read: [Give a task a role of its own](../how-to/give-a-task-a-role-of-its-own.md).

## 7. Clean up

```bash
polyris-destroy
```

It stops the pipeline's runs and removes its stack, its schedule and its entry in the console. polyris keeps the rows of past runs until they expire.

Then delete the two functions in the Lambda console. Lambda created a role and a log group for each, which stay: delete them in IAM (`orders-extract-role-…`, `orders-report-role-…`) and CloudWatch (`/aws/lambda/orders-extract`, `/aws/lambda/orders-report`).

## Next steps

| I want to... | Go to |
|---|---|
| Choose a task type, and see an example of each | [DSL.md](../features/DSL.md#task-types) |
| Pass data from a Glue job or a container | [DATA_PASSING.md](../features/DATA_PASSING.md) |
| Choose retries for a kind of failure | [configure-retries.md](../how-to/configure-retries.md) |
| Keep pipelines in a repository, with CI | [PROJECT_STRUCTURE.md](PROJECT_STRUCTURE.md) |
| Read a pipeline over several services | [The daily-analytics example](../../examples/08_composite_example/dag.py) |
