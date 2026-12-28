# Test a pipeline locally

Check and simulate a pipeline on your machine, without AWS: `polyris-local` from the shell, `polyris.local` from your tests.

## Quick start

No pipeline yet? [Try polyris without AWS](../getting-started/TRY_LOCALLY.md) creates one.

```bash
cd my-pipeline/

polyris-local             # dry run — execution plan + validation
polyris-local --validate  # exit 0 if valid, 1 if not
polyris-local --mock      # simulate execution with mock results
```

All commands read `dag.py` in the current directory. Use `--file other.py` to target a different file.

---

## Commands

### Dry run (default)

Shows DAG configuration, execution order, and validation result. Nothing is created or modified.

```bash
polyris-local
polyris-local --dry-run --asl   # also print generated Step Functions JSON
```

### Validate

Checks for placeholder ARNs, tasks that depend on each other in a circle, trigger rule errors, and ASL structural validity.
Exits 0 if valid, 1 if not. It also prints the warnings that `polyris-validate` gives for a pipeline; they don't change the exit code.

```bash
polyris-local --validate
```

In CI, use [`polyris-validate --all`](../reference/CLI.md#polyris-validate): it checks the pipelines of every folder in the current one, and checks them against each other, while `polyris-local` reads one file and its last `DAG`.

### Mock execution

Runs the pipeline's tasks in dependency order, each by calling its decorated Python function without arguments, and applies the trigger rules (`all_success`, `all_done`, …). A `GlueTask`, `LambdaTask`, `AthenaTask` or `ECSTask` step has no function to call, so it succeeds whenever it runs. No AWS service is called. Exits 1 if a task fails, else 0: a task its trigger rule skips is no failure.

```bash
polyris-local --mock
```

---

## Python API

The same functions, for your tests. Install polyris into your test environment (the CLI's own environment is separate):

```bash
pip install "polyris @ https://github.com/Polyris/polyris/archive/refs/tags/v1.4.2.tar.gz"
```

Then, from the pipeline folder:

```python
from polyris.local import validate, dry_run, run
from dag import dag          # dag.py in this folder

result = validate(dag, verbose=False)
# {'valid': True, 'errors': [], 'warnings': [], 'info': {'dag_id': ..., 'task_count': 2, 'schedule': '@daily'}}

result = dry_run(dag, show_asl=False, show_mermaid=True)
# returns the same dict as validate()

result = run(dag, mock=True)
result = run(dag, mock=True, task_mocks={'extract': {'records': 100}})   # by the id of a task or a step
```

### `ExecutionResult`

```python
result = run(dag, mock=True)

result.dag_id        # 'my-pipeline'
result.status        # 'success', 'failed', or 'partial'
result.duration_ms   # 210
result.task_results  # List[TaskResult]
result.summary()     # '✅ 2 succeeded, ❌ 0 failed, ⏭️ 0 skipped'

for t in result.task_results:
    print(f"{t.task_id}: {t.status} ({t.duration_ms}ms)")
```

---

## Testing pattern

The tests run with pytest, which polyris does not install: `pip install pytest`.

```python
# test_my_pipeline.py, next to dag.py
from polyris.local import validate, run
from dag import dag

def test_valid():
    result = validate(dag, verbose=False)
    assert result['valid'] is True

def test_mock():
    result = run(dag, mock=True)
    assert result.status == 'success'
```

---

## Trigger rule note

`run(dag, mock=True)` evaluates each trigger rule with the same code as a deployed run, so it records `skipped` or `upstream_failed` where a deployed run does, and fails a task whose rule it does not know. It is still a plain Python loop: a failed task does not retry or wait for a decision, and every skip in it counts as a rule's skip. A green mock run does not guarantee the same behaviour in AWS. What each trigger rule does: [DSL.md → Trigger rules](../features/DSL.md#trigger-rules).
