"""Builds the weekly scheduled-query script (sql/cooklist_weekly_job.sql) from the taxonomy YAML files.

    .venv/bin/python checks/build_weekly_job_sql.py              # write sql/cooklist_weekly_job.sql
    .venv/bin/python checks/build_weekly_job_sql.py --dry-run    # validate every SELECT, no model calls, no writes

The category lists and the pinned endpoint are read from taxonomy/*.yaml, so the
scheduled labels match what the tools produce. The script writes only to the insights dataset and reads only
cooklist_events, cooklist_feedback and v_session_summary. It never selects a message-text column into a table.

--dry-run substitutes a fixed week and empty stand-ins for the insights tables (they do not exist yet) and asks
BigQuery to validate each SELECT. A dry run checks syntax, column names, types and bytes scanned. It does not
call the model and cannot test the INSERT or DELETE statements themselves.
"""

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cooklist_insights_agent import classify_tool as ct  # noqa: E402

SRC = "kr-26843-apaasg-p.kr_apaasg_cooklist_analytics_prod"
DST = "kr-26843-apaasg-p.kr_apaasg_cooklist_insights_prod"
THRESHOLD = ct.AUTOMATED_SESSION_THRESHOLD
WINDOW_DAYS = 30
FAILURES = ", ".join(ct._sql_str(o) for o in ct.FAILURE_OUTCOMES)

# Column lists, in the order of the DDL (sql/cooklist_tables_ddl.sql).
COLS = {
    "cooklist_labels": ["event_id", "request_event_id", "session_id", "user_id", "event_date", "taxonomy",
                        "label", "model_endpoint", "labeled_at"],
    "cooklist_session_facts": ["session_id", "user_id", "session_date", "week_start", "user_msgs", "has_cart_add",
                               "was_rated", "has_thumbs_down", "has_frustrated_signal", "request_types",
                               "had_failed_reply", "session_outcome"],
    "cooklist_report_weekly": ["as_of_date", "sessions", "users", "cart_add_sessions", "cart_add_pct",
                               "rated_replies", "thumbs_down", "thumbs_down_pct", "frustrated_sessions",
                               "frustrated_pct", "requests", "unhandled_requests", "unhandled_pct"],
    "cooklist_report_by_category": ["as_of_date", "report", "category", "n", "sessions", "base", "pct",
                                    "comparison_pct"],
    "cooklist_report_returning": ["as_of_date", "cohort_week", "window_days", "cohort_size", "returned",
                                  "pct_returned"],
}
# Stand-ins used only by --dry-run (the real tables do not exist yet).
DUMMY = {
    "cooklist_labels": "SELECT CAST(NULL AS STRING) AS event_id, CAST(NULL AS STRING) AS request_event_id, "
                       "CAST(NULL AS STRING) AS session_id, CAST(NULL AS STRING) AS user_id, "
                       "CAST(NULL AS DATE) AS event_date, CAST(NULL AS STRING) AS taxonomy, "
                       "CAST(NULL AS STRING) AS label, CAST(NULL AS STRING) AS model_endpoint, "
                       "CAST(NULL AS TIMESTAMP) AS labeled_at",
    "cooklist_session_facts": "SELECT CAST(NULL AS STRING) AS session_id, CAST(NULL AS STRING) AS user_id, "
                              "CAST(NULL AS DATE) AS session_date, CAST(NULL AS DATE) AS week_start, "
                              "CAST(NULL AS INT64) AS user_msgs, CAST(NULL AS BOOL) AS has_cart_add, "
                              "CAST(NULL AS BOOL) AS was_rated, CAST(NULL AS BOOL) AS has_thumbs_down, "
                              "CAST(NULL AS BOOL) AS has_frustrated_signal, "
                              "CAST([] AS ARRAY<STRING>) AS request_types, CAST(NULL AS BOOL) AS had_failed_reply, "
                              "CAST(NULL AS STRING) AS session_outcome",
    "cooklist_report_returning": "SELECT CAST(NULL AS DATE) AS as_of_date, CAST(NULL AS DATE) AS cohort_week, "
                                 "CAST(NULL AS INT64) AS window_days, CAST(NULL AS INT64) AS cohort_size, "
                                 "CAST(NULL AS INT64) AS returned, CAST(NULL AS FLOAT64) AS pct_returned",
}


