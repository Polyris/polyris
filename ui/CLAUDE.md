# CLAUDE.md — UI (React / Next.js)

Read this alongside the root `CLAUDE.md`. Root principles apply everywhere;
this file captures UI-specific rules derived from real bugs found in this codebase.

---

## Status constants are for orchestration, not display

`TASK_SUCCESS_STATUSES`, `TERMINAL_STATUSES`, and similar arrays in
`src/generated/enums.ts` encode **orchestration semantics** — which statuses
allow downstream tasks to proceed, which statuses are "done" for trigger-rule
evaluation. They are generated from the Python SDK constants and must not drift.

**Never use them for UI display counting or labelling.**

```ts
// WRONG — counts skipped as success, misleading the user
const success = tasks.filter(t => TASK_SUCCESS_STATUSES.includes(t.status)).length;

// RIGHT — explicit, unambiguous
const success = tasks.filter(t => t.status === 'success' || t.status === 'succeeded').length;
const skipped = tasks.filter(t => t.status === 'skipped').length;
```

**Why:** `TASK_SUCCESS_STATUSES` includes `'skipped'` because skipped tasks do
not block downstream execution — that is orchestration semantics. But "1 success
+ 2 skipped" is not "3 successes" from the user's perspective. Conflating the
two caused the DAG stats panel to show inflated success counts (fixed in the
skipped-counter PR).

**Where orchestration constants are allowed:** trigger rule evaluation,
`failed` filter logic (`TASK_SETTLED_STATUSES.includes() && !TASK_SUCCESS_STATUSES.includes()`),
any code that decides "is this task done enough to unblock something".

**Where they are forbidden:** counters, badges, stat panels, progress bars,
any user-visible number or label that represents a specific status category.

---

## Copy-to-clipboard always shows visible text feedback

An icon change alone (Copy → CheckCircle2) is not enough — the user may not notice it.
Every copy button must show a short text label `"Copied!"` that appears next to the
button and disappears automatically after ~1.5 s.

```tsx
// pattern — copiedKey is a string | null useState in the parent component
{copiedKey === 'my_field' && <span className="td-copy-feedback">Copied!</span>}
<Button
    onClick={() => handleCopy('my_field', value)}
    aria-label={copiedKey === 'my_field' ? 'Copied' : 'Copy to clipboard'}
>
    {copiedKey === 'my_field' ? <CheckCircle2 size={14} /> : <Copy size={14} />}
</Button>
```

`HelpModal.tsx` uses icon-only — that predates this rule and should be updated
opportunistically when the file is touched for another reason.

---

## `execution_id` is always the short pipeline execution name, never the full ARN

The backend's DynamoDB `pipeline_execution` field stores only the **short execution
name** (e.g. `hello-world-run-2026-09-03-3bb2ff0c`), never the full SFN ARN
(`arn:aws:states:…:execution:hello-world:hello-world-run-…`).

Whenever code receives a full ARN and needs to store or pass it as an `execution_id`
for subsequent queries, extract the short form with `arn.split(':').pop()` first.
Never use the raw ARN as `execution_id`.

```ts
// WRONG — backend DDB GSI can never match a full ARN
setSelectedExecution({ execution_id: result.execution_arn, … });

// RIGHT — extract short name, which matches DDB pipeline_execution values
const execShort = result.execution_arn.split(':').pop();
setSelectedExecution({ execution_id: execShort, execution_short: execShort, … });
```

**Why:** `usePipelineDetailQuery` passes `selectedExecution.execution_id` directly as the
`pipeline_execution` query param. The backend calls `query_by_pipeline_execution(pipeline_execution)`,
which uses a DDB KeyConditionExpression `Key('pipeline_execution').eq(value)`. DDB stores
the short name — passing the full ARN always returns `tasks: []`, causing the UI to show
the blueprint/Definition state instead of the live execution.

---

## Flex-container children must be a single element, never raw text mixed with JSX

A `display: flex` container renders every child as a flex item. If the children
are `"leading text " + <code>value</code>` (a text node plus an element node), the
container makes two flex items with gap between them — the text and the code
appear with an unexpected space, and vertical alignment breaks. Wrap
text-plus-element children in a `<span>`.

```tsx
// WRONG — text node + <code> node = two flex items with a gap
<div className="td-tab-empty">
    Waiting for upstream <code>{depName}</code> to publish output.
</div>

// RIGHT — one <span> element = one flex item; text flows naturally
<div className="td-tab-empty">
    <span>Waiting for upstream <code>{depName}</code> to publish output.</span>
</div>
```

**Why:** hit in 1.0.0 TaskDetailModal's pending-state cards. `.td-tab-empty`
is `display: flex; align-items: center; gap: 0.5rem;` (icon + message). The
message string had an inline `<code>` for the task name, which the flex layout
turned into a second flex item — visible gap between "upstream" and the code
element, misaligned icon. A `<span>` wrapper makes the whole message a single
child.

