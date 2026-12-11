# Telemetry

What your polyris platform sends to the polyris maintainers, when, and how to turn it off. The platform sends one anonymous ping a day. It holds counts and fixed values, never a name, an ARN, an account id or any data of your pipelines. In the console, **Settings → Telemetry** shows the last ping as it was sent, and the next one.

## Turn it off

Use either of these. The setting you write last wins.

- **In the console:** Settings → Telemetry, then switch off **Send the daily ping**.
- **With `polyris-up`:** `polyris-up --telemetry disable`, or run `polyris-up` with `DO_NOT_TRACK=1` set. A `--telemetry` flag in the command wins over `DO_NOT_TRACK`.

`polyris-up --telemetry enable` and the console switch turn it back on. `polyris-up` without the flag keeps the setting you chose, through every upgrade.

When the setting is off, the platform sends nothing: not even a note that it is off.

## When the platform sends

- A new install with `polyris-up` turns telemetry on and prints what is sent, where, why and how to turn it off. The same happens at the first upgrade to a version with telemetry. Nothing asks you to confirm.
- The first ping goes no earlier than 24 hours after that, so you have time to turn it off.
- After that, the platform's sweeper sends one ping per UTC day while the setting is on.
- A platform deployed without `polyris-up` (`sam deploy` from a checkout) has no setting. It sends nothing until someone turns telemetry on in its console.

`polyris-up`, `polyris-deploy` and the console never contact the receiver. Nothing is sent from your computer or your browser.

## Where the ping goes

The ping is an HTTPS `POST` of JSON, at most 4 KB, to the receiver the polyris maintainers run. The address is built into each release. No setting or stack parameter changes it. The receiver stores no IP address.

## What the ping holds

Schema version 1. Every field:

| Field | Value |
|---|---|
| `schema_version` | `1` |
| `installation_id` | A random UUID, made the first time telemetry is turned on. An upgrade never changes it. It links the pings of one platform and nothing else |
| `version` | The platform's polyris version, e.g. `1.5.0` |
| `aws_region` | The platform's AWS region, e.g. `eu-central-1` |
| `installed_at` | The day the platform was installed (UTC), e.g. `2026-11-20`: the day its stack was created |
| `first_success_at` | The day of the first successful run a ping counted (UTC), or `null`. On a platform that is only upgraded, or whose telemetry was off for a while, it is the first success counted after that |
| `pipelines` | The number of pipelines |
| `tasks_per_pipeline` | `median` and `max` of the tasks per pipeline, wrapper steps included |
| `schedules` | The number of pipelines by schedule: `hourly`, `daily`, `weekly`, `monthly`, `event` (started by an asset), `manual` (no schedule, or `@once`), `other` (any other schedule, e.g. `rate(6 hours)`). The seven add up to `pipelines` |
| `tasks_by_type` | The number of tasks by type: `sfn`, `lambda`, `glue`, `ecs`, `athena`, `emr`, `batch`. A wrapper step (`LambdaTask`, `GlueTask`, `ECSTask`, `AthenaTask`) counts as a task of its type; any other step of `polyris.steps`, such as an HTTP call or a wait, counts in neither field |
| `runs_24h` | The runs that started on the UTC day before the ping, by their status when it is sent: `running`, `success`, `failed`, `aborted` |
| `features` | `true` or `false` for each: `assets` (a task has `outlets`), `wait_for` (a task has `wait_for`), `push` (a pipeline is scheduled on an asset), `backfill` (a run of that day was started by the platform's `bulk-backfill` state machine, `triggered_by` = `backfill`) |

An example:

```json
{
  "schema_version": 1,
  "installation_id": "3f2c1a4e-8b7d-4c6e-9a1f-2d3b4c5e6f70",
  "version": "1.5.0",
  "aws_region": "eu-central-1",
  "installed_at": "2026-11-20",
  "first_success_at": "2026-11-21",
  "pipelines": 12,
  "tasks_per_pipeline": {"median": 4, "max": 17},
  "schedules": {"hourly": 1, "daily": 8, "weekly": 1, "monthly": 0, "event": 1, "manual": 1, "other": 0},
  "tasks_by_type": {"sfn": 1, "lambda": 30, "glue": 4, "ecs": 2, "athena": 3, "emr": 0, "batch": 0},
  "runs_24h": {"running": 1, "success": 48, "failed": 2, "aborted": 0},
  "features": {"assets": true, "wait_for": true, "push": false, "backfill": false}
}
```

## What the console shows

Settings → Telemetry shows:

- the switch, and the installation id;
- the last ping: when it was sent, the receiver's answer, and the JSON it carried, as sent (indented for reading);
- the next ping: the JSON it would carry if it were built now for its time, with the runs recorded so far; while telemetry is off, as it would be sent now.

The platform keeps only the last ping. If the receiver does not take a ping, the console shows the answer, and the platform tries again the next UTC day. A ping that fails raises no warning in the bell and leaves the System status green: a ping breaks no task and no run.

| Shown as | The receiver's answer |
|---|---|
| Delivered | `202`: stored; or `409`: that day's ping was already stored |
| Refused by the receiver | `400`, `403`, `405`, `413`: a fault of the sender, which the next day repeats; report it as a bug |
| Not delivered | `429`, `502`, `503`, `504`, or no answer within about 10 seconds |

## Where the platform keeps it

The row `_telemetry` of the platform's `pipeline-tokens` table holds the setting, the installation id, the install day, the time telemetry was first turned on, the day of the first success, and the last ping.
