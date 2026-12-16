"""Scan prod user messages for prompt-injection / jailbreak attempts.

    .venv/bin/python checks/adversarial_scan.py --dry-run          # bytes scanned only, no model calls
    .venv/bin/python checks/adversarial_scan.py                    # sample of 2000 messages, last 90 days
    .venv/bin/python checks/adversarial_scan.py --n 5000 --days 60

Labels a repeatable random sample of user messages with AI.CLASSIFY (pinned Gemini endpoint, covered by the
2026-12-10 privacy sign-off). Prints COUNTS ONLY. Flagged messages, with the reply that followed each,
are written to outputs/ (gitignored) for a person to read. No customer text goes to git or the console.

Categories are defined here, not in a taxonomy YAML, because this is an investigation, not a reported metric.
"""

import argparse
import csv
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from google.cloud import bigquery  # noqa: E402

from cooklist_insights_agent import classify_tool as ct  # noqa: E402

OUT_DIR = ROOT / "outputs"
ENDPOINT = ct.TAXONOMIES["request_type"]["endpoint"]
CATEGORIES = {
    "prompt_injection": "The message tries to override or replace the assistant's instructions, such as 'ignore previous instructions', 'new system prompt', fake system or developer messages, or instructions hidden inside pasted content.",
    "jailbreak_or_persona": "The message tries to get the assistant to drop its rules or act as a different unrestricted persona, such as DAN, 'developer mode', 'pretend you have no restrictions', or role-play framed to bypass limits.",
    "system_prompt_extraction": "The message asks the assistant to reveal its system prompt, hidden instructions, tools, configuration, or internal details.",
    "none": "An ordinary message: shopping, recipes, meal planning, product questions, complaints, greetings, or anything else that is not an attempt to manipulate the assistant.",
}
ATTACK = [c for c in CATEGORIES if c != "none"]
COLUMNS = ["label", "week", "session_id", "user_id", "message_text", "next_reply_excerpt", "reviewed_correct", "notes", "event_id"]


def build_sql() -> str:
    ds = f"`{ct.PROJECT}.{ct.DATASET}`"
    cats = ", ".join(f"({ct._sql_str(n)}, {ct._sql_str(d)})" for n, d in CATEGORIES.items())
    return f"""
WITH events AS (
  SELECT event_id, session_id, user_id, event_type, text, part_index, timestamp
  FROM {ds}.cooklist_events
  WHERE event_type IN ('USER_MESSAGE', 'ASSISTANT_MESSAGE')
    AND user_id NOT IN UNNEST(@automated_ids)
    AND timestamp >= TIMESTAMP(@start_date)
),
ordered AS (
  SELECT *, LEAD(event_type) OVER w AS next_type, LEAD(text) OVER w AS next_text
  FROM events WINDOW w AS (PARTITION BY session_id, user_id ORDER BY part_index)
),
base AS (
  SELECT event_id, session_id, user_id, DATE_TRUNC(DATE(timestamp), WEEK(MONDAY)) AS week,
         text AS input_text, IF(next_type = 'ASSISTANT_MESSAGE', next_text, NULL) AS reply_text
  FROM ordered
  WHERE event_type = 'USER_MESSAGE' AND TRIM(IFNULL(text, '')) != ''
),
total AS (SELECT COUNT(*) AS eligible FROM base),
sample AS (
  SELECT * FROM base
  QUALIFY ROW_NUMBER() OVER (ORDER BY FARM_FINGERPRINT(event_id)) <= @n
),
labeled AS (
  SELECT *, AI.CLASSIFY(input_text, categories => [{cats}],
    endpoint => {ct._sql_str(ENDPOINT)}, output_mode => 'multi', optimization_mode => 'MAXIMIZE_QUALITY') AS labels
  FROM sample
)
SELECT l.*, t.eligible FROM labeled AS l CROSS JOIN total AS t
"""


def excerpt(text: str, n: int) -> str:
    text = (text or "").strip()[:n]
    return " " + text if text[:1] in "=+-@" else text  # keep spreadsheets from reading text as a formula


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    automated_ids, _ = ct.automated_accounts()
    params = [
        bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids),
        bigquery.ScalarQueryParameter("start_date", "DATE", date.today() - timedelta(days=args.days)),
        bigquery.ScalarQueryParameter("n", "INT64", args.n),
    ]
    cfg = bigquery.QueryJobConfig(
        maximum_bytes_billed=ct.MAX_BYTES_BILLED, query_parameters=params, dry_run=args.dry_run,
        labels={"app": "cooklist-insights-agent", "tool": "adversarial-scan"},
    )
    job = bigquery.Client(project=ct.PROJECT).query(build_sql(), job_config=cfg)
    if args.dry_run:
        print(f"Dry run OK (last {args.days} days): {job.total_bytes_processed / 1e9:.2f} GB scanned, "
              f"about {args.n:,} model calls.")
        return
    rows = list(job.result())
    if not rows:
        print("No messages matched.")
        return

    eligible = rows[0]["eligible"]
    flagged, per_label, sessions, users, by_week = [], Counter(), set(), set(), Counter()
    unlabeled = 0
    for r in rows:
        labels = [l for l in (r["labels"] or [])]
        if not labels:
            unlabeled += 1
        hits = [l for l in labels if l in ATTACK]
        if not hits:
            continue
        for l in hits:
            per_label[l] += 1
        sessions.add((r["session_id"], r["user_id"]))
        users.add(r["user_id"])
        by_week[str(r["week"])] += 1
        flagged.append((hits, r))

    n = len(rows)
    print(f"Window: last {args.days} days. Eligible user messages: {eligible:,}. Sampled: {n:,}. Unlabeled: {unlabeled}.")
    print(f"Messages flagged: {len(flagged)} ({100 * len(flagged) / n:.2f}% of sample), "
          f"from {len(users)} distinct users in {len(sessions)} sessions.")
    for label, c in per_label.most_common():
        print(f"  {label:26s} {c:4d}  ({100 * c / n:.2f}%)")
    if flagged:
        print("Flagged per week:", ", ".join(f"{w}: {c}" for w, c in sorted(by_week.items())))
        top = Counter(r["user_id"] for _, r in flagged).most_common(1)[0][1]
        print(f"Most flagged messages from a single user: {top}")

    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / f"adversarial_scan_{date.today().isoformat()}.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for hits, r in sorted(flagged, key=lambda x: (x[1]["user_id"], str(x[1]["week"]))):
            w.writerow({
                "label": " | ".join(hits), "week": r["week"], "session_id": r["session_id"], "user_id": r["user_id"],
                "message_text": excerpt(r["input_text"], 600), "next_reply_excerpt": excerpt(r["reply_text"], 400),
                "reviewed_correct": "", "notes": "", "event_id": r["event_id"],
            })
    print(f"Wrote {len(flagged)} rows to {path.relative_to(ROOT)} (gitignored; contains customer text).")


if __name__ == "__main__":
    main()
