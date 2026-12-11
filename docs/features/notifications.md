# Notifications

When a task fails, waits for your [decision](../../GLOSSARY.md#decision), or polyris could not carry out part of a run, the console shows a notification under the bell in its header. polyris sends no alert outside the console: no email, no Slack message, no page. While the console is open, it also shows unread notifications as pop-ups and, if you allow it, new ones as your browser's notifications; the toggle at the top of the bell's panel turns those and the bell's badge off for you in this browser, and the panel's list stays. This page lists what makes a notification, how to act on one, and how to read them from a script.

## What triggers a notification

The console shows a notification for every event that needs your attention:

| Trigger | Notification kind |
|---------|-------------------|
| Task fails and retries are exhausted (or `retries=0`) | Decision required — the task is in `waiting_decision`, blocking downstream |
| Task's wait for its dependencies or assets reaches its limit (`orchestration_timeout`, or 7 days for `wait_for`) | Failure — the task is `failed` with the reason |
| polyris could not carry out part of a run, or did it late | Warning, named by its kind |

Successful runs make no notification: the console shows their status in the pipeline list.

### What each warning means

Point at a warning to read its full message: it names what it concerns and the cause.

| In the bell | `kind` | What happened | What to do |
|---|---|---|---|
| Coordination problem | `coordination` | polyris could not do something for a run: register the pipeline, stop a task's work, read an asset's record, or close the run. Often a permission is missing | Fix the cause in the message. If the run stays open, see [TROUBLESHOOTING](../operations/TROUBLESHOOTING.md) |
| Asset-scheduled run not started | `push` | An asset was ready, but the pipeline scheduled on it could not start | Fix the cause, then press **Run** for that date if the pipeline has not run |
| Wake-up was delayed | `sweeper` | Some tasks of the run started later than they could have, by about 40 minutes at most | Nothing: they have gone on |
| Pipeline step failed | `step` | A [direct step](DSL.md#direct-steps) failed. The run fails once its other tasks and steps have ended | Fix the cause in the message, then press **Run** for that date |
| Manual action kept the real output | `manual` | Someone skipped, stopped or marked a task by hand, but a real output for that date was already there | Nothing, if that output is right: the tasks after it read it |

## Where to see them

- **The bell icon in the console header**: its badge shows the unread count.
- **Click the bell** to open the list. **View** on a notification opens its run on the pipeline page.
- **One notification per run**: a run with five failed tasks shows once, and a task that waits for your decision outranks a failure of the same run.

Notifications refresh every 30 seconds.

The bell shows the failures and warnings of the last 48 hours, by when they happened, whatever the date of their run, and at most 10 notifications at a time, the open decisions first. A task that waits for your decision shows until you decide, with when it fails unless you do (by default 5 hours after its failure); while its run is paused, the pause holds that deadline. Reading or clearing a notification covers that one event: a later failure or decision request of the same run shows as new.

## When coordination itself is unhealthy

The **System** pill in the console header turns amber while task coordination or the console's own checks need attention. For example, the periodic check of waiting tasks has not reported for 15 minutes or could not finish one of its steps. Or asset events are not delivered, waiting tasks are more than 40 minutes behind their checks, or the console cannot reach DynamoDB. Waiting tasks may start late until it clears. The console shows a toast once for each new problem; click the pill for each problem's impact and fix ([TROUBLESHOOTING](../operations/TROUBLESHOOTING.md#the-system-pill-says-needs-attention)). Monitors read `checks.coordination.status` from `GET /api/health`.

## What to do with one

Open the run from the notification and click the task. [Handle a failed task](../how-to/handle-a-failed-task.md) shows how to find the cause and which action to choose: **Restart Task**, **Skip Task**, **Mark Successful**, **Mark Failed** or **Stop Task**.

Skip Task, Mark Successful, Mark Failed and Stop Task record the operator identity, timestamp and free-text reason on the task's synthetic-output marker, unless the task's real output is already there; Restart Task writes none (see [DATA_PASSING.md#xcommanuallyresolvederror--reading-the-marker-for-diagnostics](DATA_PASSING.md#xcommanuallyresolvederror--reading-the-marker-for-diagnostics) for what downstream tasks see).

## Reading notifications programmatically

For scripts and CI that poll for stuck runs without opening the console. `API_URL` is the platform stack's output `ConsoleApiUrl`, and [authentication.md](authentication.md#a-token-for-scripts) shows how to get `TOKEN`:

```bash
curl -s "$API_URL/api/notifications?limit=20&hours=4" -H "Authorization: Bearer $TOKEN"
```

Query params:
- `limit` — max rows (default 10, cap 50)
- `hours` — how far back to look (default 24, cap 168)

Response: `{"notifications": [{id, type, pipeline_name, task_name, pipeline_execution, error, date, finished_at, time_ago}], "count": 3}`; `count` is the number of notifications in this answer. `type` is `failure`, `decision_required` or `warning`; a warning also has a `kind`, and a decision request a `deadline`. Poll every 30-60s; each notification is idempotent (same event returns the same row).

## Related

- [DSL.md#trigger-rules](DSL.md#trigger-rules) — how `waiting_decision` and `all_done` interact with a manual action
- [DATA_PASSING.md#xcommanuallyresolvederror--reading-the-marker-for-diagnostics](DATA_PASSING.md#xcommanuallyresolvederror--reading-the-marker-for-diagnostics) — downstream visibility of a manual action
