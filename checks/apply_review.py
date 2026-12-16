"""Write a reviewer's verdicts into a copy of a label_spotcheck CSV, so label_spotcheck.py --score can score it.

    .venv/bin/python checks/apply_review.py outputs/label_spotcheck_<name>.csv outputs/review_<name>.json

The JSON lists only the rows judged WRONG, keyed by event_id (and optionally category_checked when an
event_id appears under more than one category):
    {"<event_id>": {"should_be": "<category>", "note": "<short reason, never customer text>"}}
Every other row in the CSV is marked Y. The original CSV is never modified; the result is written next to it as
<name>_reviewed.csv. Never put customer text in the JSON or in notes.
"""

import csv
import json
import sys
from pathlib import Path


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    src, verdicts_path = Path(sys.argv[1]), Path(sys.argv[2])
    wrong = json.loads(verdicts_path.read_text())
    out = src.with_name(src.stem + "_reviewed.csv")

    with open(src, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames
        rows = list(reader)

    seen = set()
    for row in rows:
        key = row["event_id"]
        if key in wrong:
            seen.add(key)
            row["label_correct"] = "N"
            row["should_be"] = wrong[key].get("should_be", "")
            row["notes"] = wrong[key].get("note", "")
        else:
            row["label_correct"] = "Y"

    missing = set(wrong) - seen
    if missing:
        sys.exit(f"{len(missing)} event_id(s) in the verdicts are not in the CSV: {sorted(missing)[:3]}...")

    with open(out, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {out} ({len(rows)} rows, {len(wrong)} marked N, {len(rows) - len(wrong)} marked Y)")


if __name__ == "__main__":
    main()
