"""Two cost-saving checks, each labeling the same sample two ways and comparing:

  A. TRUNCATION: label replies on their full text vs the first 600 characters
     (reply_outcome). If labels mostly agree, truncating cuts the reply token
     cost (the biggest cost driver) by ~4-5x with little accuracy loss.
  B. MODEL: label user messages with gemini-2.5-flash vs gemini-2.5-flash-lite
     (request_type). If labels mostly agree, the cheaper model can replace
     Flash in the daily job.

Prints agreement rates and a confusion-style breakdown only, never message text.

Run from the project folder:
    .venv/bin/python checks/truncation_and_model_check.py --dry-run
    .venv/bin/python checks/truncation_and_model_check.py                  # both checks, 300 each
    .venv/bin/python checks/truncation_and_model_check.py --which truncate --n 500
    .venv/bin/python checks/truncation_and_model_check.py --which model --n 500

Cost: each check does 2 model calls per sampled item (so ~2x a normal run of
that size). Truncation uses replies (expensive per call); model uses user
messages (cheap per call).

Results so far (2026-12-10, kr-26843-apaasg-p, n=300, last 30 days):
  A. TRUNCATE: 82.7% agreement, below the 90% bar -> DO NOT SHIP as-is. The
     drift is systematic (partial_answer/redirected -> answered), because the
     caveat or hand-off line tends to sit after char 600 in Cooklist's long
     replies (avg 6,800 chars). A head+tail excerpt may do better; untested.
  B. MODEL: untested. gemini-2.5-flash-lite, gemini-2.0-flash-lite(-001), and
     gemini-flash-lite-latest are all NOT accessible from this project via
     AI.CLASSIFY ("Publisher model ... not found or your project does not
     have access to it"). Needs Vertex AI Model Garden access enabled for
     kr-26843-apaasg-p before this check can run.
"""

import argparse
import copy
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
    _classify,
    automated_accounts,
    reported_labels,
)

DS = f"`{PROJECT}.{DATASET}`"
TRUNCATE_CHARS = 600
LITE_ENDPOINT = "gemini-2.5-flash-lite"
DEFAULT_WINDOW_DAYS = 30


def with_endpoint(tax: dict, endpoint: str) -> dict:
    t = copy.deepcopy(tax)
    t["endpoint"] = endpoint
    return t


def truncation_sql(days: int) -> str:
    tax = TAXONOMIES["reply_outcome"]
    return f"""
WITH base AS (
  SELECT event_id, text
  FROM {DS}.cooklist_events
  WHERE event_type = 'ASSISTANT_MESSAGE'
    AND user_id NOT IN UNNEST(@automated_ids)
    AND timestamp >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL {days} DAY))
    AND TRIM(IFNULL(text, '')) != ''
),
sample AS (
  SELECT * FROM base
  QUALIFY ROW_NUMBER() OVER (ORDER BY FARM_FINGERPRINT(event_id)) <= @n
),
-- Two separate AI.CLASSIFY calls per row (full text, first {TRUNCATE_CHARS} chars).
-- `sample` is referenced once; each call is independent, not a re-run of a WITH step.
labeled AS (
  SELECT
    event_id,
    LENGTH(text) AS reply_chars,
    {_classify("text", tax)}[SAFE_OFFSET(0)] AS full_label,
    {_classify(f"SUBSTR(text, 1, {TRUNCATE_CHARS})", tax)}[SAFE_OFFSET(0)] AS trunc_label
  FROM sample
)
SELECT full_label, trunc_label, COUNT(*) AS n, AVG(reply_chars) AS avg_reply_chars
FROM labeled
GROUP BY full_label, trunc_label
ORDER BY n DESC
"""


