"""Cross-check the plain-SQL numbers the dashboard shows against independent recounts.

    .venv/bin/python checks/crosscheck_numbers.py
    .venv/bin/python checks/crosscheck_numbers.py --raw-day 2026-12-08   # also reconcile one raw export day

Each dashboard number is recomputed with a different query (different shape, not a copy) and compared.
PASS = matches. FAIL = differs, investigate. INFO = context, not a pass/fail test.
Prints counts only. No message text is read or printed.
"""

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from google.cloud import bigquery  # noqa: E402

from cooklist_insights_agent import classify_tool as ct  # noqa: E402

DS = f"`{ct.PROJECT}.{ct.DATASET}`"
RAW = f"`{ct.PROJECT}.kr_apaasg_cooklist_raw_prod.cooklist_conversations_raw`"
WINDOW_DAYS = 90
client = bigquery.Client(project=ct.PROJECT)
rows_out: list[tuple[str, str, str]] = []


def q(sql: str, params=None, cap_gb: int = 10) -> list[dict]:
    cfg = bigquery.QueryJobConfig(query_parameters=params or [], maximum_bytes_billed=cap_gb * 1024**3,
                                  labels={"app": "cooklist-insights-agent", "tool": "crosscheck"})
    return [dict(r) for r in client.query(sql, job_config=cfg).result()]


def record(name: str, ok: bool | None, detail: str):
    rows_out.append(("INFO" if ok is None else "PASS" if ok else "FAIL", name, detail))


def same(name: str, tool_value, check_value, tol: float = 0.0):
    ok = abs(tool_value - check_value) <= tol * max(abs(check_value), 1)
    record(name, ok, f"tool={tool_value:,} recount={check_value:,}")