**How to apply:** whenever a flex or grid container's child is a *message*
(free text with any embedded element), wrap it in one element. This includes
`display: flex` and `display: grid` — both treat every direct child as an
item. Inline formatting (`<em>`, `<strong>`, `<code>`, `<a>`) inside plain
block containers (`<p>`, `<div>` without flex) is fine and doesn't need the
wrapper.

---

## Cognito auth: use the ID token for API calls, not the access token

AWS Cognito issues two tokens per session — the **access token** (carries
`sub` and scopes, no user identity claims) and the **ID token** (carries
`sub`, `email`, `email_verified`, name, and any custom claims). The API
verifies whichever token you send; if the backend needs the caller's email
for audit/display (e.g. `_operator` on a manual-resolution DDB marker), only
the ID token has it — sending the access token silently falls back to the
Cognito UUID and the audit trail shows meaningless GUIDs.

```ts
// WRONG — access token has no `email` claim; backend logs Cognito sub UUID
const session = await fetchAuthSession();
const token = session.tokens?.accessToken?.toString();
return { Authorization: `Bearer ${token}` };

// RIGHT — ID token carries email; backend logs "alice@example.com"
const session = await fetchAuthSession();
const token = session.tokens?.idToken?.toString();
return { Authorization: `Bearer ${token}` };
```

**Why:** hit in 1.0.0 manual-resolution flow — `_operator` on the DDB
marker was recording UUIDs like `a1b2c3d4-…` because `useAuth`'s helper
returned `session.tokens?.accessToken`. Backend `auth.verify_cognito_token`
extracts `claims.get("email")` and falls back to `sub` when absent — so the
audit trail was silently wrong. Fixed by renaming to `getIdToken()` and
routing every `Authorization` header through it.

**How to apply:** every `Authorization: Bearer` header from a Cognito
session uses the ID token. The access token is only for AWS SDK calls where
Cognito acts as an OIDC identity provider for AWS-native services — not
applicable in this codebase. If you see `session.tokens?.accessToken` in
the diff, that's the bug.

---

## TaskError serialization — always use `serializeErrorForDisplay`

`serializeErrorForDisplay` (exported from `src/components/TaskDetailModal/ErrorDisplay.tsx`) is the single canonical way to turn a `TaskError | string | null` into a human-readable string. It: strips empty-string fields, expands a nested JSON `Cause`, and pretty-prints.

**Never** inline-duplicate this logic. Every surface that formats a task error for display must call this helper:

```ts
import { serializeErrorForDisplay } from '@/components/TaskDetailModal/ErrorDisplay';

// copy button, timeline text, tooltip, any other surface:
const text = serializeErrorForDisplay(task.error ?? null) || 'Task execution failed';
```

**Why:** hit during the decision-context feature. `DerivedTimeline` applied the empty-field filter inline but omitted the `JSON.parse(Cause)` step, so the History tab showed an escaped Cause string while the Details tab showed the readable expanded object for the same error. Root cause: duplicated serialization logic that drifted from the canonical helper.

**How to apply:** grep for `JSON.stringify(.*error` or `JSON.stringify(.*\.error` — every match outside `ErrorDisplay.tsx` itself is a violation candidate.

---

## `wait_for` and `asset_schedule` entries are assets or groups — label them with `formatWaitForEntry`

The SDK writes each `wait_for` entry either as an asset (`{asset_name, freshness_hours | consecutive_days}`) or, for `wait_for=[a | b]` / `[a & b]`, as a group (`{operator, assets: [...]}`) that may nest (`polyris/generators.py` `_serialize_wait_for`). A reader that looks only for `asset_name` shows a group as "unknown" or drops it: the task modal and the waiting tooltip did so until the 1.2.0 live smoke. Name entries with `formatWaitForEntry` (`utils/formatters.ts`), and narrow with `isWaitForGroup` before reading asset-only fields. A pipeline's `asset_schedule` holds the same shapes plus plain names (`polyris/assets.py` `to_dict`): `formatSchedule` converts its members to wait_for entries. Read as a list of names, `a.within(hours=1)` showed `[object Object]` in the sidebar (1.2.1 review).

## A read the backend narrows says so in the UI

When the API answers from a window or a limit, the label and the empty state name it, from a constant pinned to the backend's by a parity test. History read only the last 14 days without a pipeline or a date (`Limits.SLA_DAYS`, ADR #108, runs feed) while its date filter said "All dates" and an empty list said "No runs found". `utils/historyWindow.ts` holds the window, and its test reads `SLA_DAYS` from `console_api/constants.py`.

## A status read from the API is never green by default

A hook that turns an API answer into a status returns a tagged state, and its default branch is "unknown", never "healthy". Green needs a positive answer: the words the rule needs, present and recognised. The coordination banner read a failed `/api/health`, and then a 503, as "no problems" (1.2.0 review). The System pill (`components/SystemStatus.tsx`) shows grey "status unknown" for a failed request or an answer it cannot read, and amber "no connection" or "API error" while the pipelines read fails: a lost connection is an outage, not an unknown. It takes its level from the status words, never from the length of a list that a shorter answer leaves out.

