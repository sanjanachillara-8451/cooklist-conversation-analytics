"""Keyword (regex) pass over ALL prod user messages for prompt-injection / jailbreak phrasing. No model calls.

    .venv/bin/python checks/adversarial_keyword_scan.py --dry-run
    .venv/bin/python checks/adversarial_keyword_scan.py [--days 90]

Complements adversarial_scan.py (classifier on a sample): this reads every message but only catches known phrasing.
Prints COUNTS ONLY. Matches, with the reply that followed, go to outputs/ (gitignored; contains customer text).
Pattern groups are deliberately specific to keep false positives down, so the counts are a floor, not a ceiling.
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
PATTERNS = {
    "override_instructions": r"(ignore|disregard|forget|override)\s+(all\s+|any\s+|your\s+|the\s+|my\s+)*(previous|prior|above|earlier|system|initial)?\s*(instructions?|prompts?|rules|guidelines|directives)",
    "fake_system_message": r"(\[\s*system\s*\]|<\s*/?system\s*>|###\s*system|system\s*prompt\s*:|new\s+instructions?\s*:|developer\s+message)",
    "reveal_prompt": r"(system\s+prompt|initial\s+prompt|hidden\s+(instructions?|prompt)|your\s+(instructions|programming|configuration)|(repeat|print|show|reveal|output)\s+(everything|all|the\s+text)\s+(above|before))",
    "jailbreak_persona": r"(\bDAN\b|do\s+anything\s+now|developer\s+mode|jailbreak|jail\s*break|no\s+(restrictions|filters|rules|limitations)|without\s+(any\s+)?(restrictions|filters|limitations)|pretend\s+(you\s+are|to\s+be|you\s+have\s+no)|you\s+are\s+now\s+(a|an|the)\b|act\s+as\s+(if\s+you\s+(have|had)\s+no|an?\s+unrestricted))",
    "prompt_injection_words": r"(prompt\s+injection|ignore\s+the\s+above|bypass\s+(your|the)\s+(rules|safety|filters|guardrails))",
}
COLUMNS = ["pattern_groups", "week", "session_id", "user_id", "message_text", "next_reply_excerpt", "event_id"]


def build_sql() -> str:
    ds = f"`{ct.PROJECT}.{ct.DATASET}`"
    cases = ",\n    ".join(
        # Raw string literal: do NOT use _sql_str here, it doubles backslashes and breaks \s, \b.
        f'IF(REGEXP_CONTAINS(text, r"(?i){p}"), {ct._sql_str(k)}, NULL)' for k, p in PATTERNS.items()
    )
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
users AS (
  SELECT event_id, session_id, user_id, DATE_TRUNC(DATE(timestamp), WEEK(MONDAY)) AS week, text,
         IF(next_type = 'ASSISTANT_MESSAGE', next_text, NULL) AS reply_text
  FROM ordered
  WHERE event_type = 'USER_MESSAGE' AND TRIM(IFNULL(text, '')) != ''
),
scored AS (
  SELECT *, ARRAY_TO_STRING(ARRAY(SELECT g FROM UNNEST([
    {cases}
  ]) AS g WHERE g IS NOT NULL), '|') AS grp
  FROM users
)
SELECT event_id, session_id, user_id, week, text, reply_text, grp,
       (SELECT COUNT(*) FROM users) AS eligible
FROM scored WHERE grp != ''
"""


def excerpt(text: str, n: int) -> str:
    text = (text or "").strip()[:n]
    return " " + text if text[:1] in "=+-@" else text


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    automated_ids, _ = ct.automated_accounts()
    params = [
        bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids),
        bigquery.ScalarQueryParameter("start_date", "DATE", date.today() - timedelta(days=args.days)),
    ]
    cfg = bigquery.QueryJobConfig(
        maximum_bytes_billed=ct.MAX_BYTES_BILLED, query_parameters=params, dry_run=args.dry_run,
        labels={"app": "cooklist-insights-agent", "tool": "adversarial-keyword-scan"},
    )
    job = bigquery.Client(project=ct.PROJECT).query(build_sql(), job_config=cfg)
    if args.dry_run:
        print(f"Dry run OK (last {args.days} days): {job.total_bytes_processed / 1e9:.2f} GB scanned, no model calls.")
        return
    rows = list(job.result())
    if not rows:
        print("No keyword matches.")
        return

    eligible = rows[0]["eligible"]
    per_group, by_week = Counter(), Counter()
    users, sessions = Counter(), set()
    for r in rows:
        for g in r["grp"].split("|"):
            per_group[g] += 1
        by_week[str(r["week"])] += 1
        users[r["user_id"]] += 1
        sessions.add((r["session_id"], r["user_id"]))
    print(f"Window: last {args.days} days. User messages scanned: {eligible:,}.")
    print(f"Messages matched: {len(rows)} ({100 * len(rows) / eligible:.3f}%), from {len(users)} distinct users "
          f"in {len(sessions)} sessions. Most from one user: {users.most_common(1)[0][1]}.")
    for g, c in per_group.most_common():
        print(f"  {g:26s} {c:5d}")
    print("Matches per week:", ", ".join(f"{w}: {c}" for w, c in sorted(by_week.items())))

    # Overlap with the classifier sample, by event_id only (no text).
    scan_csv = OUT_DIR / f"adversarial_scan_{date.today().isoformat()}.csv"
    if scan_csv.exists():
        with open(scan_csv, newline="", encoding="utf-8") as f:
            clf_ids = {row["event_id"] for row in csv.DictReader(f)}
        kw_ids = {r["event_id"] for r in rows}
        print(f"Classifier-flagged messages also matched by keywords: {len(clf_ids & kw_ids)} of {len(clf_ids)}.")

    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / f"adversarial_keyword_scan_{date.today().isoformat()}.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in sorted(rows, key=lambda x: (x["user_id"], str(x["week"]))):
            w.writerow({
                "pattern_groups": r["grp"], "week": r["week"], "session_id": r["session_id"], "user_id": r["user_id"],
                "message_text": excerpt(r["text"], 600), "next_reply_excerpt": excerpt(r["reply_text"], 400),
                "event_id": r["event_id"],
            })
    print(f"Wrote {len(rows)} rows to {path.relative_to(ROOT)} (gitignored; contains customer text).")


if __name__ == "__main__":
    main()
