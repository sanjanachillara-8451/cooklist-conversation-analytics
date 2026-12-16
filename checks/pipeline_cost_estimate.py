"""Size and cost estimate for the daily labeling pipeline. Read-only; prints counts only.

Measures, on the configured prod dataset (excluding the automated account):
  - user messages: total, per day, distinct texts, how many are repeats / button taps
  - how many NEW distinct texts appear per day (what a deduplicated daily job labels)
  - assistant replies and sessions per day
Then turns those into Gemini call counts and a rough dollar range.

Run from the project folder:
    .venv/bin/python checks/pipeline_cost_estimate.py --dry-run   # scan sizes only
    .venv/bin/python checks/pipeline_cost_estimate.py

The dollar figures use PRICE_* below. Check them against the current Vertex AI /
BigQuery pricing page before quoting them to anyone: prices change, and I could not
verify them from here.
"""

import argparse
import statistics
import sys
from datetime import date, timedelta
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / "cooklist_insights_agent" / ".env")
sys.path.insert(0, str(ROOT))

from google.cloud import bigquery  # noqa: E402

from cooklist_insights_agent.classify_tool import (  # noqa: E402
    DATASET,
    MAX_BYTES_BILLED,
    PROJECT,
    TAXONOMIES,
    automated_accounts,
)

# ---- assumptions (edit these) ------------------------------------------------
PRICE_INPUT_PER_M = 0.30    # USD per 1M input tokens, Gemini 2.5 Flash list price (verify!)
PRICE_OUTPUT_PER_M = 2.50   # USD per 1M output tokens (verify!)
CHARS_PER_TOKEN = 4         # rough rule of thumb for English text
OUTPUT_TOKENS_PER_CALL = 10 # a label name or two
CALL_OVERHEAD_TOKENS = 150  # AI.CLASSIFY's own wrapper text (a guess)
FAILED_REPLY_SHARE = 0.08   # share of replies that are cannot_help_or_redirected/error (stage sample: 8%)
RANGE = (0.5, 2.0)          # report cost as low..high around the estimate, since inputs are guesses
START = date(2026, 8, 17)   # earliest conversational data
# -----------------------------------------------------------------------------

DS = f"`{PROJECT}.{DATASET}`"
ADJ = "(@auto_ids)"


def run(client, sql, params, dry):
    cfg = bigquery.QueryJobConfig(
        dry_run=dry,
        maximum_bytes_billed=MAX_BYTES_BILLED,
        query_parameters=params,
        labels={"app": "cooklist-insights-agent", "check": "pipeline-cost-estimate"},
    )
    job = client.query(sql, job_config=cfg)
    return job.total_bytes_processed if dry else list(job.result())


USER_STATS = f"""
WITH m AS (
  SELECT DATE(timestamp) AS d, LOWER(TRIM(text)) AS t
  FROM {DS}.cooklist_events
  WHERE event_type = 'USER_MESSAGE' AND TRIM(IFNULL(text, '')) != ''
    AND user_id NOT IN UNNEST(@auto_ids) AND timestamp >= TIMESTAMP(@start)
),
firsts AS (SELECT t, MIN(d) AS first_day, COUNT(*) AS c FROM m GROUP BY t),
top50 AS (SELECT c FROM firsts ORDER BY c DESC LIMIT 50)
SELECT
  (SELECT COUNT(*) FROM m) AS total_msgs,
  (SELECT COUNT(*) FROM firsts) AS distinct_texts,
  (SELECT SUM(c) FROM top50) AS top50_msgs,
  (SELECT SUM(c) FROM firsts WHERE c >= 10) AS msgs_in_texts_seen_10plus,
  (SELECT COUNT(*) FROM firsts WHERE c >= 10) AS texts_seen_10plus,
  (SELECT AVG(LENGTH(t)) FROM m) AS avg_chars,
  (SELECT MIN(d) FROM m) AS first_day,
  (SELECT MAX(d) FROM m) AS last_day
"""