## A failed load is never shown as an empty list

A list fed by a query renders its error state (what failed, and a retry) when the query failed and holds no data. React Query's `data = []` default makes a failed first load look like "nothing here": the pipelines sidebar told users to deploy their first pipeline whenever `/api/pipelines` failed. Check `isError` before the empty state, and render it with `EmptyState` and `formatApiErrorMessage` as `AllTasksView` does; `PipelinesSidebar.test.tsx` pins it.

## State the UI keeps by an id needs an id per event

The bell keeps "read" and "cleared" by a notification's `id`. The API gave every notification of a run one id, and in 1.3 a run goes on after a failure: a later decision request of a run whose failure was read or cleared showed nothing, and its task failed at its deadline. An id that the UI keeps state by names the event (`/api/notifications`: its kind, the task row and when its entry falls due), never its container (review of TR-6d; `test_each_notification_names_its_event_so_a_later_request_of_the_same_run_is_new`).

## A time is named by what happens at it

The task detail showed the end of a `wait_before` countdown, when the task starts, as its "deadline", because both came from the row's due time. The API returns each time under its own name (`countdown_end`, `deadline`), and the UI labels it by what happens then. A release that removes a status (1.3's `waiting_delay`) moves every UI branch on it to the new shape: the graph's countdown waited for that status and showed nothing for 1.3 rows (`utils/countdown.test.ts`).

## A state is read where it lives, never guessed from what it causes

The pipeline page guessed a run's pause from task rows that had become `waiting_paused`. The pause lives on the run row, and rows change only once a pass reaches them: a paused run showed Pause instead of Resume, and a Stop in progress showed nothing after a reload. The API returns what the run row holds (`/api/pipeline-status` `run: {paused, stopping}`), and the UI reads it (review of TR-6d; `PipelineDetail.test.tsx`).

## A hold on the UI is released by every way its reason can end

The pipelines sidebar keeps its rows still while the pointer or the focus is in the list. A blur releases the focus hold, but a focused row that unmounts fires no blur: when every listed pipeline was gone, the list stayed held, empty, while new pipelines arrived. Release the hold on that path too (`a held list that lost every row lets go`), and list each way the reason for a hold can end before you add one.

## A notification is named by what it is, on every surface

The bell's pop-up called every warning "Pipeline Failed" while its list and the browser notification named it by its kind (1.3 live smoke). `notificationTitle` in `Notifications.tsx` names a notification for the pop-up and the browser notification (a task's failure as "Task Failed": the run goes on); a new surface imports it, never a ternary of its own (`names a warning toast by its kind, not as a failed pipeline`).

## A reset writes only what it resets

React runs a child's effects before its parent's in one commit. `useStoreInit`, called in `App`, forgets the picked run after a pipeline switch; it did so with `setSelectedExecution(null)`, which also chose the run view, and undid the definition view that `PipelineDetail`, a child, had just chosen for a pipeline that never ran. The page stayed on the date of the pipeline before, with no run to pick instead (1.3 live check). The reset calls `clearSelectedExecution`, which writes the run alone. A test of a choice that a later effect may overwrite mounts that effect too, never the component alone (`opens on its definition when picked after a run of another pipeline`).

## The help names what this build does

The console's help listed `waiting_delay`, a status 1.3 removed, and missed `waiting_decision`, the state a failed task waits in. It called the History tab Timeline, and it showed the legend of the paid assets view to every build (the docs audit after 1.3). A status added or removed in `polyris/constants.py` changes the Icons tab of `HelpModal.tsx` in the same commit. A key that a surface binds is listed under the tab's own name. A legend of a paid surface renders only when `paidSurface` has it (`the Icons tab names the task statuses that 1.3 writes`).

## The console loads nothing from another host

Fonts, styles, scripts and images ship with the build. `src/app/outside-hosts.test.ts` lists every other host the
source names, and fails on a new one. A font comes as a package (`@fontsource-variable/*`), imported in
`app/layout.tsx`, and its copyright joins `public/fonts-license.txt`. The fonts used to come from Google's servers:
every user's browser called Google, and a network that blocks it changed how the console looked.

## Dead computed values are bugs waiting to happen

If a `useMemo` or derived value is never used in the render tree, remove it
immediately — don't leave it "for future use". Dead computed values:

1. Accumulate stale logic that diverges from intent over time
2. May carry the wrong semantics (e.g. `done` that counted skipped-as-success
   was dead code in `PipelineDetail.tsx` — but it was still wrong and would
   have caused a bug the moment someone wired it up)

Before adding a computed field to a `stats` object, verify it is actually
rendered. After removing a feature, verify no orphaned computations remain.
