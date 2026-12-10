"""Check user_sentiment labels against thumbs up / thumbs down.

Feedback is the only ground truth we have for sentiment. Two tests:

  A. Session level: label every user message in sessions that got a thumbs up or
     down. Thumbs-down sessions should contain more frustrated messages, and
     thumbs-up sessions more satisfied ones.
  B. Reaction (time-aware): label the user's NEXT message after the rated reply.
     This is the most direct test: right after a bad answer, users should sound
     frustrated (or just leave), and after a good one, satisfied.

Prints counts only, never message text.

Run from the project folder:
    .venv/bin/python checks/sentiment_vs_feedback.py                 # 300 per group, last 90 days
    .venv/bin/python checks/sentiment_vs_feedback.py --per-group 150 --days 60
    .venv/bin/python checks/sentiment_vs_feedback.py --dry-run       # scan size only, no model calls

Cost: one Gemini call per labeled message. Test A labels every non-empty user
message in the sampled sessions (roughly 2-5 per session); test B labels at most
one message per rated reply.
"""

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / "cooklist_insights_agent" / ".env")  # before importing the tool
sys.path.insert(0, str(ROOT))

from google.cloud import bigquery  # noqa: E402

from cooklist_insights_agent.classify_tool import (  # noqa: E402
    DATASET,
    MAX_BYTES_BILLED,
    PROJECT,
    TAXONOMIES,
    _classify,
    _sql_str,
    automated_accounts,
)

TAXONOMY = "user_sentiment"
TAX = TAXONOMIES[TAXONOMY]
NAMES = [c["name"] for c in TAX["categories"]]
DS = f"`{PROJECT}.{DATASET}`"
NON_EMPTY = "TRIM(IFNULL(text, '')) != ''"


def session_sql() -> str:
    """Test A: sentiment of all user messages in sessions with feedback."""
    per_session = ",\n    ".join(f"COUNTIF(sentiment = {_sql_str(n)}) AS n_{n}" for n in NAMES)
    sums = ",\n  ".join(f"SUM(n_{n}) AS msgs_{n}" for n in NAMES)
    has = ",\n  ".join(f"COUNTIF(n_{n} > 0) AS sessions_with_{n}" for n in NAMES)
    return f"""
WITH feedback AS (
  -- A session with any thumbs-down counts as thumbs_down.
  SELECT session_id, user_id,
         IF(LOGICAL_OR(NOT is_positive), 'thumbs_down', 'thumbs_up') AS feedback
  FROM {DS}.cooklist_feedback
  WHERE user_id NOT IN UNNEST(@automated_ids)
    AND feedback_timestamp >= TIMESTAMP(@start_date)
  GROUP BY session_id, user_id
),
sampled_sessions AS (
  SELECT * FROM feedback
  WHERE TRUE
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY feedback ORDER BY FARM_FINGERPRINT(CONCAT(session_id, '|', user_id))
  ) <= @per_group
),
messages AS (
  SELECT e.session_id, e.user_id, s.feedback, e.text
  FROM {DS}.cooklist_events AS e
  JOIN sampled_sessions AS s USING (session_id, user_id)
  WHERE e.event_type = 'USER_MESSAGE'
    AND e.timestamp >= TIMESTAMP(DATE_SUB(@start_date, INTERVAL 1 DAY))
    AND {NON_EMPTY}
),
-- Referenced exactly once: BigQuery re-runs a WITH step at every reference.
labeled AS (
  SELECT session_id, user_id, feedback,
         {_classify("text", TAX)}[SAFE_OFFSET(0)] AS sentiment
  FROM messages
),
per_session AS (
  SELECT feedback, session_id, user_id,
    COUNT(*) AS n_messages,
    COUNTIF(sentiment IS NULL) AS n_unlabeled,
    {per_session}
  FROM labeled
  GROUP BY feedback, session_id, user_id
)
SELECT
  feedback,
  COUNT(*) AS sessions,
  SUM(n_messages) AS messages,
  SUM(n_unlabeled) AS unlabeled,
  {has},
  {sums}
FROM per_session
GROUP BY feedback
"""


def reaction_sql() -> str:
    """Test B: sentiment of the user's next message after each rated reply."""
    counts = ",\n  ".join(f"COUNTIF(sentiment = {_sql_str(n)}) AS r_{n}" for n in NAMES)
    return f"""
WITH rated AS (
  SELECT f.feedback_event_id, f.session_id, f.user_id, t.part_index AS rated_part,
         IF(f.is_positive, 'thumbs_up', 'thumbs_down') AS feedback
  FROM {DS}.cooklist_feedback AS f
  JOIN (
    SELECT event_id, session_id, user_id, part_index
    FROM {DS}.cooklist_events
    WHERE timestamp >= TIMESTAMP(DATE_SUB(@start_date, INTERVAL 1 DAY))
  ) AS t
    ON t.event_id = f.target_event_id AND t.session_id = f.session_id AND t.user_id = f.user_id
  WHERE f.user_id NOT IN UNNEST(@automated_ids)
    AND f.feedback_timestamp >= TIMESTAMP(@start_date)
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY f.is_positive ORDER BY FARM_FINGERPRINT(f.feedback_event_id)
  ) <= @per_group
),
reactions AS (
  -- The first user message after the rated reply, if any (NULL = user left).
  SELECT r.feedback_event_id, r.feedback, e.text
  FROM rated AS r
  LEFT JOIN (
    SELECT session_id, user_id, part_index, text
    FROM {DS}.cooklist_events
    WHERE event_type = 'USER_MESSAGE'
      AND timestamp >= TIMESTAMP(DATE_SUB(@start_date, INTERVAL 1 DAY))
  ) AS e
    ON e.session_id = r.session_id AND e.user_id = r.user_id AND e.part_index > r.rated_part
  WHERE TRUE
  QUALIFY ROW_NUMBER() OVER (PARTITION BY r.feedback_event_id ORDER BY e.part_index) = 1
),
-- Referenced exactly once. CASE skips the model call when there is no follow-up.
labeled AS (
  SELECT feedback,
    {NON_EMPTY} AS has_followup,
    CASE WHEN {NON_EMPTY} THEN {_classify("text", TAX)}[SAFE_OFFSET(0)] END AS sentiment
  FROM reactions
)
SELECT
  feedback,
  COUNT(*) AS rated_replies,
  COUNTIF(has_followup) AS followups,
  COUNTIF(has_followup AND sentiment IS NULL) AS unlabeled,
  {counts}
FROM labeled
GROUP BY feedback
"""