def model_sql(days: int) -> str:
    tax = TAXONOMIES["request_type"]
    tax_lite = with_endpoint(tax, LITE_ENDPOINT)
    return f"""
WITH base AS (
  SELECT event_id, text
  FROM {DS}.cooklist_events
  WHERE event_type = 'USER_MESSAGE'
    AND user_id NOT IN UNNEST(@automated_ids)
    AND timestamp >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL {days} DAY))
    AND TRIM(IFNULL(text, '')) != ''
),
sample AS (
  SELECT * FROM base
  QUALIFY ROW_NUMBER() OVER (ORDER BY FARM_FINGERPRINT(event_id)) <= @n
),
-- Two separate AI.CLASSIFY calls per row (flash, flash-lite). Multi-label, so
-- compare as sets: exact match, flash-only extras, lite-only extras.
labeled AS (
  SELECT
    event_id,
    {_classify("text", tax)} AS flash_labels,
    {_classify("text", tax_lite)} AS lite_labels
  FROM sample
)
SELECT
  ARRAY_TO_STRING(ARRAY(SELECT x FROM UNNEST(flash_labels) AS x ORDER BY x), ',') AS flash_set,
  ARRAY_TO_STRING(ARRAY(SELECT x FROM UNNEST(lite_labels) AS x ORDER BY x), ',') AS lite_set,
  ARRAY_LENGTH(flash_labels) = ARRAY_LENGTH(lite_labels)
    AND (SELECT LOGICAL_AND(x IN UNNEST(lite_labels)) FROM UNNEST(flash_labels) AS x) AS exact_match,
  COUNT(*) AS n
FROM labeled
GROUP BY flash_set, lite_set, exact_match
ORDER BY n DESC
"""


def run(client, sql, params, dry):
    cfg = bigquery.QueryJobConfig(
        dry_run=dry,
        maximum_bytes_billed=MAX_BYTES_BILLED,
        query_parameters=params,
        labels={"app": "cooklist-insights-agent", "check": "truncation-and-model"},
    )
    job = client.query(sql, job_config=cfg)
    return job.total_bytes_processed if dry else list(job.result())


def print_truncation(rows, n):
    total = sum(r["n"] for r in rows)
    agree = sum(r["n"] for r in rows if r["full_label"] == r["trunc_label"])
    avg_chars = sum(r["avg_reply_chars"] * r["n"] for r in rows) / total if total else 0
    print(f"\nA. TRUNCATION ({n} replies, {TRUNCATE_CHARS}-char cutoff, reply_outcome)")
    print(f"  avg reply length in sample: {avg_chars:,.0f} chars "
          f"(truncating saves ~{max(0, 1 - TRUNCATE_CHARS / avg_chars):.0%} of input tokens, if avg > cutoff)")
    print(f"  full vs truncated label AGREE: {agree}/{total} = {100 * agree / total:.1f}%")
    disagreements = [r for r in rows if r["full_label"] != r["trunc_label"]]
    if disagreements:
        print("  disagreements (full -> truncated : count):")
        for r in sorted(disagreements, key=lambda r: -r["n"])[:8]:
            print(f"    {r['full_label']!s:18}-> {r['trunc_label']!s:18}: {r['n']}")
    print("  Guide: >=90% agreement with no systematic drift (e.g. cannot_help_or_redirected -> answered) "
          "means truncation is safe to ship.")


def print_model(rows, n):
    total = sum(r["n"] for r in rows)
    exact = sum(r["n"] for r in rows if r["exact_match"])
    print(f"\nB. MODEL (flash vs {LITE_ENDPOINT}, {n} user messages, request_type)")
    print(f"  EXACT label-set match: {exact}/{total} = {100 * exact / total:.1f}%")
    diffs = [r for r in rows if not r["exact_match"]]
    if diffs:
        print("  disagreements (flash -> lite : count):")
        for r in sorted(diffs, key=lambda r: -r["n"])[:8]:
            print(f"    {{{r['flash_set']}}} -> {{{r['lite_set']}}}: {r['n']}")
    print("  Guide: >=90% exact match means flash-lite is a safe swap for this list; "
          "if it skews toward 'other' or drops a label class, keep Flash.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--which", choices=["truncate", "model", "both"], default="both")
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--days", type=int, default=DEFAULT_WINDOW_DAYS)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    ids, _ = automated_accounts()
    params = [
        bigquery.ArrayQueryParameter("automated_ids", "STRING", ids),
        bigquery.ScalarQueryParameter("n", "INT64", args.n),
    ]
    client = bigquery.Client(project=PROJECT)
    checks = []
    if args.which in ("truncate", "both"):
        checks.append(("truncate", truncation_sql(args.days)))
    if args.which in ("model", "both"):
        checks.append(("model", model_sql(args.days)))

    if args.dry_run:
        for name, sql in checks:
            b = run(client, sql, params, True)
            print(f"  {name:10} scans {b / 1e9:.2f} GB")
        return

    print(f"\n{PROJECT}.{DATASET}, {len(ids)} automated account(s) excluded, last {args.days} days, n={args.n}")
    for name, sql in checks:
        rows = run(client, sql, params, False)
        if name == "truncate":
            print_truncation(rows, args.n)
        else:
            print_model(rows, args.n)


if __name__ == "__main__":
    main()
