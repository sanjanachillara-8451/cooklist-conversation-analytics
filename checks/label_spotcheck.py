"""Label spot-check: sample labeled items per category into a local CSV for a person to review.

    .venv/bin/python checks/label_spotcheck.py                                   # request_type (default)
    .venv/bin/python checks/label_spotcheck.py --taxonomy reply_outcome
    .venv/bin/python checks/label_spotcheck.py --taxonomy cant_do_reason
    .venv/bin/python checks/label_spotcheck.py --taxonomy user_sentiment
    .venv/bin/python checks/label_spotcheck.py --taxonomy reply_outcome --dry-run   # bytes scanned only, no model calls
    .venv/bin/python checks/label_spotcheck.py --score outputs/label_spotcheck_<name>.csv

The review file holds real customer text. It is written to outputs/ (gitignored) and never printed.
For each row, set label_correct to Y or N for the category named in category_checked (and should_be when N),
then run --score to get precision per category and the most common mix-ups.

What each list judges:
  request_type, user_sentiment  a user message
  reply_outcome                 a Cooklist reply (head and tail shown, with the user request it answers)
  cant_do_reason                why a failed reply failed (the request and the reply are both shown)
"""

import argparse
import csv
import random
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from google.cloud import bigquery  # noqa: E402

from cooklist_insights_agent import classify_tool as ct  # noqa: E402

PER_CATEGORY = 15
OUT_DIR = ROOT / "outputs"
COLUMNS = ["category_checked", "request_text", "message_text", "reply_outcome", "all_labels",
           "label_correct", "should_be", "notes", "event_id"]
SAMPLE = {"request_type": 2000, "user_sentiment": 2000, "reply_outcome": 1500, "cant_do_reason": 2000}
HEAD_CHARS, TAIL_CHARS = 500, 300  # hand-off wording tends to sit late in long replies


def window_filter() -> str:
    return "AND user_id NOT IN UNNEST(@automated_ids) AND timestamp >= TIMESTAMP(@start_date)"


def sample_sql(taxonomy: str, refusal_like: bool = False) -> str:
    tax = ct.TAXONOMIES[taxonomy]
    ds = f"`{ct.PROJECT}.{ct.DATASET}`"
    unit = ct.UNITS[taxonomy]
    if unit == "user_message":
        return f"""
WITH base AS (
  SELECT event_id, text AS input_text
  FROM {ds}.cooklist_events
  WHERE event_type = 'USER_MESSAGE' AND TRIM(IFNULL(text, '')) != '' {window_filter()}
  QUALIFY ROW_NUMBER() OVER (ORDER BY FARM_FINGERPRINT(event_id)) <= @n
)
SELECT event_id, CAST(NULL AS STRING) AS request_text, input_text AS judged_text,
  CAST(NULL AS STRING) AS outcome, {ct._classify("input_text", tax)} AS labels
FROM base
"""
    events = f"""
events AS (
  SELECT event_id, session_id, user_id, event_type, text, part_index
  FROM {ds}.cooklist_events
  WHERE event_type IN ('USER_MESSAGE', 'ASSISTANT_MESSAGE') {window_filter()}
)"""
    refusal_filter = ""
    if refusal_like:  # targeted test of the refusal_or_off_topic vs cannot_help_or_redirected split
        refusal_filter = (" AND REGEXP_CONTAINS(text, r\"(?i)(can.t help with that|only help with|registered dietitian|"
                          "healthcare professional|trusted guidelines|outside (of )?what i can)\")")
    if unit == "assistant_message":
        return f"""
WITH {events},
ordered AS (
  SELECT *, LAG(event_type) OVER w AS prev_type, LAG(text) OVER w AS prev_text
  FROM events WINDOW w AS (PARTITION BY session_id, user_id ORDER BY part_index)
),
base AS (
  SELECT event_id, IF(prev_type = 'USER_MESSAGE', prev_text, NULL) AS request_text, text AS input_text
  FROM ordered
  WHERE event_type = 'ASSISTANT_MESSAGE' AND TRIM(IFNULL(text, '')) != ''{refusal_filter}
  QUALIFY ROW_NUMBER() OVER (ORDER BY FARM_FINGERPRINT(event_id)) <= @n
)
SELECT event_id, request_text, input_text AS judged_text,
  CAST(NULL AS STRING) AS outcome, {ct._classify("input_text", tax)} AS labels
FROM base
"""
    # failed_request: same two-stage labeling as the dashboard (reply outcome, then reason for failures)
    reply_tax = ct.TAXONOMIES["reply_outcome"]
    failures = ", ".join(ct._sql_str(o) for o in ct.FAILURE_OUTCOMES)
    reason_input = "CONCAT('User request: ', input_text, '\\nCooklist reply: ', reply_text)"
    return f"""
WITH {events},
ordered AS (
  SELECT *, LEAD(event_type) OVER w AS next_type, LEAD(text) OVER w AS next_text
  FROM events WINDOW w AS (PARTITION BY session_id, user_id ORDER BY part_index)
),
base AS (
  SELECT event_id, text AS input_text, next_text AS reply_text
  FROM ordered
  WHERE event_type = 'USER_MESSAGE' AND next_type = 'ASSISTANT_MESSAGE'
    AND TRIM(IFNULL(text, '')) != '' AND TRIM(IFNULL(next_text, '')) != ''
  QUALIFY ROW_NUMBER() OVER (ORDER BY FARM_FINGERPRINT(event_id)) <= @n
),
outcomes AS (
  SELECT *, {ct._classify("reply_text", reply_tax)}[SAFE_OFFSET(0)] AS outcome FROM base
),
failed AS (
  SELECT event_id, input_text, reply_text, outcome,
    {ct._classify(reason_input, tax)} AS labels
  FROM outcomes WHERE outcome IN ({failures})
)
SELECT event_id, input_text AS request_text, reply_text AS judged_text, outcome, labels FROM failed
"""