def main(raw_day: str | None):
    today = date.today()
    start = today - timedelta(days=WINDOW_DAYS)
    auto_ids, auto_sessions = ct.automated_accounts()
    p_auto = bigquery.ArrayQueryParameter("auto", "STRING", auto_ids)
    p_start = bigquery.ScalarQueryParameter("start", "DATE", start)

    # ---- automated account ----
    r = q(f"""SELECT COUNT(*) accounts, SUM(s) sessions FROM (
                SELECT user_id, COUNT(DISTINCT session_id) s FROM {DS}.cooklist_events GROUP BY 1 HAVING s >= 200)""")[0]
    same("automated accounts (200+ sessions)", len(auto_ids), r["accounts"])
    same("sessions from automated accounts", auto_sessions, r["sessions"], tol=0.001)

    # ---- sessions and cart adds ----
    so = ct.sessions_overview(start_date=start.isoformat())
    r = q(f"""SELECT COUNT(DISTINCT CONCAT(session_id, '|', user_id)) sessions,
                     COUNT(DISTINCT IF(event_type = 'ADD_TO_CART', CONCAT(session_id, '|', user_id), NULL)) cart_sessions
              FROM {DS}.cooklist_events
              WHERE timestamp >= TIMESTAMP(@start) AND user_id NOT IN UNNEST(@auto)""", [p_start, p_auto])[0]
    same("sessions, last 90 days", so["total_sessions"], r["sessions"])
    same("sessions with a cart add", so["total_cart_add_sessions"], r["cart_sessions"])
    wk = so["weekly"]
    same("weekly sessions add up to total", sum(w["sessions"] for w in wk), so["total_sessions"])
    bad = [w["week"] for w in wk if w["sessions"] and abs(w["cart_add_pct"] - 100 * w["cart_add_sessions"] / w["sessions"]) > 0.06]
    record("weekly cart-add % matches its own counts", not bad, f"{len(wk)} weeks, mismatches: {bad or 'none'}")
    v = q(f"""SELECT COUNT(*) n FROM (SELECT DISTINCT session_id, user_id FROM {DS}.v_session_summary
              WHERE session_date >= @start AND user_id NOT IN UNNEST(@auto))""", [p_start, p_auto])[0]["n"]
    record("sessions per v_session_summary (other route)", abs(v - so["total_sessions"]) <= 0.01 * v,
           f"tool={so['total_sessions']:,} view={v:,} (view dates sessions by first event, so a small boundary gap is expected)")

    # ---- thumbs up/down ----
    td = ct.thumbs_down_reasons(start_date=start.isoformat())
    fb = ct.feedback_by_week(start_date=start.isoformat())
    r = q(f"""SELECT COUNT(*) ratings, COUNTIF(is_positive = FALSE) neg, COUNTIF(is_positive IS NULL) unknown
              FROM {DS}.cooklist_feedback
              WHERE feedback_timestamp >= TIMESTAMP(@start) AND user_id NOT IN UNNEST(@auto)""", [p_start, p_auto])[0]
    same("thumbs-downs, last 90 days", td["total_negative_feedback"], r["neg"])
    same("thumbs-down reasons add up to total", sum(x["count"] for x in td["reasons"]), td["total_negative_feedback"])
    same("weekly thumbs-downs add up to total", sum(w["thumbs_down"] for w in fb["weekly"]), r["neg"])
    same("weekly ratings add up to total ratings", sum(w["ratings"] for w in fb["weekly"]), r["ratings"])
    record("feedback rows with no up/down value", None, f"{r['unknown']:,} of {r['ratings']:,} ratings have is_positive NULL")
    o = q(f"""SELECT COUNT(*) n, COUNTIF(e.event_id IS NULL) orphans FROM {DS}.cooklist_feedback f
              LEFT JOIN {DS}.cooklist_events e ON e.event_id = f.target_event_id
              WHERE f.feedback_timestamp >= TIMESTAMP(@start) AND f.user_id NOT IN UNNEST(@auto)""", [p_start, p_auto])[0]
    record("feedback points at a real message", o["orphans"] == 0,
           f"{o['orphans']:,} of {o['n']:,} ratings have no matching event_id (rated message missing from events)")

    # ---- returning users ----
    ru = ct.returning_users_cohort()
    cutoff = today - timedelta(days=ct.RETURN_WINDOW_DAYS)
    r = q(f"""WITH d AS (SELECT DISTINCT user_id, DATE(timestamp) dte FROM {DS}.cooklist_events WHERE user_id NOT IN UNNEST(@auto)),
                   f AS (SELECT user_id, MIN(dte) first_seen FROM d GROUP BY 1 HAVING first_seen <= @cutoff)
              SELECT COUNT(DISTINCT f.user_id) cohort, COUNT(DISTINCT IF(d.user_id IS NOT NULL, f.user_id, NULL)) returned
              FROM f LEFT JOIN d ON d.user_id = f.user_id AND d.dte > f.first_seen
                AND d.dte <= DATE_ADD(f.first_seen, INTERVAL {ct.RETURN_WINDOW_DAYS} DAY)""",
          [bigquery.ScalarQueryParameter("cutoff", "DATE", cutoff), p_auto])[0]
    same("users in return cohorts", ru["overall_cohort_size"], r["cohort"])
    same("users who returned within 30 days", ru["overall_returned"], r["returned"])

    # ---- raw export vs curated tables, one day ----
    if raw_day:
        day = f"%export_date={raw_day}%"
        rawc = q(f"""SELECT COUNT(DISTINCT chat_session_id) sessions,
                       COUNTIF(JSON_VALUE(it, '$.type') = 'chat_message') chat_messages,
                       COUNTIF(JSON_VALUE(it, '$.type') = 'tool_call_summary') tool_calls,
                       COUNTIF(JSON_VALUE(it, '$.type') = 'interaction') interactions,
                       COUNTIF(JSON_VALUE(it, '$.type') = 'report') reports,
                       COUNTIF(JSON_VALUE(it, '$.type') = 'product_bundle') bundles
                     FROM {RAW}, UNNEST(JSON_QUERY_ARRAY(items)) it WHERE _FILE_NAME LIKE @day""",
                 [bigquery.ScalarQueryParameter("day", "STRING", day)], cap_gb=3)[0]
        cur = q(f"""WITH s AS (SELECT DISTINCT CAST(chat_session_id AS STRING) sid FROM {RAW} WHERE _FILE_NAME LIKE @day)
                    SELECT COUNT(DISTINCT e.session_id) sessions,
                      COUNTIF(e.event_type IN ('USER_MESSAGE', 'ASSISTANT_MESSAGE')) chat_messages,
                      COUNTIF(e.event_type = 'TOOL_CALL') tool_calls, COUNTIF(e.event_type = 'ADD_TO_CART') interactions
                    FROM {DS}.cooklist_events e JOIN s ON s.sid = e.session_id""",
                [bigquery.ScalarQueryParameter("day", "STRING", day)], cap_gb=3)[0]
        rep = q(f"""WITH s AS (SELECT DISTINCT CAST(chat_session_id AS STRING) sid FROM {RAW} WHERE _FILE_NAME LIKE @day)
                    SELECT COUNT(*) reports FROM {DS}.cooklist_feedback f JOIN s ON s.sid = f.session_id""",
                [bigquery.ScalarQueryParameter("day", "STRING", day)], cap_gb=3)[0]
        # A later export can hold a longer copy of the same session, so curated >= this file is expected.
        for label, a, b in [("sessions", rawc["sessions"], cur["sessions"]),
                            ("messages (user + assistant)", rawc["chat_messages"], cur["chat_messages"]),
                            ("tool calls", rawc["tool_calls"], cur["tool_calls"]),
                            ("cart adds (interactions)", rawc["interactions"], cur["interactions"]),
                            ("thumbs up/down reports", rawc["reports"], rep["reports"])]:
            record(f"raw {raw_day} vs curated: {label}", b >= a,
                   f"raw file={a:,} curated={b:,}" + (f" (curated has {b - a:,} more, e.g. from later exports)" if b > a else
                                                     " (nothing lost)" if b == a else f"  LOST {a - b:,}"))
        record("raw items the curated tables do not carry", None,
               f"{rawc['bundles']:,} product_bundle items in the {raw_day} file; the curated table has no event type for them")

    width = max(len(n) for _, n, _ in rows_out)
    for status, name, detail in rows_out:
        print(f"{status:4s}  {name:{width}s}  {detail}")
    fails = sum(s == "FAIL" for s, _, _ in rows_out)
    print(f"\n{sum(s == 'PASS' for s, _, _ in rows_out)} passed, {fails} failed, "
          f"{sum(s == 'INFO' for s, _, _ in rows_out)} info.  Window: {start} to today.  Dataset: {ct.PROJECT}.{ct.DATASET}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw-day", help="export date to reconcile, e.g. 2026-12-08 (reads the raw table, counts only)")
    main(ap.parse_args().raw_day)
