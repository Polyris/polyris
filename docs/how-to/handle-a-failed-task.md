# Handle a failed task

A task failed, and its run is waiting for you. This guide shows how to find the cause, choose what happens next, and let the run go on.

## What happens when a task fails

1. polyris retries the task, if you set `retries` ([configure-retries.md](configure-retries.md)).
2. After the last retry, the task stops at **Needs decision** (`waiting_decision`). Tasks that don't depend on it keep running; its dependants wait.
3. The bell in the console's header shows it. polyris sends no alert outside the console ([notifications.md](../features/notifications.md)).
4. You decide. If nobody does within 5 hours (the platform's default), the task fails, and its dependants' [trigger rules](../features/DSL.md#trigger-rules) decide what they do. You can still restart it then.

A failed task never reruns the tasks before it: what succeeded stays done.

## 1. Find the cause

Click the bell, then the arrow (**View**) on the notification, and click the task in the graph.

- **Details** shows the **Error**.
- **AWS Console**, on the same tab, links to the task's execution in Step Functions: click `run_task`. The logs are with the service that did the work: CloudWatch for a Lambda function or a container, the job run for Glue.
- **Input / Output** shows what the task read from its upstream tasks.
- **History** shows the first start and each automatic retry with its time, since the last restart.

If the error names a permission or a missing resource, see [Task fails immediately](../operations/TROUBLESHOOTING.md#task-fails-immediately).

## 2. Fix it, if it needs a fix

| What was wrong | What to do |
|---|---|
| A service was down, or a quota was reached | Nothing: restart the task once it is back |
| The code of the Glue job, Lambda function or container | Deploy your fix of that resource, then restart the task: it runs the resource as it is now |
| The pipeline file, `dag.py` | A run keeps the version of `dag.py` it started with, so a restart would repeat the old one. Run `polyris-deploy`, then choose **Run from Here** in the task's **Actions** tab: it starts a new run, for the same date, of this task and the ones after it. Then **Stop** the old run |

## 3. Choose an action

Open the task's **Actions** tab:

| Action | Choose it when | What happens next |
|---|---|---|
| **Restart Task** | The cause is gone | The task waits for its upstream tasks and data again, then runs, with all its retries. Its dependants keep waiting for it |
| **Skip Task** | This run doesn't need the task | The task is `skipped`, and its dependants run as after a success |
| **Mark Successful** | The work is done, and you checked it: the file or the table is there | The task is `success`, its dependants run, and the data in its `outlets` counts as produced |
| **Mark Failed** | The failure is real, and the run should not go on from here | The task is `failed`. Dependants that need its success end `upstream_failed`, and cleanup tasks (`all_done`, `one_failed`) run |
| **Stop Task** | The task is still running and does the wrong thing | Its work stops, and it ends `stopped`. Its dependants count that as a failure |

Each action asks you to confirm; then the run goes on by itself.

> **Note:** a task that was skipped or marked successful has no output of its own. A dependant that reads it with `xcom.get` gets an `XComManuallyResolvedError` by default, unless an earlier run of the same date stored a real output ([what it can do about it](../features/DATA_PASSING.md#xcommanuallyresolvederror--reading-the-marker-for-diagnostics)).

## If the task has already failed for good

Nobody decided in time, someone marked it failed, or it never started, for example because the data it waits for did not come in time. Its dependants ended `upstream_failed`. To run the rest after all:

- **Restart the task with its dependants.** Choose **Restart Task** and tick *Also rerun the dependants its failure or stop decided*. A cleanup task that already ran does not run again.
- **Go on without it.** Choose **Skip Task** or **Mark Successful** (a stopped task offers only the second), then **Restart Task** on each dependant, with the same box ticked.

Both work after the run has ended, for about nine months from its start.

## From a script

Every action has a route in the REST API, for example `POST /api/task-restart`: [API.md](../operations/API.md). The same API lists what waits for a decision: [Reading notifications programmatically](../features/notifications.md#reading-notifications-programmatically).