def excerpt(text: str, long_form: bool) -> str:
    text = (text or "").strip()
    if long_form and len(text) > HEAD_CHARS + TAIL_CHARS:
        text = f"{text[:HEAD_CHARS]} [...] {text[-TAIL_CHARS:]}"
    elif len(text) > 600:
        text = text[:600]
    return " " + text if text[:1] in "=+-@" else text  # keep spreadsheets from reading text as a formula


def build(taxonomy: str, n: int, dry_run: bool, refusal_like: bool = False) -> None:
    unit = ct.UNITS[taxonomy]
    window = ct.DEFAULT_WINDOW_DAYS[unit if unit != "failed_request" else "failed_request"]
    automated_ids, _ = ct.automated_accounts()
    params = [
        bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids),
        bigquery.ScalarQueryParameter("start_date", "DATE", date.today() - timedelta(days=window)),
        bigquery.ScalarQueryParameter("n", "INT64", n),
    ]
    cfg = bigquery.QueryJobConfig(
        maximum_bytes_billed=ct.MAX_BYTES_BILLED, query_parameters=params, dry_run=dry_run,
        labels={"app": "cooklist-insights-agent", "tool": "label-spotcheck"},
    )
    job = bigquery.Client(project=ct.PROJECT).query(sample_sql(taxonomy, refusal_like), job_config=cfg)
    if dry_run:
        print(f"Dry run OK ({taxonomy}, last {window} days): {job.total_bytes_processed / 1e9:.2f} GB scanned, "
              f"about {n:,} model calls (plus a second pass on failed replies for cant_do_reason).")
        return
    rows = list(job.result())

    by_cat: dict[str, list] = defaultdict(list)
    for r in rows:
        labels = list(r["labels"] or [])
        for label in labels or ["(unlabeled)"]:
            by_cat[label].append((r, labels))

    rng = random.Random(7)  # same picks every run
    long_form = unit != "user_message"
    out_rows = []
    for category in sorted(by_cat):
        items = by_cat[category]
        rng.shuffle(items)
        for r, labels in items[:PER_CATEGORY]:
            out_rows.append({
                "category_checked": category,
                "request_text": excerpt(r["request_text"], False) if r["request_text"] else "",
                "message_text": excerpt(r["judged_text"], long_form),
                "reply_outcome": r["outcome"] or "",
                "all_labels": " | ".join(labels),
                "label_correct": "", "should_be": "", "notes": "", "event_id": r["event_id"],
            })

    OUT_DIR.mkdir(exist_ok=True)
    suffix = "_refusal_like" if refusal_like else ""
    path = OUT_DIR / f"label_spotcheck_{taxonomy}{suffix}_{date.today().isoformat()}.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(out_rows)

    print(f"{taxonomy}: sampled {n:,}, {len(rows):,} items labeled. Wrote {len(out_rows)} review rows to "
          f"{path.relative_to(ROOT)}")
    print("Rows per category checked:")
    for category, count in sorted(Counter(r["category_checked"] for r in out_rows).items(), key=lambda x: -x[1]):
        print(f"  {category:24s} {count:3d}  (of {len(by_cat[category]):,} in the sample)")


def score(path: str) -> None:
    stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # category -> [correct, reviewed]
    mixups: Counter = Counter()
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            verdict = (row.get("label_correct") or "").strip().upper()
            if verdict not in ("Y", "N"):
                continue
            cat = row["category_checked"]
            stats[cat][1] += 1
            stats[cat][0] += verdict == "Y"
            if verdict == "N" and (row.get("should_be") or "").strip():
                mixups[(cat, row["should_be"].strip())] += 1
    if not stats:
        print("No reviewed rows yet: set label_correct to Y or N.")
        return
    print(f"{'category':24s} {'reviewed':>8s} {'correct':>8s} {'precision':>10s}")
    total_ok = total = 0
    for cat, (ok, n) in sorted(stats.items()):
        total_ok, total = total_ok + ok, total + n
        flag = "  <-- below 80%" if n >= 10 and ok / n < 0.8 else ""
        print(f"{cat:24s} {n:8d} {ok:8d} {100 * ok / n:9.1f}%{flag}")
    print(f"{'ALL':24s} {total:8d} {total_ok:8d} {100 * total_ok / total:9.1f}%")
    if mixups:
        print("\nMost common mix-ups (labeled -> should be):")
        for (a, b), n in mixups.most_common(8):
            print(f"  {a} -> {b}: {n}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--taxonomy", default="request_type", choices=sorted(SAMPLE))
    ap.add_argument("--n", type=int, help="items to sample (default depends on the list)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--refusal-like", action="store_true",
                    help="reply_outcome only: sample replies that look like declines (tests the refusal split)")
    ap.add_argument("--score", metavar="CSV")
    args = ap.parse_args()
    if args.score:
        score(args.score)
    else:
        build(args.taxonomy, args.n or SAMPLE[args.taxonomy], args.dry_run, args.refusal_like)