def real(table: str) -> str:
    return f"`{DST}.{table}`"


def tbl(table: str, dry: bool) -> str:
    return f"({DUMMY[table]} FROM (SELECT 1) WHERE FALSE)" if dry else real(table)


def classify(taxonomy: str, input_sql: str) -> str:
    return ct._classify(input_sql, ct.TAXONOMIES[taxonomy])


def window(col: str = "timestamp", margin_before: int = 0) -> str:
    start = "wk_start" if not margin_before else f"DATE_SUB(wk_start, INTERVAL {margin_before} DAY)"
    return f"{col} >= TIMESTAMP({start}) AND {col} < TIMESTAMP(DATE_ADD(wk_end, INTERVAL 1 DAY))"


def user_message_labels(taxonomy: str, dry: bool) -> str:
    tax = ct.TAXONOMIES[taxonomy]
    return f"""
WITH todo AS (
  SELECT e.event_id, e.session_id, e.user_id, DATE(e.timestamp) AS event_date, e.text AS input_text
  FROM `{SRC}.cooklist_events` AS e
  WHERE e.event_type = 'USER_MESSAGE' AND TRIM(IFNULL(e.text, '')) != ''
    AND {window('e.timestamp')}
    AND e.user_id NOT IN UNNEST(automated)
    AND NOT EXISTS (SELECT 1 FROM {tbl('cooklist_labels', dry)} AS l
                    WHERE l.event_id = e.event_id AND l.taxonomy = {ct._sql_str(taxonomy)})
),
-- AI.CLASSIFY is called once per message (referenced exactly once below).
scored AS (
  SELECT event_id, session_id, user_id, event_date,
    {classify(taxonomy, 'input_text')} AS labels
  FROM todo
)
SELECT event_id, CAST(NULL AS STRING) AS request_event_id, session_id, user_id, event_date,
  {ct._sql_str(taxonomy)} AS taxonomy, label, {ct._sql_str(tax['endpoint'])} AS model_endpoint,
  CURRENT_TIMESTAMP() AS labeled_at
FROM scored, UNNEST(IF(labels IS NULL OR ARRAY_LENGTH(labels) = 0, [CAST(NULL AS STRING)], labels)) AS label"""


def reply_outcome_labels(dry: bool) -> str:
    tax = ct.TAXONOMIES["reply_outcome"]
    return f"""
WITH ev AS (
  -- One day of margin before the week so a reply on the first day finds its request.
  SELECT event_id, session_id, user_id, event_type, text, part_index, timestamp
  FROM `{SRC}.cooklist_events`
  WHERE event_type IN ('USER_MESSAGE', 'ASSISTANT_MESSAGE')
    AND {window('timestamp', 1)}
    AND user_id NOT IN UNNEST(automated)
),
-- TOOL_CALL and ADD_TO_CART events are not in ev, so LAG skips them (rule 6).
ordered AS (
  SELECT *, LAG(event_type) OVER w AS prev_type, LAG(event_id) OVER w AS prev_id
  FROM ev WINDOW w AS (PARTITION BY session_id, user_id ORDER BY part_index)
),
todo AS (
  SELECT o.event_id, IF(o.prev_type = 'USER_MESSAGE', o.prev_id, NULL) AS request_event_id,
    o.session_id, o.user_id, DATE(o.timestamp) AS event_date, o.text AS input_text
  FROM ordered AS o
  WHERE o.event_type = 'ASSISTANT_MESSAGE' AND TRIM(IFNULL(o.text, '')) != ''
    AND DATE(o.timestamp) BETWEEN wk_start AND wk_end
    AND NOT EXISTS (SELECT 1 FROM {tbl('cooklist_labels', dry)} AS l
                    WHERE l.event_id = o.event_id AND l.taxonomy = 'reply_outcome')
),
scored AS (
  SELECT event_id, request_event_id, session_id, user_id, event_date,
    {classify('reply_outcome', 'input_text')} AS labels
  FROM todo
)
SELECT event_id, request_event_id, session_id, user_id, event_date, 'reply_outcome' AS taxonomy, label,
  {ct._sql_str(tax['endpoint'])} AS model_endpoint, CURRENT_TIMESTAMP() AS labeled_at
FROM scored, UNNEST(IF(labels IS NULL OR ARRAY_LENGTH(labels) = 0, [CAST(NULL AS STRING)], labels)) AS label"""


