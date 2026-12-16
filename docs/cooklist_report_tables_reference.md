# Cooklist insights tables (planned design, v2 of this doc)

**Status:** design only. None of these tables exist yet; they are waiting on new datasets, a service account and a
scheduled query. Names and the datasets are proposals and may change. The matching create statements are in
`sql/cooklist_tables_ddl.sql`.

**Dataset (requested, prod only):** `kr-26843-apaasg-p.kr_apaasg_cooklist_insights_prod`

Same region as `kr_apaasg_cooklist_analytics_prod` (confirm which). There is no stage copy: stage holds mostly test
traffic, so it would not give useful numbers. The new dataset only receives writes, and the job only reads the
source dataset, so a first run in prod cannot change source data.

## Scheduled query (one)

`cooklist_weekly_job`, runs `every tuesday 05:00` [confirm the time zone and that Sunday's data has landed by then], one script
with four steps over the last complete week (`@run_date` picks the week, so the same script also runs backfills):

1. Label the week's new user messages (`request_type`, `user_sentiment`) into `cooklist_labels`; skips events already labeled.
2. Label the week's assistant replies (`reply_outcome`) and, for failed ones, the reason (`cant_do_reason`) into `cooklist_labels`.
3. Rebuild the week's rows in `cooklist_session_facts`.
4. Delete the week's rows from the three `cooklist_report_*` tables, then insert the week's numbers.

Re-running a week gives the same result. The weekly tables start from the first week with data, the week of
2026-08-17 (the first week is a partial week; there is no data in the weeks of 2026-07-20 to 2026-08-10), not from the
next Monday. That history is loaded once, week by week (about 16 weeks to date), with the same script, and the
Tuesday schedule then adds each new complete week.

## Design choices

- **Frozen versions for this build:** `request_type v1`, `user_sentiment v1`, `reply_outcome v1`, `cant_do_reason v1`,
  all labeled by `gemini-2.5-flash` through `AI.CLASSIFY`. All four category lists are still marked `draft` in
  `taxonomy/`; freeze them (status `frozen`) before the first production run.

## Rules that apply to every table

- **Aggregates and labels only.** No message text, ever. `cooklist_labels` and `cooklist_session_facts` hold IDs and
  labels; report tables hold counts.
- **Excludes the automated account** (any user with 200+ sessions), same as the live tools.
- **Session key is `(session_id, user_id)`.**
- **Labels are written once and never relabeled.** A message with no label from the model is written once with
  `label = NULL` so the job does not retry it every week.
- **Complete weeks only.** `as_of_date` is the Monday that starts the week. Partial weeks are not written.
- **Report tables are append-only,** one batch per week, so trends accumulate. Re-running a week deletes and rewrites
  that week's rows only.

## Tables

### cooklist_labels
One row per label.

| Column | Type | Notes |
| --- | --- | --- |
| event_id | STRING | the event that was labeled: a user message, or an assistant reply for `reply_outcome` |
| request_event_id | STRING | for `reply_outcome`: the user message the reply answers. NULL for message-level labels |
| session_id | STRING | |
| user_id | STRING | |
| event_date | DATE | partition column |
| taxonomy | STRING | `request_type`, `user_sentiment`, `reply_outcome` or `cant_do_reason` |
| label | STRING | category name. NULL when the model returned nothing |
| model_endpoint | STRING | e.g. `gemini-2.5-flash` |
| labeled_at | TIMESTAMP | |

- **Grain:** one row per `(event_id, taxonomy, label)`. `event_id`, `session_id` and `user_id` repeat across rows, and
  a message typically has 2 to 4 rows. When querying: count with `COUNT(DISTINCT event_id)`, never `COUNT(*)`; filter
  on `taxonomy` before joining to `cooklist_events`, or events are duplicated.
- `request_type` is multi-label: one row per label, so a message can have several rows.
- `user_sentiment` is single-label: one row per message (`satisfied`, `neutral`, `confused`, `frustrated`).
  `confused` is stored but never reported (see `user_sentiment.yaml`).
- `cant_do_reason` rows exist only where the reply outcome was a failure.

### cooklist_session_facts
One row per session, rebuilt for the week from `cooklist_labels` and the event table.

| Column | Type | Notes |
| --- | --- | --- |
| session_id / user_id | STRING | |
| session_date | DATE | first event; partition column |
| week_start | DATE | Monday |
| user_msgs | INT64 | non-empty user messages |
| has_cart_add | BOOL | at least one ADD_TO_CART event |
| was_rated | BOOL | |
| has_thumbs_down | BOOL | |
| has_frustrated_signal | BOOL | at least one message labeled frustrated |
| request_types | ARRAY<STRING> | union over the session's messages |
| had_failed_reply | BOOL | at least one failure outcome |
| session_outcome | STRING | rule-based; **not built yet, stays NULL** (open question below) |

### cooklist_report_weekly
One row per week. The headline numbers.

| Column | Type | Notes |
| --- | --- | --- |
| as_of_date | DATE | |
| sessions, users | INT64 | |
| cart_add_sessions, cart_add_pct | INT64, FLOAT64 | sessions with at least one cart add |
| rated_replies, thumbs_down, thumbs_down_pct | INT64, INT64, FLOAT64 | |
| frustrated_sessions, frustrated_pct | INT64, FLOAT64 | "a frustrated signal was detected", not "were frustrated" |
| requests, unhandled_requests, unhandled_pct | INT64, INT64, FLOAT64 | requests that got a failed reply |

### cooklist_report_by_category
One row per category per report per week.

| Column | Type | Notes |
| --- | --- | --- |
| as_of_date | DATE | |
| report | STRING | which breakdown, see below |
| category | STRING | |
| n | INT64 | the count for this row |
| sessions | INT64 | distinct sessions, where it applies |
| base | INT64 | what `pct` is a share of |
| pct | FLOAT64 | `n / base * 100` |
| comparison_pct | FLOAT64 | only `frustrated_by_request_type`: share among non-frustrated sessions |

| report | category is | n | sessions | base |
| --- | --- | --- | --- | --- |
| `request_types` | request type | messages with the label | sessions with it | labeled messages |
| `cart_by_request` | request type | sessions with the label and a cart add | sessions with the label | sessions with the label |
| `unhandled_reasons` | cant_do_reason | unhandled requests with the reason | sessions | all unhandled requests |
| `thumbs_down_reasons` | the pick-list reason | thumbs-downs with the reason | NULL | all thumbs-downs |
| `frustrated_by_request_type` | request type | frustrated sessions with the type | NULL | all frustrated sessions |

### cooklist_report_returning
Different shape, so it stays separate.

| Column | Type | Notes |
| --- | --- | --- |
| as_of_date | DATE | |
| cohort_week | DATE | week the users were first seen |
| window_days | INT64 | follow-up window |
| cohort_size, returned | INT64 | |
| pct_returned | FLOAT64 | only cohorts whose full window has passed |

## Where each column comes from

**Sources.** The weekly job reads only the existing curated dataset `kr_apaasg_cooklist_analytics_*`:
- `cooklist_events`: `event_id`, `timestamp`, `event_type`, `user_id`, `session_id`, `text`, `part_index`
- `cooklist_feedback`: `session_id`, `user_id`, `is_positive`, `detailed_feedback`, `feedback_timestamp`
- `v_session_summary`: used only to find the automated accounts.

**Run window.** The job works on one complete week, Monday to Sunday. `as_of_date` is that Monday. An event belongs to the
week by `DATE(timestamp)`; a feedback row by `DATE(feedback_timestamp)`.

**Automated accounts.** At the start of each run: every `user_id` with 200 or more distinct `session_id` in
`v_session_summary`. They are excluded everywhere below.

**Labels** come from BigQuery `AI.CLASSIFY` with the category list from `taxonomy/*.yaml`.
Nothing else in these tables is model-generated.

### cooklist_labels

| Column | Comes from |
| --- | --- |
| event_id | `cooklist_events.event_id`. For `request_type`, `user_sentiment`, `cant_do_reason`: the user message. For `reply_outcome`: the assistant reply |
| request_event_id | `reply_outcome` only: the user message the reply answers = the previous USER_MESSAGE in the same `(session_id, user_id)` ordered by `part_index`. TOOL_CALL and ADD_TO_CART events are skipped (rule 6). NULL otherwise |
| session_id, user_id | `cooklist_events` |
| event_date | `DATE(cooklist_events.timestamp)` of the labeled event |
| taxonomy | constant per labeling step: `request_type` and `user_sentiment` label non-empty USER_MESSAGE text; `reply_outcome` labels the text of the ASSISTANT_MESSAGE that answers a user message; `cant_do_reason` labels the user request and reply together, only where `reply_outcome` is `cannot_help_or_redirected` or `error_or_no_result` |
| label | output of `AI.CLASSIFY`; one row per returned label (several for `request_type`); NULL if it returned none |
| model_endpoint | the pinned endpoint in the taxonomy file (`gemini-2.5-flash`) |
| labeled_at | `CURRENT_TIMESTAMP()` when the job writes the row |

### cooklist_session_facts
One row per `(session_id, user_id)` that had any event in the week, **including sessions with no user message**, so
the weekly totals match the sessions and cart-add rate already reported.

| Column | Comes from |
| --- | --- |
| session_id, user_id | `cooklist_events` |
| session_date | `DATE(MIN(timestamp))` over the session's events |
| week_start | `DATE_TRUNC(session_date, WEEK(MONDAY))` |
| user_msgs | count of USER_MESSAGE events with non-empty `text` |
| has_cart_add | any event with `event_type = 'ADD_TO_CART'` (never count cart rows, rule 5) |
| was_rated | the session has any `cooklist_feedback` row where `is_positive` is not NULL |
| has_thumbs_down | the session has a `cooklist_feedback` row with `is_positive = FALSE` |
| has_frustrated_signal | any `cooklist_labels` row for the session with `taxonomy = 'user_sentiment'` and `label = 'frustrated'` |
| request_types | the distinct `request_type` labels across the session's messages |
| had_failed_reply | any `reply_outcome` label of `cannot_help_or_redirected` or `error_or_no_result` in the session |
| session_outcome | not built; NULL |

### cooklist_report_weekly
One row per week, built from `cooklist_session_facts` and `cooklist_feedback`.

| Column | Comes from |
| --- | --- |
| as_of_date | the Monday of the reported week |
| sessions | count of sessions in `cooklist_session_facts` for that `week_start` |
| users | count of distinct `user_id` among them |
| cart_add_sessions, cart_add_pct | `COUNTIF(has_cart_add)`; `100 * cart_add_sessions / sessions` |
| rated_replies, thumbs_down, thumbs_down_pct | `cooklist_feedback` rows with `DATE(feedback_timestamp)` in the week: all rows; rows with `is_positive = FALSE`; `100 * thumbs_down / rated_replies`. Counted by feedback date, not session date (same as `feedback_by_week`) |
| frustrated_sessions, frustrated_pct | `COUNTIF(has_frustrated_signal)`; `100 * frustrated_sessions / sessions` |
| requests | user messages that got an assistant reply (the pair built for `cant_do_reason`), labeled in the week |
| unhandled_requests, unhandled_pct | those requests whose reply outcome is a failure; `100 * unhandled_requests / requests` |

### cooklist_report_by_category

| report | Built from |
| --- | --- |
| `request_types` | `cooklist_labels` where `taxonomy = 'request_type'` and `label` is not NULL, by `label`: `n` = distinct messages, `sessions` = distinct sessions, `base` = distinct labeled messages in the week, `pct = 100 * n / base`. Multi-label, so shares can exceed 100% in total |
| `cart_by_request` | `cooklist_session_facts`, one row per type in `request_types`: `sessions` = sessions with the type, `n` = those with `has_cart_add`, `base` = `sessions`, `pct = 100 * n / base` |
| `unhandled_reasons` | `cooklist_labels` where `taxonomy = 'cant_do_reason'`, by `label`: `n` = unhandled requests, `sessions` = distinct sessions, `base` = all unhandled requests in the week, `pct = 100 * n / base` |
| `thumbs_down_reasons` | `cooklist_feedback` where `is_positive = FALSE`, grouped by `detailed_feedback` (a fixed pick-list, counted with SQL, never summarized by a model): `n` = rows, `base` = all thumbs-downs in the week |
| `frustrated_by_request_type` | `cooklist_session_facts`, one row per request type: `n` = frustrated sessions containing the type, `base` = all frustrated sessions, `pct = 100 * n / base`, `comparison_pct` = the same share among sessions without a frustrated signal |

### cooklist_report_returning

| Column | Comes from |
| --- | --- |
| as_of_date | the Monday of the run's reported week |
| cohort_week | `DATE_TRUNC(first_seen, WEEK(MONDAY))`, where `first_seen` = the user's earliest session date over all history in `cooklist_events` |
| window_days | 30 (set in the job) |
| cohort_size | distinct users first seen in that cohort week |
| returned | users with at least one more session on a later day within `window_days` of `first_seen` |
| pct_returned | `100 * returned / cohort_size` |

Each week the job writes only cohort weeks that have just become eligible, meaning their last day is at least
`window_days` before the run date. A cohort row is therefore written once and never changes.

## What was dropped from the earlier design

- `cooklist_weekly_headlines`: rules-based headlines are built in the app from the numbers above, so no table yet.
- All `*_version` columns and `taxonomy_version` in report tables (see Design choices).
- Separate tables for each metric (now `report` values in `cooklist_report_by_category`).

## Open questions

- **`session_outcome`.** It is rule-based and not built. With no alter-table, an empty column is permanent. Keep it,
  or drop it from the first version?
- **Region and service account name** for the ticket.
- **Hub fit.** Casey's KSA Insights Hub reads Databricks, not BigQuery. Only the `cooklist_report_*` tables would need
  to be copied there (aggregates only). Its endpoints query one table per metric; with these tables an endpoint
  filters `cooklist_report_by_category` on `report`.

## What this replaces

Today every number is computed live from a random sample each time the dashboard cache expires. With these
tables each message is labeled once and every chart is a read, so numbers are full counts, load instantly, and
stay fixed once written.