USER_DAILY = f"""
WITH m AS (
  SELECT DATE(timestamp) AS d, LOWER(TRIM(text)) AS t
  FROM {DS}.cooklist_events
  WHERE event_type = 'USER_MESSAGE' AND TRIM(IFNULL(text, '')) != ''
    AND user_id NOT IN UNNEST(@auto_ids) AND timestamp >= TIMESTAMP(@start)
),
firsts AS (SELECT t, MIN(d) AS first_day FROM m GROUP BY t)
SELECT m.d AS day, COUNT(*) AS msgs, COUNTIF(f.first_day = m.d) AS new_texts
FROM m JOIN firsts AS f USING (t)
GROUP BY m.d
HAVING m.d < CURRENT_DATE()  -- skip the partial current day
ORDER BY m.d
"""

# No text column needed for counts, so this scan is small. Reply length uses the last 30 days only.
OTHER_DAILY = f"""
SELECT DATE(timestamp) AS day,
  COUNTIF(event_type = 'ASSISTANT_MESSAGE') AS replies,
  COUNT(DISTINCT IF(event_type IN ('USER_MESSAGE','ASSISTANT_MESSAGE'), CONCAT(session_id, '|', user_id), NULL)) AS sessions
FROM {DS}.cooklist_events
WHERE user_id NOT IN UNNEST(@auto_ids) AND timestamp >= TIMESTAMP(@start)
GROUP BY day HAVING day < CURRENT_DATE() ORDER BY day
"""

REPLY_LEN = f"""
SELECT AVG(LENGTH(text)) AS avg_reply_chars
FROM {DS}.cooklist_events
WHERE event_type = 'ASSISTANT_MESSAGE' AND TRIM(IFNULL(text, '')) != ''
  AND user_id NOT IN UNNEST(@auto_ids)
  AND timestamp >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY))
"""


def prompt_overhead_tokens(name: str) -> int:
    tax = TAXONOMIES[name]
    chars = sum(len(c["name"]) + len(c["description"]) for c in tax["categories"])
    return int(chars / CHARS_PER_TOKEN) + CALL_OVERHEAD_TOKENS


def dollars(calls: float, in_tokens_per_call: float) -> float:
    return calls * (in_tokens_per_call * PRICE_INPUT_PER_M + OUTPUT_TOKENS_PER_CALL * PRICE_OUTPUT_PER_M) / 1e6