def cant_do_reason_labels(dry: bool) -> str:
    tax = ct.TAXONOMIES["cant_do_reason"]
    labels = tbl("cooklist_labels", dry)
    return f"""
WITH failed AS (
  -- Replies labeled as failures this week, linked to the user request they answered.
  SELECT request_event_id, event_id AS reply_event_id, session_id, user_id
  FROM {labels}
  WHERE taxonomy = 'reply_outcome' AND label IN ({FAILURES}) AND request_event_id IS NOT NULL
    AND event_date BETWEEN wk_start AND wk_end
),
todo AS (
  SELECT f.request_event_id AS event_id, f.session_id, f.user_id, DATE(u.timestamp) AS event_date,
    CONCAT('User request: ', u.text, '\\nCooklist reply: ', a.text) AS input_text
  FROM failed AS f
  JOIN `{SRC}.cooklist_events` AS u
    ON u.event_id = f.request_event_id AND {window('u.timestamp', 1)}
  JOIN `{SRC}.cooklist_events` AS a
    ON a.event_id = f.reply_event_id AND {window('a.timestamp', 1)}
  WHERE TRIM(IFNULL(u.text, '')) != '' AND TRIM(IFNULL(a.text, '')) != ''
    AND NOT EXISTS (SELECT 1 FROM {labels} AS l
                    WHERE l.event_id = f.request_event_id AND l.taxonomy = 'cant_do_reason')
),
scored AS (
  SELECT event_id, session_id, user_id, event_date,
    {classify('cant_do_reason', 'input_text')} AS labels
  FROM todo
)
SELECT event_id, CAST(NULL AS STRING) AS request_event_id, session_id, user_id, event_date,
  'cant_do_reason' AS taxonomy, label, {ct._sql_str(tax['endpoint'])} AS model_endpoint,
  CURRENT_TIMESTAMP() AS labeled_at
FROM scored, UNNEST(IF(labels IS NULL OR ARRAY_LENGTH(labels) = 0, [CAST(NULL AS STRING)], labels)) AS label"""


def session_facts(dry: bool) -> str:
    labels = tbl("cooklist_labels", dry)
    return f"""
WITH ev AS (
  SELECT session_id, user_id, event_type, text, timestamp
  FROM `{SRC}.cooklist_events`
  WHERE {window('timestamp')} AND user_id NOT IN UNNEST(automated)
),
base AS (
  SELECT session_id, user_id, DATE(MIN(timestamp)) AS session_date,
    COUNTIF(event_type = 'USER_MESSAGE' AND TRIM(IFNULL(text, '')) != '') AS user_msgs,
    LOGICAL_OR(event_type = 'ADD_TO_CART') AS has_cart_add
  FROM ev GROUP BY session_id, user_id
),
fb AS (
  SELECT session_id, user_id, LOGICAL_OR(is_positive IS NOT NULL) AS was_rated,
    LOGICAL_OR(is_positive = FALSE) AS has_thumbs_down
  FROM `{SRC}.cooklist_feedback`
  WHERE user_id NOT IN UNNEST(automated)
  GROUP BY session_id, user_id
),
lab AS (
  SELECT session_id, user_id,
    LOGICAL_OR(taxonomy = 'user_sentiment' AND label = 'frustrated') AS has_frustrated_signal,
    ARRAY_AGG(DISTINCT IF(taxonomy = 'request_type', label, NULL) IGNORE NULLS) AS request_types,
    LOGICAL_OR(taxonomy = 'reply_outcome' AND label IN ({FAILURES})) AS had_failed_reply
  FROM {labels}
  WHERE event_date BETWEEN wk_start AND wk_end
  GROUP BY session_id, user_id
)
SELECT b.session_id, b.user_id, b.session_date, DATE_TRUNC(b.session_date, WEEK(MONDAY)) AS week_start,
  b.user_msgs, b.has_cart_add, IFNULL(fb.was_rated, FALSE) AS was_rated,
  IFNULL(fb.has_thumbs_down, FALSE) AS has_thumbs_down,
  IFNULL(lab.has_frustrated_signal, FALSE) AS has_frustrated_signal,
  IFNULL(lab.request_types, []) AS request_types, IFNULL(lab.had_failed_reply, FALSE) AS had_failed_reply,
  CAST(NULL AS STRING) AS session_outcome
FROM base AS b
LEFT JOIN fb USING (session_id, user_id)
LEFT JOIN lab USING (session_id, user_id)"""


