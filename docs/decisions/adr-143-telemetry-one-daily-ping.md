---
area: deploy
accepted: 2026-12-09
amends: "#130"
---
# ADR #143 — Telemetry: the platform sends one anonymous ping a day, on by default and off in one step

## Context

The maintainers need to know how many platforms are installed, whether they reach a first successful run, and which task types and features they use. A platform runs in its user's AWS account, and nothing reaches the project unless the platform sends it. The users are data engineers who install Polyris in their own account: one breach of their trust costs more than any metric, so what is sent has to be small, visible and easy to stop. The pings go to a receiver the project runs outside this repository; it takes schema version 1 and refuses a second ping of an installation on one UTC day.

## Decision

### 1. The sweeper sends one ping a day, and nothing else sends

The sweeper sends at most one ping per UTC day, and only while the setting is `enable` (§2); the first goes no earlier than 24 hours after the first `enable`. `polyris-up`, `polyris-deploy` and the console never call the receiver, and nothing is sent from the user's computer. The ping is `POST` JSON of at most 4 KB with `Content-Type: application/json` and `x-amz-content-sha256`, the hex SHA-256 of the body.

Each network operation of the request gives up after 10 seconds. The ping is the last thing a sweep does, after the engine's steps and the self-check, on the time they leave: it goes only when that time holds its reads, at most 30 seconds checked per pipeline, and its request (Principle #52). Nothing it raises reaches the steps or the self-check; a busy sweep sends it at a later one. Pinned by `test_a_due_ping_counts_the_platform_and_is_recorded_as_sent`, `test_the_first_ping_waits_24_hours_after_the_first_enable`, `test_one_ping_a_utc_day_whatever_its_answer`, `test_a_ping_posts_its_body_and_headers_to_the_receiver`, `test_a_ping_waits_for_a_sweep_with_time_for_its_request`, `test_reads_that_outlast_their_budget_record_the_ping_as_not_built`, `test_a_ping_that_raises_leaves_the_engines_steps_and_self_check_whole` and `test_the_ping_goes_after_the_self_check`; the sweeper's grants for its reads by `test_sweeper_role_allows_every_call_and_its_own_grants_are_all_used`.

### 2. One setting, in the row `_telemetry`

The row `_telemetry` of `pipeline-tokens` holds the setting (`enable` or `disable`), the installation id, `installed_at`, the time of the first `enable`, `first_success_at`, and the last ping: its time, the receiver's answer and the body as sent. Only the last ping is kept. `polyris-up` and the console write the setting, and the last write wins; the sweeper writes only `first_success_at` and the last ping. The installation id and each time that marks a beginning are written once (`if_not_exists`, Principle #50).

The sweeper reads the setting again right before the request, so a disable written during its reads stops that ping. A platform whose row holds no setting sends nothing: the default rests on the notice of §4, which a platform deployed without `polyris-up` never printed. The `_` prefix keeps the row out of every console list (`should_skip_token_row`), and the dispatcher's stream filters do not match it. Pinned by `test_nothing_is_sent_without_an_enabled_setting_an_id_and_the_notices_time`, `test_enable_writes_the_id_install_day_and_notice_time_once`, `test_the_telemetry_row_is_in_no_console_list`, `test_the_fixture_records_of_section_7` and `test_a_disable_written_during_the_reads_stops_the_ping`.

### 3. One installation id per platform, for good

The installation id is a random lowercase UUID v4. Whoever first writes `enable`, `polyris-up` or the console, writes it; no upgrade changes it, since a changed id would count one platform as two. `polyris-up` writes `installed_at` from the platform stack's creation date, true for a platform that is only upgraded; the console, when it writes first, writes the current date. Pinned by `test_the_first_enable_writes_the_id_and_starts_the_wait_and_later_writes_keep_them` and `test_a_new_install_turns_telemetry_on_and_prints_the_notice_once`.

### 4. `polyris-up` writes the setting only when told to, or when there is none

`polyris-up --telemetry enable|disable` writes the setting; `polyris-up` without the flag leaves it as it is, so a choice survives upgrades. When the row holds no setting, `polyris-up` writes `enable` and prints what is sent, where, why, how to turn it off, and the link of §7; it asks nothing. `DO_NOT_TRACK=1` acts as `--telemetry disable`, and a `--telemetry` typed in the command wins over it.

`polyris-up` writes the setting after the stack deploy, when the table exists, as the last thing it does, so a failure loses none of the lines before it. A choice the user made that cannot be written fails the command; the default `enable` that cannot be written is a warning, since a platform without a setting sends nothing and the next `polyris-up` writes it. `up.preflight` checks the grant before any change with an `UpdateItem` whose condition can never hold: a missing grant is refused, and the check writes nothing. Pinned by `test_a_choice_survives_upgrades_without_the_flag`, `test_do_not_track_turns_it_off_unless_the_command_says_otherwise`, `test_a_platform_that_may_not_take_the_setting_is_refused_before_any_change`, `test_the_check_before_any_change_writes_nothing` and `test_a_setting_that_cannot_be_written_fails_only_a_choice_and_loses_no_line_before_it`.

