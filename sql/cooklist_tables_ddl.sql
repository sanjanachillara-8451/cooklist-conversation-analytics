-- Cooklist insights tables (5). Full column logic: docs/cooklist_report_tables_reference.md
--
-- TARGET: one dataset, prod only:  `kr-26843-apaasg-p.kr_apaasg_cooklist_insights_prod`
-- (Replace PROJECT.DATASET below with that if running by hand, or let the admin do it.)
--
-- Notes
--   * These tables hold IDs, labels and counts only. Never add a message-text column.
--   * Every statement is CREATE TABLE IF NOT EXISTS, so re-running does not change an existing table.
--   * Versions are frozen per table and recorded in each table description (there are no version columns).
--     A new version means new tables (e.g. cooklist_labels_v2), never a mix in one table.
--   * Each column has a description saying where it comes from. Sources are in the existing dataset
--     kr_apaasg_cooklist_analytics_prod: cooklist_events, cooklist_feedback, v_session_summary.

-- ---------------------------------------------------------------------------
-- Labels: one row per label (request_type is multi-label; the others are single)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `PROJECT.DATASET.cooklist_labels` (
  event_id         STRING NOT NULL OPTIONS (description = "Source: cooklist_events.event_id. The labeled event: the user message for request_type, user_sentiment and cant_do_reason; the assistant reply for reply_outcome."),
  request_event_id STRING OPTIONS (description = "Source: cooklist_events. reply_outcome only: the user message the reply answers (previous USER_MESSAGE in the same session and user by part_index, skipping tool calls). NULL for other taxonomies."),
  session_id       STRING OPTIONS (description = "Source: cooklist_events.session_id."),
  user_id          STRING OPTIONS (description = "Source: cooklist_events.user_id. Cooklist profile id, not a Kroger customer id."),
  event_date       DATE NOT NULL OPTIONS (description = "Source: DATE(cooklist_events.timestamp) of the labeled event. Partition column."),
  taxonomy         STRING NOT NULL OPTIONS (description = "Set by the job: request_type | user_sentiment | reply_outcome | cant_do_reason."),
  label            STRING OPTIONS (description = "Model output of AI.CLASSIFY using the category list in taxonomy/. One row per returned label. NULL if the model returned nothing (kept so it is not retried)."),
  model_endpoint   STRING OPTIONS (description = "Set by the job: the pinned model endpoint from the taxonomy file, e.g. gemini-2.5-flash."),
  labeled_at       TIMESTAMP OPTIONS (description = "Set by the job: CURRENT_TIMESTAMP() when the row is written.")
)
PARTITION BY event_date
CLUSTER BY taxonomy, session_id
OPTIONS (description = "Frozen: request_type v1, user_sentiment v1, reply_outcome v1, cant_do_reason v1; model gemini-2.5-flash via AI.CLASSIFY. Labels only, no message text. Written once, never relabeled. Automated accounts (200+ sessions) excluded.");

-- ---------------------------------------------------------------------------
-- Session facts: one row per session
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `PROJECT.DATASET.cooklist_session_facts` (
  session_id            STRING NOT NULL OPTIONS (description = "Source: cooklist_events.session_id."),
  user_id               STRING NOT NULL OPTIONS (description = "Source: cooklist_events.user_id. A session is identified by (session_id, user_id)."),
  session_date          DATE NOT NULL OPTIONS (description = "Source: DATE(MIN(cooklist_events.timestamp)) over the session. Partition column."),
  week_start            DATE OPTIONS (description = "Derived: DATE_TRUNC(session_date, WEEK(MONDAY))."),
  user_msgs             INT64 OPTIONS (description = "Source: count of cooklist_events rows with event_type USER_MESSAGE and non-empty text."),
  has_cart_add          BOOL OPTIONS (description = "Source: any cooklist_events row in the session with event_type ADD_TO_CART."),
  was_rated             BOOL OPTIONS (description = "Source: cooklist_feedback has a row for the session where is_positive is not NULL."),
  has_thumbs_down       BOOL OPTIONS (description = "Source: cooklist_feedback has a row for the session with is_positive = FALSE."),
  has_frustrated_signal BOOL OPTIONS (description = "Derived: cooklist_labels has a user_sentiment label of frustrated on any user message in the session."),
  request_types         ARRAY<STRING> OPTIONS (description = "Derived: distinct request_type labels from cooklist_labels across the session's user messages."),
  had_failed_reply      BOOL OPTIONS (description = "Derived: any reply_outcome label in the session of cannot_help_or_redirected or error_or_no_result."),
  session_outcome       STRING OPTIONS (description = "Not built yet; stays NULL.")
)
PARTITION BY session_date
CLUSTER BY session_id, user_id
OPTIONS (description = "One row per session, including sessions with no user message. Derived from cooklist_events, cooklist_feedback and cooklist_labels (versions frozen as in that table). Automated accounts excluded.");