def report_weekly(dry: bool) -> str:
    return f"""
WITH sf AS (SELECT * FROM {tbl('cooklist_session_facts', dry)} AS s WHERE s.week_start = wk_start),
agg AS (
  SELECT COUNT(*) AS sessions, COUNT(DISTINCT user_id) AS users, COUNTIF(has_cart_add) AS cart_add_sessions,
    COUNTIF(has_frustrated_signal) AS frustrated_sessions
  FROM sf
),
fb AS (
  SELECT COUNT(*) AS rated_replies, COUNTIF(is_positive = FALSE) AS thumbs_down
  FROM `{SRC}.cooklist_feedback`
  WHERE user_id NOT IN UNNEST(automated) AND {window('feedback_timestamp')}
),
rq AS (
  SELECT COUNT(DISTINCT request_event_id) AS requests,
    COUNT(DISTINCT IF(label IN ({FAILURES}), request_event_id, NULL)) AS unhandled_requests
  FROM {tbl('cooklist_labels', dry)}
  WHERE taxonomy = 'reply_outcome' AND label IS NOT NULL AND request_event_id IS NOT NULL
    AND event_date BETWEEN wk_start AND wk_end
)
SELECT wk_start AS as_of_date, agg.sessions, agg.users, agg.cart_add_sessions,
  ROUND(100 * SAFE_DIVIDE(agg.cart_add_sessions, agg.sessions), 1) AS cart_add_pct,
  fb.rated_replies, fb.thumbs_down, ROUND(100 * SAFE_DIVIDE(fb.thumbs_down, fb.rated_replies), 1) AS thumbs_down_pct,
  agg.frustrated_sessions, ROUND(100 * SAFE_DIVIDE(agg.frustrated_sessions, agg.sessions), 1) AS frustrated_pct,
  rq.requests, rq.unhandled_requests, ROUND(100 * SAFE_DIVIDE(rq.unhandled_requests, rq.requests), 1) AS unhandled_pct
FROM agg, fb, rq"""


def report_by_category(dry: bool) -> str:
    labels = tbl("cooklist_labels", dry)
    return f"""
WITH sf AS (SELECT * FROM {tbl('cooklist_session_facts', dry)} AS s WHERE s.week_start = wk_start),
sf_types AS (SELECT t AS category, has_cart_add, has_frustrated_signal FROM sf, UNNEST(request_types) AS t),
sf_tot AS (
  SELECT COUNTIF(has_frustrated_signal) AS frustrated, COUNTIF(NOT has_frustrated_signal) AS not_frustrated FROM sf
),
rt AS (
  SELECT event_id, CONCAT(session_id, '|', user_id) AS sess, label
  FROM {labels} WHERE taxonomy = 'request_type' AND event_date BETWEEN wk_start AND wk_end
),
rt_base AS (SELECT COUNT(DISTINCT IF(label IS NOT NULL, event_id, NULL)) AS base FROM rt),
ur AS (
  SELECT event_id, CONCAT(session_id, '|', user_id) AS sess, label
  FROM {labels} WHERE taxonomy = 'cant_do_reason' AND event_date BETWEEN wk_start AND wk_end
),
ur_base AS (SELECT COUNT(DISTINCT IF(label IS NOT NULL, event_id, NULL)) AS base FROM ur),
td AS (
  SELECT detailed_feedback AS category, COUNT(*) AS n
  FROM `{SRC}.cooklist_feedback`
  WHERE is_positive = FALSE AND user_id NOT IN UNNEST(automated) AND {window('feedback_timestamp')}
  GROUP BY detailed_feedback
)
SELECT wk_start AS as_of_date, 'request_types' AS report, label AS category, COUNT(DISTINCT event_id) AS n,
  COUNT(DISTINCT sess) AS sessions, ANY_VALUE(rt_base.base) AS base,
  ROUND(100 * SAFE_DIVIDE(COUNT(DISTINCT event_id), ANY_VALUE(rt_base.base)), 1) AS pct,
  CAST(NULL AS FLOAT64) AS comparison_pct
FROM rt, rt_base WHERE label IS NOT NULL GROUP BY label
UNION ALL
SELECT wk_start, 'cart_by_request', category, COUNTIF(has_cart_add), COUNT(*), COUNT(*),
  ROUND(100 * SAFE_DIVIDE(COUNTIF(has_cart_add), COUNT(*)), 1), NULL
FROM sf_types GROUP BY category
UNION ALL
SELECT wk_start, 'unhandled_reasons', label, COUNT(DISTINCT event_id), COUNT(DISTINCT sess), ANY_VALUE(ur_base.base),
  ROUND(100 * SAFE_DIVIDE(COUNT(DISTINCT event_id), ANY_VALUE(ur_base.base)), 1), NULL
FROM ur, ur_base WHERE label IS NOT NULL GROUP BY label
UNION ALL
SELECT wk_start, 'thumbs_down_reasons', category, n, NULL, SUM(n) OVER (),
  ROUND(100 * SAFE_DIVIDE(n, SUM(n) OVER ()), 1), NULL
FROM td
UNION ALL
SELECT wk_start, 'frustrated_by_request_type', category, COUNTIF(has_frustrated_signal), NULL,
  ANY_VALUE(sf_tot.frustrated),
  ROUND(100 * SAFE_DIVIDE(COUNTIF(has_frustrated_signal), ANY_VALUE(sf_tot.frustrated)), 1),
  ROUND(100 * SAFE_DIVIDE(COUNTIF(NOT has_frustrated_signal), ANY_VALUE(sf_tot.not_frustrated)), 1)
FROM sf_types, sf_tot GROUP BY category"""