### 5. Settings → Telemetry shows what goes and turns it off in one click

The console's Settings → Telemetry shows the setting with its switch, the last ping as sent with its time and answer, the next ping, the installation id and the link of §7. The next ping is built when the page opens, by the code that builds the sweeper's, and is shown while telemetry is off too. `GET /api/telemetry` reads it; `PUT /api/telemetry` writes the setting and needs the `write` scope like every console action, so anyone who can act in the console can turn telemetry off. Pinned by `test_the_console_shows_the_ping_the_sweeper_sends`, `test_every_page_of_the_registry_is_counted`, `test_both_routes_are_free_and_the_put_takes_the_write_scope` and `test_route_table_completeness`.

### 6. A failed ping shows in Settings → Telemetry and nowhere else

A ping that fails is logged with its error, recorded as the last ping with its answer, and tried again the next UTC day. 202 and 409 are delivered; 400, 403, 405 and 413 are refused, a fault of the sender; any other status, or no answer, failed. A body that cannot be read keeps its status, which alone decides. A `_telemetry` row the sweeper cannot parse sends nothing and is logged at each sweep, and the console shows the cause in place of the next ping while its switch still works (Principle #51).

A ping raises no warning in the bell and no failed step in the sweeper's self-check (ADR #137 §6). That is the exception to Principle #38 for a failure the next day cannot clear, such as a 400 from a fault of the sender: a ping breaks no task and no run, and a warning about it would be noise. Pinned by `test_a_failed_ping_is_recorded_and_raises_no_warning_and_no_failed_step`, `test_a_ping_that_cannot_be_built_is_recorded_with_its_cause_and_not_sent`, `test_each_answer_has_its_outcome`, `test_a_body_that_cannot_be_read_keeps_the_answers_status` and `test_a_row_that_cannot_be_parsed_says_why_and_the_switch_still_works`.

### 7. The receiver's address and the link are constants of the SDK

Both are constants of the SDK, next to the code that builds the ping, and change only with a release; no stack parameter or setting changes where pings go (Principle #18). The link is a stable address on the project's own domain that leads to `docs/reference/TELEMETRY.md`, never the path of a file on a code host: every release prints it for good. The receiver sits behind the same domain, and `scripts/release.sh`, and the release workflow before it publishes, refuse a release whose receiver is not on the link's domain, or either address is not https. Pinned by `test_a_receiver_off_the_domain_or_without_https_refuses_the_release`, `test_release_sh_runs_it_before_the_gates` and `test_the_release_workflow_runs_it_before_it_publishes`.

### 8. `TELEMETRY.md` names every field the ping carries

`docs/reference/TELEMETRY.md` lists every field of the ping, when it is sent and how to turn it off, and a test compares its list with the ping the code builds (Principle #28). The ping carries counts, dates, the version, the AWS region, the installation id and values from fixed lists; never a name, a free text, an ARN or an account id. Pinned by `test_the_field_table_lists_every_field_of_the_ping_in_order` and `test_the_ping_is_what_the_receivers_schema_1_keeps`.

The runs it counts, in `runs_24h`, `first_success_at` and `features.backfill`, are those that started on the UTC day before the ping, by their status when it goes. A ping goes minutes after midnight, when a run of the default `@daily` schedule has just started: a window of the last 24 hours saw that run running every day and never saw it end. Pinned by `test_a_daily_run_that_starts_at_midnight_is_counted_by_the_next_days_ping` and `test_the_console_shows_the_ping_the_sweeper_sends`.

## Consequences

- A release sends to the address compiled into it, for good: the receiver can move only behind its domain.
- A platform deployed without `polyris-up` sends nothing until someone turns telemetry on in its console.
- The pings of one platform are linked across days by the installation id, and by nothing else.
- The `first_success_at` of a platform that is only upgraded, or whose telemetry was off for a while, is the first success a ping counted after that.
- A pipeline whose schedule is none of `hourly`, `daily`, `weekly`, `monthly`, `event` and `manual` counts under `other`, which the receiver must take.

## Alternatives

- **Off by default, on by consent.** EDPB guidelines 2/2023 argue for it. Rejected by the maintainers: too few platforms would send to estimate the whole base; the notice, the 24-hour wait and the one-step off take its place.
- **A function of its own, on its own schedule.** Rejected: the sweeper already runs every 5 minutes and reads the tables the ping counts; a new function would add a role, a schedule and their docs.
- **The setting as a stack parameter.** Rejected: the console could not change it without a stack update.
- **The row `__global_settings__` of the registry.** Rejected: the registry's readers scan it as a list of pipelines.
- **A warning in the bell for a failed ping.** Rejected (§6).
- **The receiver's address as a stack parameter.** Rejected: no user needs to send pings elsewhere (Principle #18).
