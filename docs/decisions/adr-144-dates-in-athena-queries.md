---
area: sdk
accepted: 2026-12-27
amends: "#21"
---
# ADR #144 — An Athena query names dates of its run in double braces

## Context

`query_string` went to Athena as it stood at the deploy, so every run of a pipeline, for whatever date, ran the same SQL. A query cannot read its run's date from an environment variable or an input, as the code of other tasks does. A wrong date here is silent: `WHERE dt = '{{ date_iso }}'` that nobody fills is valid SQL that matches no row, and the task succeeds.

## Decision

### 1. `{{ name }}` is a lookup of a name, and nothing more

`query_string` of `@task.athena_query` and of `AthenaTask` may hold `{{ date_iso }}`, which becomes the run's date as bare text. There are no expressions, filters or escape. `{% ... %}` stays what it is elsewhere, a JSONata expression that Step Functions evaluates in a direct step or in the DAG's `variables`; a query refuses it. If other task types get names in their configuration, they get this notation.

### 2. A query names only the forms that are a day

The names are `variables.DAY_FORMS`: the date variables computed from the first day of the run's partition. In a run for a week `current_date`, `partition_key` and `PARTITION_ARG` are a key such as `2026-W47`, which equals no date, so a query refuses them and names `date_iso`. The variables of the DAG and of the run are refused too: whoever starts a run chooses them, and their text would be SQL. This is the one place where a variable of the same name does not win over polyris's (ADR #21).

### 3. A wrong name is refused when the pipeline loads

`polyris/query_dates.py` checks the text in the decorator, the step and the generator. It also refuses a name in single braces, which is what an f-string or `.format()` makes of two, except after a `$`: `${year}` is Athena's partition projection syntax. It does not read the SQL around a name, so the author writes the quotes.

### 4. `run_task` fills the dates in the state that starts the query

The spec stores each name in one form, `{{name}}`, and `Run_Task_Athena` replaces those literally, with no pattern of its own that could read the text differently. The block is generated from the registry (`polyris.codegen.sync_variables`) and reads the run's date from the execution's input, so a retry and a Restart send the same query. A name it does not know fails the task with the cause; an error there takes the state's own Catch, which `Prepare_Task_Input` does not have.

### 5. A query with dates has a key of its own, `query_template`

An older `run_task` reads `query_string`, finds none and fails the task; it never runs the name as text. That holds for every mix of versions, the moments inside a stack update included. `polyris-deploy` refuses first, before any write, when the platform's version is below `platform.QUERY_DATES_FROM`. The version is unknown on a stack deployed with `sam deploy`, and there the key alone holds.

## Rejected

- **Athena's `ExecutionParameters` (`?`).** AWS supports them for `SELECT`, `INSERT INTO`, `CTAS` and `UNLOAD` alone, so no partition could be added, and they are counted by position.
- **A new key at the top of the spec.** An older `Start_Run` refuses a spec with an unknown key, and with it the whole run. A new `FORMAT_VERSION` would refuse every pipeline until its redeploy.
- **Filling the dates in the dispatcher.** The forms exist once, as JSONata (ADR #21); Python would need a second copy.
- **A check of the quotes around a name.** It needs a SQL scanner, and a query it refuses wrongly has no way out.