def report_returning(dry: bool) -> str:
    return f"""
WITH sessions AS (
  SELECT DISTINCT session_id, user_id, DATE(timestamp) AS session_date
  FROM `{SRC}.cooklist_events`
  WHERE user_id NOT IN UNNEST(automated)
),
user_first_seen AS (SELECT user_id, MIN(session_date) AS first_seen FROM sessions GROUP BY user_id),
cohort AS (
  -- Only cohort weeks whose full follow-up window has passed, and only if not written yet.
  SELECT user_id, first_seen, DATE_TRUNC(first_seen, WEEK(MONDAY)) AS cohort_week
  FROM user_first_seen
  WHERE DATE_ADD(DATE_TRUNC(first_seen, WEEK(MONDAY)), INTERVAL {6 + WINDOW_DAYS} DAY) <= run_day
    AND DATE_TRUNC(first_seen, WEEK(MONDAY)) NOT IN (
      SELECT cohort_week FROM {tbl('cooklist_report_returning', dry)} WHERE cohort_week IS NOT NULL)
),
user_returns AS (
  SELECT c.user_id, c.cohort_week,
    EXISTS (SELECT 1 FROM sessions AS s WHERE s.user_id = c.user_id AND s.session_date > c.first_seen
            AND s.session_date <= DATE_ADD(c.first_seen, INTERVAL {WINDOW_DAYS} DAY)) AS returned
  FROM cohort AS c
)
SELECT wk_start AS as_of_date, cohort_week, {WINDOW_DAYS} AS window_days, COUNT(*) AS cohort_size,
  COUNTIF(returned) AS returned, ROUND(100 * COUNTIF(returned) / COUNT(*), 1) AS pct_returned
FROM user_returns GROUP BY cohort_week"""


def steps(dry: bool) -> list[tuple[str, str, str, str | None]]:
    """(title, target table, select sql, delete-before-insert statement or None)."""
    return [
        ("1. Label the week's user messages: request type", "cooklist_labels",
         user_message_labels("request_type", dry), None),
        ("2. Label the week's user messages: user sentiment", "cooklist_labels",
         user_message_labels("user_sentiment", dry), None),
        ("3. Label the week's assistant replies: reply outcome", "cooklist_labels",
         reply_outcome_labels(dry), None),
        ("4. Label why failed replies failed: can't-do reason", "cooklist_labels",
         cant_do_reason_labels(dry), None),
        ("5. Rebuild the week's session rows", "cooklist_session_facts", session_facts(dry),
         f"DELETE FROM {real('cooklist_session_facts')} WHERE week_start = wk_start;"),
        ("6. Weekly headline numbers", "cooklist_report_weekly", report_weekly(dry),
         f"DELETE FROM {real('cooklist_report_weekly')} WHERE as_of_date = wk_start;"),
        ("7. Weekly category breakdowns", "cooklist_report_by_category", report_by_category(dry),
         f"DELETE FROM {real('cooklist_report_by_category')} WHERE as_of_date = wk_start;"),
        ("8. Returning-user cohorts that just became eligible", "cooklist_report_returning",
         report_returning(dry), None),
    ]