-- ---------------------------------------------------------------------------
-- Reports (append-only, one batch per complete week; as_of_date = Monday starting the week)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `PROJECT.DATASET.cooklist_report_weekly` (
  as_of_date          DATE NOT NULL OPTIONS (description = "Set by the job: the Monday that starts the reported week."),
  sessions            INT64 OPTIONS (description = "Count of cooklist_session_facts rows with week_start = as_of_date."),
  users               INT64 OPTIONS (description = "Distinct user_id among those sessions."),
  cart_add_sessions   INT64 OPTIONS (description = "Sessions with has_cart_add = TRUE (sessions, never cart rows)."),
  cart_add_pct        FLOAT64 OPTIONS (description = "100 * cart_add_sessions / sessions."),
  rated_replies       INT64 OPTIONS (description = "Source: cooklist_feedback rows with DATE(feedback_timestamp) in the week (counted by feedback date, not session date)."),
  thumbs_down         INT64 OPTIONS (description = "Source: cooklist_feedback rows in the week with is_positive = FALSE."),
  thumbs_down_pct     FLOAT64 OPTIONS (description = "100 * thumbs_down / rated_replies."),
  frustrated_sessions INT64 OPTIONS (description = "Sessions with has_frustrated_signal = TRUE. A signal was detected; not a count of frustrated people."),
  frustrated_pct      FLOAT64 OPTIONS (description = "100 * frustrated_sessions / sessions."),
  requests            INT64 OPTIONS (description = "Derived: user messages in the week that received a non-empty assistant reply."),
  unhandled_requests  INT64 OPTIONS (description = "Derived: those requests whose reply_outcome is cannot_help_or_redirected or error_or_no_result."),
  unhandled_pct       FLOAT64 OPTIONS (description = "100 * unhandled_requests / requests.")
)
OPTIONS (description = "Weekly headline numbers, one row per week. Aggregates only. Category versions frozen as in cooklist_labels.");

CREATE TABLE IF NOT EXISTS `PROJECT.DATASET.cooklist_report_by_category` (
  as_of_date     DATE NOT NULL OPTIONS (description = "Set by the job: the Monday that starts the reported week."),
  report         STRING NOT NULL OPTIONS (description = "Which breakdown: request_types | cart_by_request | unhandled_reasons | thumbs_down_reasons | frustrated_by_request_type."),
  category       STRING OPTIONS (description = "request_types, cart_by_request, frustrated_by_request_type: a request_type label. unhandled_reasons: a cant_do_reason label. thumbs_down_reasons: the detailed_feedback pick-list value from cooklist_feedback."),
  n              INT64 OPTIONS (description = "The count for this row: messages (request_types), sessions with a cart add (cart_by_request), unhandled requests (unhandled_reasons), thumbs-downs (thumbs_down_reasons), frustrated sessions with the type (frustrated_by_request_type)."),
  sessions       INT64 OPTIONS (description = "Distinct sessions where it applies (request_types, cart_by_request, unhandled_reasons); NULL otherwise."),
  base           INT64 OPTIONS (description = "What pct is a share of: labeled messages, sessions with the type, all unhandled requests, all thumbs-downs, or all frustrated sessions, depending on report."),
  pct            FLOAT64 OPTIONS (description = "100 * n / base."),
  comparison_pct FLOAT64 OPTIONS (description = "frustrated_by_request_type only: the same share among sessions without a frustrated signal. NULL otherwise.")
)
OPTIONS (description = "Weekly category breakdowns, one row per category per report per week. See docs/cooklist_report_tables_reference.md for the exact definitions. Category versions frozen as in cooklist_labels.");

CREATE TABLE IF NOT EXISTS `PROJECT.DATASET.cooklist_report_returning` (
  as_of_date   DATE NOT NULL OPTIONS (description = "Set by the job: the Monday of the run's reported week."),
  cohort_week  DATE OPTIONS (description = "DATE_TRUNC(first_seen, WEEK(MONDAY)), where first_seen is the user's earliest session date in cooklist_events over all history."),
  window_days  INT64 OPTIONS (description = "Follow-up window, set by the job (30)."),
  cohort_size  INT64 OPTIONS (description = "Distinct users first seen in the cohort week."),
  returned     INT64 OPTIONS (description = "Users with at least one more session on a later day within window_days of first_seen."),
  pct_returned FLOAT64 OPTIONS (description = "100 * returned / cohort_size.")
)
OPTIONS (description = "Returning-user cohorts. A cohort week is written once, after its full follow-up window has elapsed. Aggregates only.");
