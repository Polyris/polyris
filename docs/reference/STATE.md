# STATE.md — where things stand

A short page, not a changelog: what a session needs to know before touching anything. `CHANGELOG.md` is the history; this is the present.

Update it when something moves. Paths here are checked by
`tests/sdk/test_context_terms.py`.

---

**Version:** 1.3.0, tasks as rows (`docs/decisions/adr-137-tasks-as-rows.md`), released 2026-11-24

## In flight

- **1.4.0: separation of duties and the end of 1.2** (branch `feat/iam-separation-of-duties`, ADR #142). Code,
  docs, the ADR and the CHANGELOG are in; the reviews and the live smoke before the tag (with a cross-account
  `role=` and the negative IAM probes) remain.

## Decided, not done

- **Two query hooks have no caller in this repository.** `useBackfillsListQuery` (`ui/src/hooks/queries/useBackfillQueries.ts`) and `useCalendarExecutionsQuery` (`ui/src/hooks/queries/usePipelineQueries.ts`) are exported but used by no component here, and the first calls a route this console does not serve. Moving them out changes a contract (#6), so it waits for the maintainer.
- **The init wizard ignores an explicit "none"** for dependencies.
  `_build_custom_pipeline` cannot tell "never asked" from "declined", so the
  sequential-chain fallback overrides the answer and a fan-out of independent
  tasks is unreachable. Pinned by a test that documents current behaviour;
  fixing it changes that function's contract.
- **Coordination follow-ups after v1.3.0.** Listed with their reasons in ADR #137,
  *Out of scope*.

## Known debt, measured

- **The console's build packages are behind.** `npm audit` in `ui/` lists advisories in
  `next`, `postcss`, `sharp` and others. A deployed platform runs none of the affected parts
  (`SECURITY.md`), but whoever builds or develops the console does. `next` 16.5 has the fixes.

## Before tagging

Principle #15 is not optional: deploy to dev, run `make e2e-coordination`, and exercise one happy path per new feature in the console.