HEADER = f"""-- cooklist_weekly_job: weekly scheduled query for the Cooklist insights dataset.
-- GENERATED by checks/build_weekly_job_sql.py from the taxonomy files. Edit the generator, not this file.
--
-- Schedule: every Tuesday 05:00. Run as the service account that has read on
--   {SRC}
-- and write on
--   {DST}
-- Each run processes ONE complete week (Monday to Sunday): the week before the week containing @run_date.
--   run date Tuesday 2026-08-25  ->  processes the week of Monday 2026-08-17
-- History: run it once per week with @run_date = each Tuesday from 2026-08-25 (the week of 2026-08-17 is the first
-- week with data) up to the latest complete week, oldest first. Re-running a week is safe: labels skip events that
-- are already labeled, and the report rows for the week are deleted and rewritten.
-- Manual run in the console: replace @run_date in the first DECLARE with a literal, for example DATE '2026-08-25'.
--
-- What it reads: cooklist_events, cooklist_feedback, v_session_summary (to find automated accounts).
-- What it writes: only the five cooklist_* tables in the insights dataset. IDs, labels and counts, no message text.
-- Models: AI.CLASSIFY, endpoint and category lists from the taxonomy files.
--
-- Known limits: a session that spans Sunday to Monday appears in both weeks, each counting only that week's events.
-- Session flags reflect the data present when the week is processed (a thumbs-down given later is not added).

DECLARE run_day DATE DEFAULT @run_date;
DECLARE wk_start DATE DEFAULT DATE_SUB(DATE_TRUNC(run_day, WEEK(MONDAY)), INTERVAL 7 DAY);
DECLARE wk_end DATE DEFAULT DATE_ADD(wk_start, INTERVAL 6 DAY);
-- Automated accounts: users with {THRESHOLD}+ sessions. Computed once here (a subquery inside the big queries
-- would stop partition pruning on the events table).
DECLARE automated ARRAY<STRING> DEFAULT (
  SELECT IFNULL(ARRAY_AGG(user_id), []) FROM (
    SELECT user_id FROM `{SRC}.v_session_summary`
    GROUP BY user_id HAVING COUNT(DISTINCT session_id) >= {THRESHOLD}));
"""


def render_script() -> str:
    parts = [HEADER]
    for title, table, select, delete in steps(False):
        cols = ", ".join(COLS[table])
        parts.append(f"-- {title}")
        if delete:
            parts.append(delete)
        parts.append(f"INSERT INTO {real(table)} ({cols}){select};\n")
    return "\n".join(parts)


def dry_run() -> None:
    from google.cloud import bigquery

    client = bigquery.Client(project=ct.PROJECT)
    automated_ids, _ = ct.automated_accounts()
    subs = {"wk_start": "DATE '2026-08-17'", "wk_end": "DATE '2026-08-23'", "run_day": "DATE '2026-08-25'"}
    ok = True
    for title, table, select, _ in steps(True):
        sql = select.replace("UNNEST(automated)", "UNNEST(@automated_ids)")
        for name, literal in subs.items():
            sql = re.sub(rf"\b{name}\b", literal, sql)
        cfg = bigquery.QueryJobConfig(
            dry_run=True, maximum_bytes_billed=ct.MAX_BYTES_BILLED,
            query_parameters=[bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids)])
        try:
            job = client.query(sql, job_config=cfg)
            cols = [f.name for f in (job.schema or [])]
            want = COLS[table]
            match = "columns match" if cols == want else f"COLUMN MISMATCH {cols} vs {want}"
            ok &= cols == want
            print(f"OK    {title}: {job.total_bytes_processed / 1e9:.2f} GB scanned, {match}")
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(f"FAIL  {title}: {str(exc).splitlines()[0][:300]}")
    print("All SELECTs validated." if ok else "Some steps failed.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.dry_run:
        dry_run()
    else:
        out = ROOT / "sql" / "cooklist_weekly_job.sql"
        out.write_text(render_script(), encoding="utf-8")
        print(f"Wrote {out.relative_to(ROOT)} ({len(out.read_text().splitlines())} lines)")