def share(part, whole):
    return part / whole if whole else None


def fmt(x):
    return "   n/a" if x is None else f"{100 * x:5.1f}%"


def lift(a, b):
    if a is None or b is None or b == 0:
        return "  n/a"
    return f"{a / b:4.1f}x"


def row(label, up, down, highlight=""):
    print(f"  {label:34}{fmt(up):>11}{fmt(down):>13}   {highlight}")


def run(client, sql, params, dry_run):
    job_config = bigquery.QueryJobConfig(
        dry_run=dry_run,
        maximum_bytes_billed=MAX_BYTES_BILLED,
        query_parameters=params,
        labels={"app": "cooklist-insights-agent", "check": "sentiment-vs-feedback"},
    )
    job = client.query(sql, job_config=job_config)
    if dry_run:
        return job.total_bytes_processed
    return {r["feedback"]: dict(r) for r in job.result()}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--per-group", type=int, default=300)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    start = date.today() - timedelta(days=args.days)
    ids, _ = automated_accounts()
    params = [
        bigquery.ScalarQueryParameter("per_group", "INT64", args.per_group),
        bigquery.ScalarQueryParameter("start_date", "DATE", start),
        bigquery.ArrayQueryParameter("automated_ids", "STRING", ids),
    ]
    client = bigquery.Client(project=PROJECT)

    if args.dry_run:
        for name, sql in [("A (session level)", session_sql()), ("B (reaction)", reaction_sql())]:
            print(f"Test {name}: scans {run(client, sql, params, True) / 1e9:.2f} GB")
        return

    print(f"\nuser_sentiment {TAX['version']} ({TAX['status']}) vs feedback")
    print(f"{PROJECT}.{DATASET}, feedback since {start}, up to {args.per_group} per group, "
          f"{len(ids)} automated account(s) excluded.")

    # ---- Test A ----
    a = run(client, session_sql(), params, False)
    up, down = a.get("thumbs_up"), a.get("thumbs_down")
    print(f"\nA. SESSION LEVEL{'':20}{'thumbs_up':>11}{'thumbs_down':>13}")
    print(f"  {'sessions':34}{(up or {}).get('sessions', 0):>11,}{(down or {}).get('sessions', 0):>13,}")
    print(f"  {'user messages labeled':34}{(up or {}).get('messages', 0):>11,}{(down or {}).get('messages', 0):>13,}")
    if up and down:
        print("  Share of messages labeled:")
        for n in NAMES:
            u, d = share(up[f"msgs_{n}"], up["messages"]), share(down[f"msgs_{n}"], down["messages"])
            row(f"  {n}", u, d)
        print("  Sessions with at least one:")
        for n in NAMES:
            u = share(up[f"sessions_with_{n}"], up["sessions"])
            d = share(down[f"sessions_with_{n}"], down["sessions"])
            row(f"  {n} message", u, d)

    # ---- Test B ----
    b = run(client, reaction_sql(), params, False)
    bu, bd = b.get("thumbs_up"), b.get("thumbs_down")
    print(f"\nB. NEXT MESSAGE AFTER RATED REPLY{'':3}{'thumbs_up':>11}{'thumbs_down':>13}")
    print(f"  {'rated replies':34}{(bu or {}).get('rated_replies', 0):>11,}{(bd or {}).get('rated_replies', 0):>13,}")
    if bu and bd:
        row("user left (no typed follow-up)",
            1 - share(bu["followups"], bu["rated_replies"]),
            1 - share(bd["followups"], bd["rated_replies"]))
        print("  Of the follow-ups, share labeled:")
        for n in NAMES:
            row(f"  {n}", share(bu[f"r_{n}"], bu["followups"]), share(bd[f"r_{n}"], bd["followups"]))

    # ---- Verdict ----
    print("\nVERDICT (want >= 2x in the expected direction; ~1x means no signal)")
    if up and down:
        print(f"  A. frustrated messages, down vs up:      "
              f"{lift(share(down['msgs_frustrated'], down['messages']), share(up['msgs_frustrated'], up['messages']))}")
        print(f"  A. sessions with satisfied, up vs down:  "
              f"{lift(share(up['sessions_with_satisfied'], up['sessions']), share(down['sessions_with_satisfied'], down['sessions']))}")
    if bu and bd:
        print(f"  B. frustrated follow-ups, down vs up:    "
              f"{lift(share(bd['r_frustrated'], bd['followups']), share(bu['r_frustrated'], bu['followups']))}")
        print(f"  B. satisfied follow-ups, up vs down:     "
              f"{lift(share(bu['r_satisfied'], bu['followups']), share(bd['r_satisfied'], bd['followups']))}")
    print("  Note: with a few hundred per group, small shares (under ~5%) are noisy; "
          "treat lifts on them as direction, not precise values.")


if __name__ == "__main__":
    main()
