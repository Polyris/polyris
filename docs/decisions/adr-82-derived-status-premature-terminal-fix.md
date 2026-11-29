---
area: engine
accepted: 2026-05-28
revised: 2026-11-29
---
# ADR #82 — Derived-status premature-terminal fix + backfill audit

#### Context

A full review of the backfill subsystem (routes/backfill.py, backfills_repo,
the bulk_backfill SFN template) after the v0.79.9 zombie-reconciliation
work surfaced one real correctness bug and a consistency gap.

#### Bug — `skipped_partitions` inflated the "processed" count

`_compute_derived_backfill_status` computed
`processed = completed + failed + skipped` and reported terminal once
`processed >= total_partitions`. But the counters mean different things:

- `total_partitions` is set to `len(partition_keys)` **after** the
  skip_completed pre-flight filter — it is the to-RUN count, excluding
  pre-skipped partitions.
- The bulk_backfill Map increments only `completed_partitions` and
  `failed_partitions`, one per iteration.
- `skipped_partitions` is the pre-flight skip_completed count, set once at
  record creation and **never** touched by the SFN.

So adding `skipped` to `processed` mixed a pre-flight count (not in `total`)
into the Map-progress sum. A partially-run backfill could be reported
terminal while the Map was still running. Example: backfill 8 partitions,
3 already complete → `total=5, skipped=3`; after 2 of 5 ran,
`processed = 2 + 0 + 3 = 5 >= 5` → "completed" while 3 were still in flight.

Before v0.79.9 this was a cosmetic display bug (list showed a running
backfill as done). v0.79.9 made it dangerous: `_reconcile_backfill_status`
drives the concurrency guard and self-heal, so a premature-terminal
derivation would heal a *running* backfill to terminal and drop it from
the active set — letting a concurrent backfill start against the same
pipeline and defeating the duplicate-write protection the guard exists for.

The SFN's own Finalize JSONata never had this bug — it computes status
from completed/failed only. The Python derivation diverged from it.

**Fix:** `processed = completed + failed`. "All Map work done" is exactly
`completed + failed >= total_partitions`. `skipped_partitions` stays in the
record for display ("N already complete") but no longer feeds the
done-check. The buggy test `test_skipped_counts_toward_processed` — which
had codified the wrong behavior — was rewritten to assert that a pre-flight
skip does not make a running backfill look terminal.

#### Consistency fix — retry eligibility uses reconciled status

`retry_failed` checked the raw stored status for eligibility
(failed/partial). A zombie parent stored `running` but effectively
failed/partial would be rejected as `not_eligible`, even though the UI
(showing the reconciled status) offers a Retry button. Routed the
eligibility check through `_reconcile_backfill_status(parent)` so the
backend agrees with what the user sees; reconcile also self-heals the
parent in passing.

#### Each iteration counts once

The done-check holds only while each Map iteration adds to
`completed_partitions` or `failed_partitions` once. A retry of an `ADD`
whose write had applied (DynamoDB answered a 5xx after the write) would
count the iteration twice, and the guard would see a running backfill as
done. So `IncrementCompleted` and `IncrementFailed` add the iteration's key
to the record's string set `counted_partitions` in the same write, under
`NOT contains(counted_partitions, :key)`: DynamoDB refuses the repeat, and
the catcher ends the iteration with the result of the first write.

The key is the Map item's, `{tier}#{index}` (the item's `count_key`: its
tier and its place in that tier), unique by construction. The planner
makes one item per pipeline and partition of a tier, since one run makes
every asset its pipeline produces (`plan_to_sfn_tiers`), so each item's
child execution has its own name too. The reads of the record on each
iteration take only what their `Output` reads. Every DynamoDB state of the
template retries any other error for up to two minutes
(`test_each_iteration_counts_once`,
`test_every_item_the_planner_makes_has_its_own_count_key_and_child_name`,
`test_every_backfill_dynamodb_state_retries_any_error_but_an_answer_for_minutes`).

#### Lesson

Two helpers (`_compute_derived_backfill_status` and the SFN Finalize
JSONata) implemented the same concept — "is this backfill done?" — and
drifted: the JSONata used completed/failed, the Python added skipped. When
the same rule lives in two places it will diverge; the safest design has
one authority. Here the SFN must own the Finalize math (it runs in the
execution), so the Python derivation's job is only to *mirror* it — and a
shared comment now pins them together. The same drift caused ADR #81 (raw
vs. derived status in the guard); the recurring fix is "one rule, one
place, every consumer routes through it."