def money(x: float) -> str:
    lo, hi = x * RANGE[0], x * RANGE[1]
    return f"${lo:,.0f}-{hi:,.0f}" if hi >= 10 else f"${lo:,.2f}-{hi:,.2f}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    ids, auto_sessions = automated_accounts()
    params = [
        bigquery.ArrayQueryParameter("auto_ids", "STRING", ids),
        bigquery.ScalarQueryParameter("start", "DATE", START),
    ]
    client = bigquery.Client(project=PROJECT)
    queries = [("user stats", USER_STATS), ("user daily", USER_DAILY),
               ("replies/sessions daily", OTHER_DAILY), ("reply length (30d)", REPLY_LEN)]

    if args.dry_run:
        total = 0
        for name, sql in queries:
            b = run(client, sql, params, True)
            total += b
            print(f"  {name:26} scans {b / 1e9:5.2f} GB")
        print(f"  {'total':26} scans {total / 1e9:5.2f} GB  (about ${total / 1e12 * 6.25:.3f} at on-demand rates)")
        return

    s = dict(run(client, USER_STATS, params, False)[0])
    daily = [dict(r) for r in run(client, USER_DAILY, params, False)]
    other = [dict(r) for r in run(client, OTHER_DAILY, params, False)]
    reply_chars = run(client, REPLY_LEN, params, False)[0]["avg_reply_chars"] or 0

    total, distinct = s["total_msgs"], s["distinct_texts"]
    days = len(daily)
    last30 = daily[-30:]
    last7 = daily[-7:]
    per_day_msgs = statistics.mean(r["msgs"] for r in last30)
    per_day_new = statistics.mean(r["new_texts"] for r in last30)
    per_day_new7 = statistics.mean(r["new_texts"] for r in last7)
    replies_total = sum(r["replies"] for r in other)
    replies_day = statistics.mean(r["replies"] for r in other[-30:])
    sessions_day = statistics.mean(r["sessions"] for r in other[-30:])
    msg_tokens = s["avg_chars"] / CHARS_PER_TOKEN
    reply_tokens = reply_chars / CHARS_PER_TOKEN

    print(f"\nData: {PROJECT}.{DATASET}")
    print(f"Window: {s['first_day']} to {s['last_day']} ({days} full days); automated account excluded "
          f"({len(ids)} account, {auto_sessions:,} sessions)\n")

    print("USER MESSAGES (non-empty)")
    print(f"  total                                {total:>12,}")
    print(f"  per day, last 30 days (avg)          {per_day_msgs:>12,.0f}")
    print(f"  distinct texts (lowercased)          {distinct:>12,}   ({100 * (1 - distinct / total):.0f}% of messages are repeats)")
    print(f"  top 50 texts cover                   {s['top50_msgs']:>12,}   ({100 * s['top50_msgs'] / total:.1f}% of messages)")
    print(f"  texts seen 10+ times: {s['texts_seen_10plus']:,} texts cover {100 * s['msgs_in_texts_seen_10plus'] / total:.1f}% of messages")
    print(f"  NEW distinct texts per day, last 30d {per_day_new:>12,.0f}   (last 7d: {per_day_new7:,.0f})")
    print(f"  avg length                           {s['avg_chars']:>9,.0f} chars (~{msg_tokens:.0f} tokens)")
    print("ASSISTANT REPLIES / SESSIONS")
    print(f"  replies total                        {replies_total:>12,}   per day (30d avg): {replies_day:,.0f}")
    print(f"  sessions per day (30d avg)           {sessions_day:>12,.0f}")
    print(f"  avg reply length                     {reply_chars:>9,.0f} chars (~{reply_tokens:.0f} tokens)")

    print(f"\nGEMINI CALLS AND COST   (list price ${PRICE_INPUT_PER_M}/${PRICE_OUTPUT_PER_M} per 1M in/out tokens; "
          f"shown as a {RANGE[0]}x-{RANGE[1]}x range because inputs are estimates)")
    print(f"  {'list':16}{'method':22}{'backfill calls':>16}{'backfill $':>14}{'daily calls':>13}{'daily $':>12}")
    rows = []
    for name in ("request_type", "user_sentiment"):
        tok = prompt_overhead_tokens(name) + msg_tokens
        rows.append((name, "label every message", total, dollars(total, tok), per_day_msgs, dollars(per_day_msgs, tok)))
        rows.append((name, "dedupe distinct texts", distinct, dollars(distinct, tok), per_day_new, dollars(per_day_new, tok)))
    tok = prompt_overhead_tokens("reply_outcome") + reply_tokens
    rows.append(("reply_outcome", "label every reply", replies_total, dollars(replies_total, tok), replies_day, dollars(replies_day, tok)))
    failed_total, failed_day = replies_total * FAILED_REPLY_SHARE, replies_day * FAILED_REPLY_SHARE
    tok2 = prompt_overhead_tokens("cant_do_reason") + msg_tokens + reply_tokens
    rows.append(("cant_do_reason", f"failed only (~{FAILED_REPLY_SHARE:.0%})", failed_total, dollars(failed_total, tok2),
                 failed_day, dollars(failed_day, tok2)))
    for name, method, bc, bd, dc, dd in rows:
        print(f"  {name:16}{method:22}{bc:>16,.0f}{money(bd):>14}{dc:>13,.0f}{money(dd):>12}")

    best = [r for r in rows if r[1].startswith(("dedupe", "label every reply", "failed"))]
    print(f"\n  Recommended setup (dedupe user messages + all replies + failed reasons):")
    print(f"    backfill: {sum(r[2] for r in best):,.0f} calls, {money(sum(r[3] for r in best))} one-time")
    print(f"    daily:    {sum(r[4] for r in best):,.0f} calls, {money(sum(r[5] for r in best))} per day"
          f"  (~{money(sum(r[5] for r in best) * 30)} per month)")
    print("\nNotes: dedupe treats identical lowercased texts as one label, which is valid for request_type "
          "and sentiment only if the same text always means the same thing (true for taps; "
          "arguable for short replies like 'no'). Reply text is the biggest cost driver.")


if __name__ == "__main__":
    main()
