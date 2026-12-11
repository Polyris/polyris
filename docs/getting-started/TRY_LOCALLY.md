# Try polyris without AWS

Write a pipeline, check it and simulate a run on your machine, in about five minutes. You need Python 3.11+ and no AWS account: nothing here creates or calls an AWS resource.

## 1. Install the CLI

```bash
curl -fsSL https://github.com/Polyris/polyris/releases/latest/download/install.sh | bash
```

If the installer says that `~/.local/bin` is not on your `PATH`, run the `export PATH=…` line it prints. It also suggests `polyris-up`, which installs polyris in AWS: you don't need it here.

## 2. Create a pipeline

```bash
polyris-init my-pipeline --local
cd my-pipeline
```

The folder holds one file, `dag.py`. Shortened, it reads:

```python
from polyris import DAG, task

with DAG(dag_id="my-pipeline", schedule="@daily", default_args={"retries": 0}) as dag:

    @task.sfn(arn="arn:aws:states:us-east-1:123456789012:stateMachine:my-pipeline-extract")
    def extract():
        pass

    @task.sfn(arn="arn:aws:states:us-east-1:123456789012:stateMachine:my-pipeline-transform")
    def transform():
        pass

    @task.sfn(arn="arn:aws:states:us-east-1:123456789012:stateMachine:my-pipeline-load",
              trigger_rule="all_success")
    def load():
        pass

    extract() >> transform() >> load()
```

- A **pipeline** is a `DAG` with a name and a schedule.
- A **task** points at work that already exists in AWS: here, three Step Functions state machines. Other decorators run a Lambda function, a Glue job, a container or a query. The ARNs are examples.
- `>>` sets the order.

In AWS, the task runs the resource it names, and the function's body never runs: your own code lives in that resource, such as a Lambda function, a Glue job or a container. On your machine, the mock run below calls the body in place of the AWS resource.

## 3. Check it and see the plan

```bash
polyris-validate        # ✅ Valid: dag.py
polyris-local           # the tasks in the order they run, and the checks
polyris-output --graph
```

The last command draws the pipeline:

```text
  DAG: my-pipeline
  Schedule: @daily
  Tasks: 3

  extract    → transform  → load
```

## 4. Simulate a run

```bash
polyris-local --mock
```

```text
▶️  Running: extract
   ✅ Success (100ms)
▶️  Running: transform
   ✅ Success (100ms)
▶️  Running: load
   ✅ Success (100ms)

📊 Result: ✅ 3 succeeded, ❌ 0 failed, ⏭️ 0 skipped
```

Now make a task fail. In `dag.py`, replace the `pass` of `transform` with an error:

```python
    def transform():
        """Transform extracted data."""
        raise RuntimeError("boom")
```

Run `polyris-local --mock` again:

```text
▶️  Running: extract
   ✅ Success (100ms)
▶️  Running: transform
   ❌ Failed: boom
▶️  Running: load
   ⏭️  upstream_failed: 1 upstreams failed
```

`load` needs `transform` to succeed, so it doesn't run. In AWS, the run does not go this far on its own: the failed task first waits for your decision ([Handle a failed task](../how-to/handle-a-failed-task.md)).

## Next steps

| I want to... | Go to |
|---|---|
| Install polyris and run a pipeline in AWS | [QUICKSTART.md](QUICKSTART.md) |
| Build a real pipeline, step by step | [FIRST_PIPELINE.md](FIRST_PIPELINE.md) |
| See every task type and parameter | [DSL.md](../features/DSL.md) |
| Test a pipeline in CI, with mocked outputs | [LOCAL_TESTING.md](../tools/LOCAL_TESTING.md) |
| Read more pipelines | [17 examples](../../examples/README.md), from one task to assets |
