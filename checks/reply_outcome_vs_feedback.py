"""Check reply_outcome labels against thumbs up / thumbs down.

Feedback is the only ground truth available for how a reply went. The rated reply
(cooklist_feedback.target_event_id) is labeled with reply_outcome on its FULL text, then:
  - replies that got a thumbs-down should be labeled as failures more often
    (cannot_help_or_redirected, error_or_no_result)
  - replies that got a thumbs-up should be labeled `answered` more often

Prints counts only, never message text.

Run from the project folder:
    .venv/bin/python checks/reply_outcome_vs_feedback.py --dry-run       # scan size only, no model calls
    .venv/bin/python checks/reply_outcome_vs_feedback.py                 # 300 per group, last 30 days
    .venv/bin/python checks/reply_outcome_vs_feedback.py --per-group 200 --days 45

Cost: one Gemini call per sampled rated reply (2 x per-group). Replies are long text, so the
scan is a few GB; the 30-day default matches the window the live tools use for replies.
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
    FAILURE_OUTCOMES,
    MAX_BYTES_BILLED,
    PROJECT,
    TAXONOMIES,
    _classify,
    _sql_str,
    automated_accounts,
)

TAXONOMY = "reply_outcome"
TAX = TAXONOMIES[TAXONOMY]
NAMES = [c["name"] for c in TAX["categories"]]
DS = f"`{PROJECT}.{DATASET}`"


def outcome_sql() -> str:
    counts = ",\n  ".join(f"COUNTIF(outcome = {_sql_str(n)}) AS o_{n}" for n in NAMES)
    failures = ", ".join(_sql_str(o) for o in FAILURE_OUTCOMES)
    return f"""
WITH rated AS (
  -- One row per rated assistant reply that has text. A reply with both a thumbs-up and a
  -- thumbs-down is not expected; keep the feedback row as is.
  SELECT f.feedback_event_id, IF(f.is_positive, 'thumbs_up', 'thumbs_down') AS feedback, e.text
  FROM {DS}.cooklist_feedback AS f
  JOIN {DS}.cooklist_events AS e
    ON e.event_id = f.target_event_id AND e.session_id = f.session_id AND e.user_id = f.user_id
  WHERE f.user_id NOT IN UNNEST(@automated_ids)
    AND f.is_positive IS NOT NULL
    AND f.feedback_timestamp >= TIMESTAMP(@start_date)
    AND e.timestamp >= TIMESTAMP(DATE_SUB(@start_date, INTERVAL 1 DAY))
    AND e.event_type = 'ASSISTANT_MESSAGE'
    AND TRIM(IFNULL(e.text, '')) != ''
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY f.is_positive ORDER BY FARM_FINGERPRINT(f.feedback_event_id)
  ) <= @per_group
),
-- Referenced exactly once: BigQuery re-runs a WITH step at every reference.
labeled AS (
  SELECT feedback, {_classify("text", TAX)}[SAFE_OFFSET(0)] AS outcome
  FROM rated
)
SELECT
  feedback,
  COUNT(*) AS replies,
  COUNTIF(outcome IS NULL) AS unlabeled,
  COUNTIF(outcome IN ({failures})) AS failures,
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


def run(client, params, dry_run):
    job_config = bigquery.QueryJobConfig(
        dry_run=dry_run,
        maximum_bytes_billed=MAX_BYTES_BILLED,
        query_parameters=params,
        labels={"app": "cooklist-insights-agent", "check": "reply-outcome-vs-feedback"},
    )
    job = client.query(outcome_sql(), job_config=job_config)
    if dry_run:
        return job.total_bytes_processed
    return {r["feedback"]: dict(r) for r in job.result()}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--per-group", type=int, default=300)
    parser.add_argument("--days", type=int, default=30)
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
        print(f"Scans {run(client, params, True) / 1e9:.2f} GB, "
              f"about {2 * args.per_group} model calls at most.")
        return

    print("\nreply_outcome vs feedback")
    print(f"{PROJECT}.{DATASET}, feedback since {start}, up to {args.per_group} per group, "
          f"{len(ids)} automated account(s) excluded.")

    res = run(client, params, False)
    up, down = res.get("thumbs_up"), res.get("thumbs_down")
    print(f"\n{'':36}{'thumbs_up':>11}{'thumbs_down':>13}")
    print(f"  {'rated replies sampled':34}{(up or {}).get('replies', 0):>11,}{(down or {}).get('replies', 0):>13,}")
    if not (up and down):
        print("  Need both groups to compare; widen --days.")
        return
    print(f"  {'unlabeled':34}{up['unlabeled']:>11,}{down['unlabeled']:>13,}")
    print("  Share of replies labeled:")
    for n in NAMES:
        print(f"    {n:32}{fmt(share(up[f'o_{n}'], up['replies'])):>11}{fmt(share(down[f'o_{n}'], down['replies'])):>13}")
    fu, fd = share(up["failures"], up["replies"]), share(down["failures"], down["replies"])
    print(f"    {'ANY FAILURE OUTCOME':32}{fmt(fu):>11}{fmt(fd):>13}")

    print("\nVERDICT (want >= 2x in the expected direction; ~1x means no signal)")
    print(f"  failure outcomes, thumbs-down vs thumbs-up:  {lift(fd, fu)}")
    print(f"  answered, thumbs-up vs thumbs-down:          "
          f"{lift(share(up['o_answered'], up['replies']), share(down['o_answered'], down['replies']))}")
    print("  Note: with a few hundred per group, small shares (under ~5%) are noisy; "
          "treat lifts on them as direction, not precise values.")


if __name__ == "__main__":
    main()
