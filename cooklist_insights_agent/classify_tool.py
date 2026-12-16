"""Generic classification tool driven by the taxonomy YAML files.

The SQL lives here, not in the model's hands, so every run uses the same fixed
category list, the same pinned model, and the same sampling. That is what makes
week-over-week trends comparable. Adding a new taxonomy = add a YAML file and
its name to ACTIVE_TAXONOMIES (plus a unit in _base_sql if it labels something new).
"""

import os
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

import yaml
from google.cloud import bigquery

# Defaults must match agent.py so the SQL guard and this tool point at the same data.
PROJECT = os.environ.get("BQ_DATA_PROJECT", "kr-26843-apaasg-p")
DATASET = os.environ.get("BQ_DATASET", "kr_apaasg_cooklist_analytics_prod")
AUTOMATED_SESSION_THRESHOLD = 200
# Default date window when no start_date is given; keeps scans small. Lists that read
# Cooklist's replies get a shorter window because reply text is long (on prod, 90 days
# of replies ~6.6 GB vs ~3 GB of user messages; the per-query cap is 10 GB).
DEFAULT_WINDOW_DAYS = {"user_message": 90, "assistant_message": 30, "failed_request": 30}
MAX_BYTES_BILLED = 10 * 1024**3  # same 10 GB cap as the BigQuery toolset
TAXONOMY_DIR = Path(__file__).resolve().parent.parent / "taxonomy"

# Taxonomies in use. Changing a label or description means relabeling history.
# To add a list: add its YAML file to taxonomy/, then add its name here and to UNITS.
ACTIVE_TAXONOMIES = ("request_type", "reply_outcome", "cant_do_reason", "user_sentiment")
# Defined in taxonomy/ but need more than a classifier call, so not runnable yet.
NOT_BUILT_YET = {
    "session_outcome": "is rule-based (cart adds, feedback, reply outcomes) and not built yet",
}
# Which unit each taxonomy labels.
UNITS = {
    "request_type": "user_message",
    "reply_outcome": "assistant_message",
    "cant_do_reason": "failed_request",
    "user_sentiment": "user_message",
}
FAILURE_OUTCOMES = ("cannot_help_or_redirected", "error_or_no_result")
ALL_TIME_WEEK = "1970-01-01"  # placeholder week when by_week is off


def load_taxonomy(name: str) -> dict:
    return yaml.safe_load((TAXONOMY_DIR / f"{name}.yaml").read_text())


TAXONOMIES = {name: load_taxonomy(name) for name in ACTIVE_TAXONOMIES}


@lru_cache(maxsize=4)
def _automated_accounts(day: str) -> tuple[list[str], int]:
    """User ids with 200+ sessions, plus their session count. Cached per day.

    Run as its own small query (~0.2 GB) and passed into the main query as a
    parameter. Doing it as a subquery on v_session_summary inside the main query
    stops BigQuery from pruning partitions, so the text column gets read across
    all history (several GB) even with a date window.
    """
    ds = f"`{PROJECT}.{DATASET}`"
    sql = f"""
SELECT user_id, COUNT(DISTINCT session_id) AS sessions
FROM {ds}.v_session_summary
GROUP BY user_id
HAVING COUNT(DISTINCT session_id) >= {AUTOMATED_SESSION_THRESHOLD}"""
    job_config = bigquery.QueryJobConfig(maximum_bytes_billed=MAX_BYTES_BILLED)
    rows = list(bigquery.Client(project=PROJECT).query(sql, job_config=job_config).result())
    return [r["user_id"] for r in rows], sum(r["sessions"] for r in rows)


def automated_accounts() -> tuple[list[str], int]:
    return _automated_accounts(date.today().isoformat())


def hidden_labels(tax: dict) -> set[str]:
    """Labels used for classification but never reported (report: false in the YAML)."""
    return {c["name"] for c in tax["categories"] if c.get("report") is False}


def reported_labels(tax: dict) -> list[str]:
    return [c["name"] for c in tax["categories"] if c.get("report") is not False]


HIDDEN_NOTE = (
    "Some items carry an internal label that is never reported, so the reported "
    "shares do not add up to 100%. Do not mention or estimate the remainder."
)


def taxonomy_summary() -> str:
    """One line per runnable taxonomy, for the agent's instructions."""
    lines = []
    for name, tax in TAXONOMIES.items():
        cats = ", ".join(reported_labels(tax))
        lines.append(f"- {name} (labels {UNITS[name]}): {cats}")
    for name, why in NOT_BUILT_YET.items():
        lines.append(f"- {name}: defined but NOT runnable yet; it {why}.")
    return "\n".join(lines)


def _sql_str(value: str) -> str:
    """Quote a Python string as a BigQuery string literal."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _classify(input_sql: str, tax: dict) -> str:
    # AI.CLASSIFY only accepts literals for categories, so render them into the SQL.
    cats = ", ".join(
        f"({_sql_str(c['name'])}, {_sql_str(c['description'])})" for c in tax["categories"]
    )
    return f"""AI.CLASSIFY(
      {input_sql},
      categories => [{cats}],
      endpoint => {_sql_str(tax['endpoint'])},
      output_mode => {_sql_str(tax['output_mode'])},
      optimization_mode => 'MAXIMIZE_QUALITY'
    )"""


def _base_sql(unit: str) -> str:
    """Rows to label: event_id, session_id, user_id, timestamp, input_text, reply_text."""
    if unit in ("user_message", "assistant_message"):
        event_type = "USER_MESSAGE" if unit == "user_message" else "ASSISTANT_MESSAGE"
        return f"""
base AS (
  SELECT event_id, session_id, user_id, timestamp, text AS input_text,
         CAST(NULL AS STRING) AS reply_text
  FROM events WHERE event_type = '{event_type}'
),"""
    # failed_request: user message + the next assistant reply. TOOL_CALL and
    # ADD_TO_CART are already filtered out of `events`, so LEAD skips them (rule 6).
    return """
ordered AS (
  SELECT *,
    LEAD(event_type) OVER w AS next_type,
    LEAD(text) OVER w AS next_text
  FROM events
  WINDOW w AS (PARTITION BY session_id, user_id ORDER BY part_index)
),
base AS (
  SELECT event_id, session_id, user_id, timestamp, text AS input_text, next_text AS reply_text
  FROM ordered
  WHERE event_type = 'USER_MESSAGE'
    AND next_type = 'ASSISTANT_MESSAGE'
    AND TRIM(IFNULL(next_text, '')) != ''
),"""


def build_sql(taxonomy: str, by_week: bool, has_start: bool = True, has_end: bool = False) -> str:
    tax = TAXONOMIES[taxonomy]
    unit = UNITS[taxonomy]
    ds = f"`{PROJECT}.{DATASET}`"
    # Filter on the raw `timestamp` column (the partition column) so BigQuery only
    # reads the days in range. A date window is what keeps scans small: the message
    # text column across all history is several GB.
    date_filter = ""
    if has_start:
        date_filter += "\n    AND timestamp >= TIMESTAMP(@start_date)"
    if has_end:
        date_filter += "\n    AND timestamp < TIMESTAMP(DATE_ADD(@end_date, INTERVAL 1 DAY))"
    week_expr = (
        "DATE_TRUNC(DATE(timestamp), WEEK(MONDAY))" if by_week else f"DATE '{ALL_TIME_WEEK}'"
    )

    if unit == "failed_request":
        # Stage 1: label the reply. Stage 2: label why, only where the reply failed.
        reply_tax = TAXONOMIES["reply_outcome"]
        failures = ", ".join(_sql_str(o) for o in FAILURE_OUTCOMES)
        reason_input = "CONCAT('User request: ', input_text, '\\nCooklist reply: ', reply_text)"
        labeled = f"""
outcomes AS (
  SELECT *, {_classify("reply_text", reply_tax)}[SAFE_OFFSET(0)] AS outcome
  FROM sample
),
labeled AS (
  SELECT event_id, session_id, user_id, week, {_classify(reason_input, tax)} AS labels
  FROM outcomes
  WHERE outcome IN ({failures})
),"""
    else:
        labeled = f"""
labeled AS (
  SELECT event_id, session_id, user_id, week, {_classify("input_text", tax)} AS labels
  FROM sample
),"""

    return f"""
-- @automated_ids: accounts with {AUTOMATED_SESSION_THRESHOLD}+ sessions, looked up in a separate query.
WITH events AS (
  SELECT event_id, session_id, user_id, event_type, text, part_index, timestamp
  FROM {ds}.cooklist_events
  WHERE event_type IN ('USER_MESSAGE', 'ASSISTANT_MESSAGE')
    AND user_id NOT IN UNNEST(@automated_ids){date_filter}
),{_base_sql(unit)}
stats AS (
  SELECT
    COUNTIF(TRIM(IFNULL(input_text, '')) != '') AS eligible,
    COUNTIF(TRIM(IFNULL(input_text, '')) = '') AS empty_skipped,
    ARRAY_LENGTH(@automated_ids) AS automated_accounts_excluded
  FROM base
),
sample AS (
  -- Repeatable pseudo-random sample, per week when by_week (rule 1: never a bare LIMIT).
  SELECT *, {week_expr} AS week
  FROM base
  WHERE TRIM(IFNULL(input_text, '')) != ''
  QUALIFY ROW_NUMBER() OVER (
    {"PARTITION BY " + week_expr if by_week else ""} ORDER BY FARM_FINGERPRINT(event_id)
  ) <= @sample_size
),{labeled}
-- IMPORTANT: BigQuery re-runs a WITH step every place it is referenced, and
-- `labeled` calls Gemini. So `labeled` is referenced exactly ONCE (here), and
-- everything downstream is a single chain. Referencing it twice doubles the
-- model calls and can make totals and category counts disagree.
exploded AS (
  SELECT
    l.week, l.event_id, l.session_id, l.user_id, label,
    ROW_NUMBER() OVER (PARTITION BY l.event_id ORDER BY label) = 1 AS first_row,
    (l.labels IS NULL OR ARRAY_LENGTH(l.labels) = 0) AS is_unlabeled
  FROM labeled AS l
  LEFT JOIN UNNEST(l.labels) AS label
),
agg AS (
  SELECT
    week,
    label,
    COUNT(DISTINCT event_id) AS messages,
    COUNT(DISTINCT CONCAT(session_id, '|', user_id)) AS sessions,
    ANY_VALUE(labeled_base) AS labeled_base,
    ANY_VALUE(unlabeled) AS unlabeled
  FROM (
    SELECT *,
      COUNTIF(first_row) OVER (PARTITION BY week) AS labeled_base,
      COUNTIF(first_row AND is_unlabeled) OVER (PARTITION BY week) AS unlabeled
    FROM exploded
  )
  GROUP BY week, label
),
sample_counts AS (SELECT week, COUNT(*) AS sampled FROM sample GROUP BY week)
SELECT
  sc.week,
  a.label AS category,
  IFNULL(a.messages, 0) AS messages,
  IFNULL(a.sessions, 0) AS sessions,
  sc.sampled,
  IFNULL(a.labeled_base, 0) AS labeled_base,
  IFNULL(a.unlabeled, 0) AS unlabeled,
  st.eligible,
  st.empty_skipped,
  st.automated_accounts_excluded
FROM sample_counts AS sc
CROSS JOIN stats AS st
LEFT JOIN agg AS a ON a.week = sc.week
ORDER BY sc.week, messages DESC
"""


def classify_messages(
    taxonomy: str,
    sample_size: int = 2000,
    start_date: str = "",
    end_date: str = "",
    by_week: bool = False,
) -> dict:
    """Label a repeatable random sample with one of the fixed, versioned category lists.

    Use this for ANY categorization question. Never write your own categorization SQL.
    Taxonomies:
      - request_type: what users ask for (Q1, Q3, Q8).
      - reply_outcome: what Cooklist's replies did (answered, cannot_help_or_redirected...) (Q5, Q6).
      - cant_do_reason: why Cooklist couldn't help, for requests whose reply failed (Q5).
      - user_sentiment: how users feel (satisfied, neutral, frustrated), per message (Q6).
        For "what % of sessions show frustration", use session_signal_rates instead.

    Args:
        taxonomy: One of request_type, reply_outcome, cant_do_reason, user_sentiment.
        sample_size: Items to label (100 to 5000). With by_week, this is PER WEEK (max 1000).
        start_date: First day, YYYY-MM-DD. Empty means the default window before end_date
            (or today): 90 days for request_type and user_sentiment, 30 days for
            reply_outcome and cant_do_reason (reply text is long). Pass "all" for all
            history only when the user asks, since it reads far more data.
        end_date: Last day, YYYY-MM-DD. Empty means up to today.
        by_week: True for a week-by-week breakdown with the same sample size each week.
            Use a date range of 12 weeks or less, since every sampled item is one model call.

    Returns:
        Counts per category (and per week if by_week), plus taxonomy version, model,
        sample sizes and exclusions. Percentages can add up to more than 100 for
        multi-label taxonomies.
    """
    if taxonomy in NOT_BUILT_YET:
        return {"status": "ERROR", "error_details": f"{taxonomy} {NOT_BUILT_YET[taxonomy]}."}
    if taxonomy not in TAXONOMIES:
        return {
            "status": "ERROR",
            "error_details": f"Unknown taxonomy {taxonomy!r}. Use one of {sorted(TAXONOMIES)}.",
        }

    cap = 1000 if by_week else 5000
    sample_size = max(100, min(int(sample_size), cap))

    # Resolve the date window (default depends on what the list reads).
    window_days = DEFAULT_WINDOW_DAYS[UNITS[taxonomy]]
    try:
        end = date.fromisoformat(end_date) if end_date else None
        if start_date.strip().lower() == "all":
            start = None
        elif start_date:
            start = date.fromisoformat(start_date)
        else:
            start = (end or date.today()) - timedelta(days=window_days)
    except ValueError:
        return {
            "status": "ERROR",
            "error_details": "Dates must be YYYY-MM-DD (or start_date='all').",
        }
    default_window = not start_date

    try:
        automated_ids, automated_sessions = automated_accounts()
    except Exception as exc:
        return {"status": "ERROR", "error_details": f"Automated-account lookup failed: {exc}"}

    params = [
        bigquery.ScalarQueryParameter("sample_size", "INT64", sample_size),
        bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids),
    ]
    if start:
        params.append(bigquery.ScalarQueryParameter("start_date", "DATE", start))
    if end:
        params.append(bigquery.ScalarQueryParameter("end_date", "DATE", end))
    job_config = bigquery.QueryJobConfig(
        maximum_bytes_billed=MAX_BYTES_BILLED,
        query_parameters=params,
        labels={"app": "cooklist-insights-agent", "taxonomy": taxonomy.replace("_", "-")},
    )
    sql = build_sql(taxonomy, by_week, has_start=start is not None, has_end=end is not None)
    # Shown in the adk web event panel so the query can be inspected.
    sql_shown = (
        f"-- params: sample_size={sample_size}, start_date={start or 'none (all history)'}, "
        f"end_date={end or 'today'}\n{sql}"
    )
    try:
        rows = list(bigquery.Client(project=PROJECT).query(sql, job_config=job_config).result())
    except Exception as exc:  # return the error so the agent can report it, not guess
        return {"status": "ERROR", "error_details": str(exc), "sql": sql_shown}

    if not rows:
        return {
            "status": "SUCCESS",
            "note": "No messages matched the filters.",
            "groups": [],
            "sql": sql_shown,
        }

    tax = TAXONOMIES[taxonomy]
    hidden = hidden_labels(tax)
    is_reason = UNITS[taxonomy] == "failed_request"
    groups: dict = {}
    for r in rows:
        week = str(r["week"])
        g = groups.setdefault(
            week,
            {
                "week": week if by_week else "all",
                "sampled": r["sampled"],
                "unlabeled": r["unlabeled"],
                "categories": [],
            },
        )
        if is_reason:
            g["failed_replies"] = r["labeled_base"]
        if r["category"] is None or r["category"] in hidden:  # nothing labeled, or never reported
            continue
        base = r["labeled_base"] if is_reason else r["sampled"]
        g["categories"].append(
            {
                "category": r["category"],
                "count": r["messages"],
                "pct": round(100 * r["messages"] / base, 1) if base else None,
                "sessions": r["sessions"],
            }
        )

    first = rows[0]
    return {
        "status": "SUCCESS",
        "taxonomy": taxonomy,
        "model_endpoint": tax["endpoint"],
        "unit": UNITS[taxonomy],
        "multi_label": tax["output_mode"] == "multi",
        "pct_base": "failed replies" if is_reason else "sampled items",
        "date_range": {
            "start": str(start) if start else "all history",
            "end": str(end) if end else "today",
            "note": f"default window (last {window_days} days)" if default_window else "as requested",
        },
        "sample_size_per_group": sample_size,
        "eligible": first["eligible"],
        "empty_skipped": first["empty_skipped"],
        "automated_accounts_excluded": first["automated_accounts_excluded"],
        "automated_sessions_excluded_all_time": automated_sessions,
        **({"note": HIDDEN_NOTE} if hidden else {}),
        "groups": list(groups.values()),
        "sql": sql_shown,
    }


# ---------------------------------------------------------------------------
# Session-level signal rates
# ---------------------------------------------------------------------------
SESSION_TAXONOMIES = ("user_sentiment", "request_type")  # lists that label user messages
SESSION_SEGMENT_MIN = 50  # segments with fewer sampled sessions are flagged as noisy


def build_session_sql(taxonomy: str, has_end: bool) -> str:
    tax = TAXONOMIES[taxonomy]
    names = [c["name"] for c in tax["categories"]]
    ds = f"`{PROJECT}.{DATASET}`"

    def window(alias: str = "") -> str:
        w = f"{alias}timestamp >= TIMESTAMP(@start_date)"
        if has_end:
            w += f" AND {alias}timestamp < TIMESTAMP(DATE_ADD(@end_date, INTERVAL 1 DAY))"
        return w

    flags = ",\n    ".join(f"LOGICAL_OR({_sql_str(n)} IN UNNEST(l.labels)) AS has_{n}" for n in names)
    counts = ",\n  ".join(f"COUNTIF(has_{n}) AS sessions_with_{n}" for n in names)
    return f"""
-- @automated_ids: accounts with {AUTOMATED_SESSION_THRESHOLD}+ sessions, looked up in a separate query.
WITH session_facts AS (
  SELECT session_id, user_id,
    COUNTIF(event_type = 'USER_MESSAGE' AND TRIM(IFNULL(text, '')) != '') AS user_msgs,
    LOGICAL_OR(event_type = 'ADD_TO_CART') AS has_cart_add
  FROM {ds}.cooklist_events
  WHERE event_type IN ('USER_MESSAGE', 'ADD_TO_CART')
    AND user_id NOT IN UNNEST(@automated_ids)
    AND {window()}
  GROUP BY session_id, user_id
  HAVING user_msgs > 0
),
sampled AS (
  -- Repeatable pseudo-random sample of sessions (rule 1: never a bare LIMIT).
  SELECT * FROM session_facts
  WHERE TRUE
  QUALIFY ROW_NUMBER() OVER (
    ORDER BY FARM_FINGERPRINT(CONCAT(session_id, '|', user_id))
  ) <= @sample_sessions
),
messages AS (
  SELECT e.session_id, e.user_id, e.text
  FROM {ds}.cooklist_events AS e
  JOIN sampled AS s USING (session_id, user_id)
  WHERE e.event_type = 'USER_MESSAGE'
    AND TRIM(IFNULL(e.text, '')) != ''
    AND {window("e.")}
),
-- Referenced exactly once: BigQuery re-runs a WITH step at every reference.
labeled AS (
  SELECT session_id, user_id, {_classify("text", tax)} AS labels
  FROM messages
),
per_session AS (
  -- A session counts for a label if at least one of its user messages has it.
  SELECT
    l.session_id, l.user_id,
    ANY_VALUE(s.user_msgs) AS user_msgs,
    ANY_VALUE(s.has_cart_add) AS has_cart_add,
    COUNT(*) AS labeled_msgs,
    COUNTIF(l.labels IS NULL OR ARRAY_LENGTH(l.labels) = 0) AS unlabeled_msgs,
    {flags}
  FROM labeled AS l
  JOIN sampled AS s USING (session_id, user_id)
  GROUP BY l.session_id, l.user_id
)
SELECT
  seg.segment_type,
  seg.segment,
  COUNT(*) AS sessions,
  SUM(labeled_msgs) AS messages,
  SUM(unlabeled_msgs) AS unlabeled,
  {counts}
FROM per_session
CROSS JOIN UNNEST([
  STRUCT('all' AS segment_type, 'all sessions' AS segment, 0 AS ord),
  STRUCT('cart_add', IF(has_cart_add, 'with cart add', 'no cart add'), IF(has_cart_add, 1, 2)),
  STRUCT(
    'length',
    CASE WHEN user_msgs = 1 THEN '1 user message'
         WHEN user_msgs <= 3 THEN '2-3 user messages'
         ELSE '4+ user messages' END,
    CASE WHEN user_msgs = 1 THEN 3 WHEN user_msgs <= 3 THEN 4 ELSE 5 END
  )
]) AS seg
GROUP BY seg.segment_type, seg.segment, seg.ord
ORDER BY seg.ord
"""


def session_signal_rates(
    taxonomy: str = "user_sentiment",
    sample_sessions: int = 500,
    start_date: str = "",
    end_date: str = "",
) -> dict:
    """Percent of sessions where a label was detected, overall and by session type.

    Labels every non-empty user message in a repeatable random sample of sessions,
    then reports, for each label, the % of sessions with AT LEAST ONE message of
    that label. Use it for questions like "what % of sessions show frustration?"
    or "do sessions with a cart add show less frustration?". Phrase results as
    "a frustrated signal was detected in X% of sessions", never as "X% of
    sessions were frustrated".

    Session types reported: all sessions; with vs without a cart add; and
    conversation length (1, 2-3, 4+ user messages).

    Args:
        taxonomy: user_sentiment (default) or request_type.
        sample_sessions: Sessions to sample (100 to 1000). Each session costs one
            model call per user message (about 2-5).
        start_date: First day, YYYY-MM-DD. Empty means the last 90 days.
        end_date: Last day, YYYY-MM-DD. Empty means up to today.

    Returns:
        Per session type: sessions, and for each label the sessions with it and %.
    """
    if taxonomy not in SESSION_TAXONOMIES:
        return {
            "status": "ERROR",
            "error_details": f"session_signal_rates supports {list(SESSION_TAXONOMIES)}.",
        }
    sample_sessions = max(100, min(int(sample_sessions), 1000))
    try:
        end = date.fromisoformat(end_date) if end_date else None
        start = (
            date.fromisoformat(start_date)
            if start_date
            else (end or date.today()) - timedelta(days=DEFAULT_WINDOW_DAYS["user_message"])
        )
        automated_ids, automated_sessions = automated_accounts()
    except ValueError:
        return {"status": "ERROR", "error_details": "Dates must be YYYY-MM-DD."}
    except Exception as exc:
        return {"status": "ERROR", "error_details": f"Automated-account lookup failed: {exc}"}

    params = [
        bigquery.ScalarQueryParameter("sample_sessions", "INT64", sample_sessions),
        bigquery.ScalarQueryParameter("start_date", "DATE", start),
        bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids),
    ]
    if end:
        params.append(bigquery.ScalarQueryParameter("end_date", "DATE", end))
    sql = build_session_sql(taxonomy, has_end=end is not None)
    sql_shown = (
        f"-- params: sample_sessions={sample_sessions}, start_date={start}, "
        f"end_date={end or 'today'}\n{sql}"
    )
    job_config = bigquery.QueryJobConfig(
        maximum_bytes_billed=MAX_BYTES_BILLED,
        query_parameters=params,
        labels={"app": "cooklist-insights-agent", "tool": "session-signal-rates"},
    )
    try:
        rows = list(bigquery.Client(project=PROJECT).query(sql, job_config=job_config).result())
    except Exception as exc:
        return {"status": "ERROR", "error_details": str(exc), "sql": sql_shown}
    if not rows:
        return {"status": "SUCCESS", "note": "No sessions matched the filters.", "segments": [], "sql": sql_shown}

    tax = TAXONOMIES[taxonomy]
    names = reported_labels(tax)  # hidden labels (report: false) are never returned
    segments = []
    for r in rows:
        n = r["sessions"]
        segments.append(
            {
                "segment_type": r["segment_type"],
                "segment": r["segment"],
                "sessions": n,
                "messages_labeled": r["messages"],
                "unlabeled_messages": r["unlabeled"],
                "small_segment": n < SESSION_SEGMENT_MIN,
                "rates": [
                    {
                        "label": name,
                        "sessions_with_label": r[f"sessions_with_{name}"],
                        "pct_of_sessions": round(100 * r[f"sessions_with_{name}"] / n, 1) if n else None,
                    }
                    for name in names
                ],
            }
        )
    return {
        "status": "SUCCESS",
        "taxonomy": taxonomy,
        "model_endpoint": tax["endpoint"],
        "definition": "a session counts for a label if at least one of its user messages has that label",
        "date_range": {
            "start": str(start),
            "end": str(end) if end else "today",
            "note": "default window (last 90 days)" if not start_date else "as requested",
        },
        "sample_sessions": sample_sessions,
        "automated_accounts_excluded": len(automated_ids),
        "automated_sessions_excluded_all_time": automated_sessions,
        "note": f"Segments with under {SESSION_SEGMENT_MIN} sessions are flagged small_segment; treat their rates as rough.",
        "segments": segments,
        "sql": sql_shown,
    }


def build_frustrated_sql(has_end: bool) -> str:
    req = TAXONOMIES["request_type"]
    sent = TAXONOMIES["user_sentiment"]
    names = [c["name"] for c in req["categories"]]
    ds = f"`{PROJECT}.{DATASET}`"

    def window(alias: str = "") -> str:
        w = f"{alias}timestamp >= TIMESTAMP(@start_date)"
        if has_end:
            w += f" AND {alias}timestamp < TIMESTAMP(DATE_ADD(@end_date, INTERVAL 1 DAY))"
        return w

    fb_end = "\n    AND feedback_timestamp < TIMESTAMP(DATE_ADD(@end_date, INTERVAL 1 DAY))" if has_end else ""
    flags = ",\n    ".join(f"LOGICAL_OR({_sql_str(n)} IN UNNEST(l.req_labels)) AS has_{n}" for n in names)
    counts = ",\n  ".join(f"COUNTIF(has_{n}) AS sessions_with_{n}" for n in names)
    return f"""
-- @automated_ids: accounts with {AUTOMATED_SESSION_THRESHOLD}+ sessions, looked up in a separate query.
WITH session_facts AS (
  SELECT session_id, user_id,
    COUNTIF(event_type = 'USER_MESSAGE' AND TRIM(IFNULL(text, '')) != '') AS user_msgs,
    LOGICAL_OR(event_type = 'ADD_TO_CART') AS has_cart_add
  FROM {ds}.cooklist_events
  WHERE event_type IN ('USER_MESSAGE', 'ADD_TO_CART')
    AND user_id NOT IN UNNEST(@automated_ids)
    AND {window()}
  GROUP BY session_id, user_id
  HAVING user_msgs > 0
),
sampled AS (
  -- Same repeatable sample as session_signal_rates, so the numbers line up with it.
  SELECT * FROM session_facts
  WHERE TRUE
  QUALIFY ROW_NUMBER() OVER (
    ORDER BY FARM_FINGERPRINT(CONCAT(session_id, '|', user_id))
  ) <= @sample_sessions
),
messages AS (
  SELECT e.session_id, e.user_id, e.text
  FROM {ds}.cooklist_events AS e
  JOIN sampled AS s USING (session_id, user_id)
  WHERE e.event_type = 'USER_MESSAGE'
    AND TRIM(IFNULL(e.text, '')) != ''
    AND {window("e.")}
),
-- Referenced exactly once: BigQuery re-runs a WITH step at every reference.
labeled AS (
  SELECT session_id, user_id,
    {_classify("text", sent)} AS sent_labels,
    {_classify("text", req)} AS req_labels
  FROM messages
),
ratings AS (
  SELECT session_id, user_id, LOGICAL_OR(is_positive = FALSE) AS has_thumbs_down
  FROM {ds}.cooklist_feedback
  WHERE user_id NOT IN UNNEST(@automated_ids)
    AND feedback_timestamp >= TIMESTAMP(@start_date){fb_end}
  GROUP BY session_id, user_id
),
per_session AS (
  SELECT
    l.session_id, l.user_id,
    ANY_VALUE(s.user_msgs) AS user_msgs,
    ANY_VALUE(s.has_cart_add) AS has_cart_add,
    ANY_VALUE(r.session_id IS NOT NULL) AS was_rated,
    ANY_VALUE(IFNULL(r.has_thumbs_down, FALSE)) AS has_thumbs_down,
    LOGICAL_OR('frustrated' IN UNNEST(l.sent_labels)) AS is_frustrated,
    {flags}
  FROM labeled AS l
  JOIN sampled AS s USING (session_id, user_id)
  LEFT JOIN ratings AS r USING (session_id, user_id)
  GROUP BY l.session_id, l.user_id
)
SELECT
  is_frustrated,
  COUNT(*) AS sessions,
  SUM(user_msgs) AS user_msgs,
  COUNTIF(has_cart_add) AS cart_add_sessions,
  COUNTIF(was_rated) AS rated_sessions,
  COUNTIF(has_thumbs_down) AS thumbs_down_sessions,
  {counts}
FROM per_session
GROUP BY is_frustrated
"""


def frustrated_sessions_breakdown(
    sample_sessions: int = 300,
    start_date: str = "",
    end_date: str = "",
) -> dict:
    """Analyze the sessions where a frustrated signal was detected, versus the rest.

    Use this for follow-ups like "what were frustrated sessions about?", "what do
    frustrated sessions have in common?" or "analyze the frustrated sessions".
    It labels every non-empty user message in a repeatable random sample of
    sessions (the same sample session_signal_rates uses), marks a session as
    frustrated if at least one message has the frustrated signal, then compares
    frustrated sessions with all other sessions: the request types they contain,
    conversation length, cart-add rate and thumbs-down rate.

    Phrase results as "a frustrated signal was detected in these sessions", never
    "these users were frustrated". It returns aggregates only: no message text and
    no session or user IDs, so it cannot show example conversations.

    Args:
        sample_sessions: Sessions to sample (100 to 1000). Costs about 2 model calls
            per user message, roughly 4 to 8 calls per session. Use 1000 when the
            frustrated group is small (under 50 sessions).
        start_date: First day, YYYY-MM-DD. Empty means the last 90 days.
        end_date: Last day, YYYY-MM-DD. Empty means up to today.

    Returns:
        Counts and shares for the frustrated and other groups, and per request
        type the % of each group's sessions that contained it.
    """
    sample_sessions = max(100, min(int(sample_sessions), 1000))
    try:
        end = date.fromisoformat(end_date) if end_date else None
        start = (
            date.fromisoformat(start_date)
            if start_date
            else (end or date.today()) - timedelta(days=DEFAULT_WINDOW_DAYS["user_message"])
        )
        automated_ids, automated_sessions = automated_accounts()
    except ValueError:
        return {"status": "ERROR", "error_details": "Dates must be YYYY-MM-DD."}
    except Exception as exc:
        return {"status": "ERROR", "error_details": f"Automated-account lookup failed: {exc}"}

    params = [
        bigquery.ScalarQueryParameter("sample_sessions", "INT64", sample_sessions),
        bigquery.ScalarQueryParameter("start_date", "DATE", start),
        bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids),
    ]
    if end:
        params.append(bigquery.ScalarQueryParameter("end_date", "DATE", end))
    sql = build_frustrated_sql(has_end=end is not None)
    sql_shown = (
        f"-- params: sample_sessions={sample_sessions}, start_date={start}, "
        f"end_date={end or 'today'}\n{sql}"
    )
    job_config = bigquery.QueryJobConfig(
        maximum_bytes_billed=MAX_BYTES_BILLED,
        query_parameters=params,
        labels={"app": "cooklist-insights-agent", "tool": "frustrated-sessions-breakdown"},
    )
    try:
        rows = list(bigquery.Client(project=PROJECT).query(sql, job_config=job_config).result())
    except Exception as exc:
        return {"status": "ERROR", "error_details": str(exc), "sql": sql_shown}

    by = {bool(r["is_frustrated"]): r for r in rows}
    frustrated, other = by.get(True), by.get(False)
    n_f = frustrated["sessions"] if frustrated else 0
    n_o = other["sessions"] if other else 0

    def profile(r) -> dict:
        n = r["sessions"] if r else 0
        if not n:
            return {"sessions": 0}
        return {
            "sessions": n,
            "avg_user_messages": round(r["user_msgs"] / n, 1),
            "pct_with_cart_add": round(100 * r["cart_add_sessions"] / n, 1),
            "rated_sessions": r["rated_sessions"],
            "thumbs_down_sessions": r["thumbs_down_sessions"],
            "pct_with_thumbs_down": round(100 * r["thumbs_down_sessions"] / n, 1),
        }

    req = TAXONOMIES["request_type"]
    request_types = []
    for name in reported_labels(req):
        with_f = frustrated[f"sessions_with_{name}"] if frustrated else 0
        with_o = other[f"sessions_with_{name}"] if other else 0
        f_pct = round(100 * with_f / n_f, 1) if n_f else None
        o_pct = round(100 * with_o / n_o, 1) if n_o else None
        request_types.append(
            {
                "category": name,
                "frustrated_sessions_with": with_f,
                "pct_of_frustrated_sessions": f_pct,
                "pct_of_other_sessions": o_pct,
                "difference_pts": round(f_pct - o_pct, 1) if f_pct is not None and o_pct is not None else None,
            }
        )
    request_types.sort(key=lambda x: -(x["pct_of_frustrated_sessions"] or 0))
    over = sorted(
        (x for x in request_types if x["difference_pts"] is not None and x["frustrated_sessions_with"] >= 5),
        key=lambda x: -x["difference_pts"],
    )[:3]

    total = n_f + n_o
    return {
        "status": "SUCCESS",
        "definition": "a session is 'frustrated' if at least one user message has the frustrated signal",
        "date_range": {"start": str(start), "end": str(end) if end else "today"},
        "sample_sessions": sample_sessions,
        "sessions_analyzed": total,
        "frustrated_sessions": n_f,
        "pct_frustrated": round(100 * n_f / total, 1) if total else None,
        "small_sample": n_f < SESSION_SEGMENT_MIN,
        "profile": {"frustrated": profile(frustrated), "other": profile(other)},
        "request_types": request_types,
        "most_over_represented": [x["category"] for x in over],
        "automated_accounts_excluded": len(automated_ids),
        "automated_sessions_excluded_all_time": automated_sessions,
        "note": (
            f"Under {SESSION_SEGMENT_MIN} frustrated sessions in the sample: treat differences as rough "
            "and rerun with a larger sample_sessions. "
            "No message text or IDs are returned."
            if n_f < SESSION_SEGMENT_MIN
            else "No message text or IDs are returned."
        ),
        "sql": sql_shown,
    }


# ---------------------------------------------------------------------------
# Plain-SQL dashboard tools: no AI labeling, so these are fast and (nearly)
# free. They are also registered as agent tools, since they answer Q4, Q7
# and Q9 more directly than ad hoc SQL the model would otherwise write.
# ---------------------------------------------------------------------------
RETURN_WINDOW_DAYS = 30  # "returned" = another session within this many days of first-seen


def sessions_overview(start_date: str = "", end_date: str = "") -> dict:
    """Sessions and cart-add rate per week, plus totals for the whole period.

    Use this for "how many sessions", "cart-add rate", or a sessions/cart-add
    trend over time (Q7). Counts sessions with at least one cart add, never
    cart rows (rule 5). No AI labeling, so it is fast and cheap to call.

    Args:
        start_date: First day, YYYY-MM-DD. Empty means the last 90 days.
        end_date: Last day, YYYY-MM-DD. Empty means up to today.

    Returns:
        Weekly rows (week, sessions, cart_add_sessions, cart_add_pct) plus
        totals for the period and automated-account exclusion counts.
    """
    try:
        end = date.fromisoformat(end_date) if end_date else None
        start = (
            None
            if start_date.strip().lower() == "all"
            else date.fromisoformat(start_date) if start_date
            else (end or date.today()) - timedelta(days=90)
        )
        automated_ids, automated_sessions = automated_accounts()
    except ValueError:
        return {"status": "ERROR", "error_details": "Dates must be YYYY-MM-DD (or start_date='all')."}
    except Exception as exc:
        return {"status": "ERROR", "error_details": f"Automated-account lookup failed: {exc}"}

    ds = f"`{PROJECT}.{DATASET}`"
    date_filter = ""
    if start:
        date_filter += "\n    AND timestamp >= TIMESTAMP(@start_date)"
    if end:
        date_filter += "\n    AND timestamp < TIMESTAMP(DATE_ADD(@end_date, INTERVAL 1 DAY))"
    sql = f"""
WITH sessions AS (
  SELECT session_id, user_id,
    DATE_TRUNC(DATE(MIN(timestamp)), WEEK(MONDAY)) AS week,
    LOGICAL_OR(event_type = 'ADD_TO_CART') AS has_cart_add
  FROM {ds}.cooklist_events
  WHERE user_id NOT IN UNNEST(@automated_ids){date_filter}
  GROUP BY session_id, user_id
)
SELECT week, COUNT(*) AS sessions, COUNTIF(has_cart_add) AS cart_add_sessions,
  ROUND(100 * COUNTIF(has_cart_add) / COUNT(*), 1) AS cart_add_pct
FROM sessions
GROUP BY week
ORDER BY week
"""
    params = [bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids)]
    if start:
        params.append(bigquery.ScalarQueryParameter("start_date", "DATE", start))
    if end:
        params.append(bigquery.ScalarQueryParameter("end_date", "DATE", end))
    job_config = bigquery.QueryJobConfig(
        maximum_bytes_billed=MAX_BYTES_BILLED, query_parameters=params,
        labels={"app": "cooklist-insights-agent", "tool": "sessions-overview"},
    )
    sql_shown = f"-- params: start_date={start or 'none (all history)'}, end_date={end or 'today'}\n{sql}"
    try:
        rows = [dict(r) for r in bigquery.Client(project=PROJECT).query(sql, job_config=job_config).result()]
    except Exception as exc:
        return {"status": "ERROR", "error_details": str(exc), "sql": sql_shown}

    total_sessions = sum(r["sessions"] for r in rows)
    total_cart = sum(r["cart_add_sessions"] for r in rows)
    return {
        "status": "SUCCESS",
        "date_range": {"start": str(start) if start else "all history", "end": str(end) if end else "today"},
        "total_sessions": total_sessions,
        "total_cart_add_sessions": total_cart,
        "cart_add_pct": round(100 * total_cart / total_sessions, 1) if total_sessions else None,
        "automated_accounts_excluded": len(automated_ids),
        "automated_sessions_excluded_all_time": automated_sessions,
        "weekly": [{"week": str(r["week"]), "sessions": r["sessions"], "cart_add_sessions": r["cart_add_sessions"],
                    "cart_add_pct": r["cart_add_pct"]} for r in rows],
        "sql": sql_shown,
    }


def thumbs_down_reasons(start_date: str = "", end_date: str = "") -> dict:
    """Counts of thumbs-down reasons (detailed_feedback is a fixed pick-list, rule 7).

    Use this for "what do people complain about" (Q4). No AI labeling.

    Args:
        start_date: First day, YYYY-MM-DD. Empty means the last 90 days.
        end_date: Last day, YYYY-MM-DD. Empty means up to today.

    Returns:
        Counts and % per reason, plus the total negative feedback events.
    """
    try:
        end = date.fromisoformat(end_date) if end_date else None
        start = (
            None
            if start_date.strip().lower() == "all"
            else date.fromisoformat(start_date) if start_date
            else (end or date.today()) - timedelta(days=90)
        )
        automated_ids, automated_sessions = automated_accounts()
    except ValueError:
        return {"status": "ERROR", "error_details": "Dates must be YYYY-MM-DD (or start_date='all')."}
    except Exception as exc:
        return {"status": "ERROR", "error_details": f"Automated-account lookup failed: {exc}"}

    ds = f"`{PROJECT}.{DATASET}`"
    date_filter = ""
    if start:
        date_filter += "\n    AND feedback_timestamp >= TIMESTAMP(@start_date)"
    if end:
        date_filter += "\n    AND feedback_timestamp < TIMESTAMP(DATE_ADD(@end_date, INTERVAL 1 DAY))"
    sql = f"""
SELECT detailed_feedback AS reason, COUNT(*) AS n
FROM {ds}.cooklist_feedback
WHERE is_positive = FALSE AND user_id NOT IN UNNEST(@automated_ids){date_filter}
GROUP BY reason
ORDER BY n DESC
"""
    params = [bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids)]
    if start:
        params.append(bigquery.ScalarQueryParameter("start_date", "DATE", start))
    if end:
        params.append(bigquery.ScalarQueryParameter("end_date", "DATE", end))
    job_config = bigquery.QueryJobConfig(
        maximum_bytes_billed=MAX_BYTES_BILLED, query_parameters=params,
        labels={"app": "cooklist-insights-agent", "tool": "thumbs-down-reasons"},
    )
    sql_shown = f"-- params: start_date={start or 'none (all history)'}, end_date={end or 'today'}\n{sql}"
    try:
        rows = [dict(r) for r in bigquery.Client(project=PROJECT).query(sql, job_config=job_config).result()]
    except Exception as exc:
        return {"status": "ERROR", "error_details": str(exc), "sql": sql_shown}

    total = sum(r["n"] for r in rows)
    return {
        "status": "SUCCESS",
        "date_range": {"start": str(start) if start else "all history", "end": str(end) if end else "today"},
        "total_negative_feedback": total,
        "automated_accounts_excluded": len(automated_ids),
        "reasons": [{"reason": r["reason"], "count": r["n"], "pct": round(100 * r["n"] / total, 1) if total else None}
                    for r in rows],
        "sql": sql_shown,
    }


def feedback_by_week(start_date: str = "", end_date: str = "") -> dict:
    """Thumbs up/down events per week and the share that were thumbs-down. No AI labeling."""
    try:
        end = date.fromisoformat(end_date) if end_date else None
        start = date.fromisoformat(start_date) if start_date else (end or date.today()) - timedelta(days=90)
        automated_ids, _ = automated_accounts()
    except ValueError:
        return {"status": "ERROR", "error_details": "Dates must be YYYY-MM-DD."}
    except Exception as exc:
        return {"status": "ERROR", "error_details": f"Automated-account lookup failed: {exc}"}

    ds = f"`{PROJECT}.{DATASET}`"
    end_filter = "\n    AND feedback_timestamp < TIMESTAMP(DATE_ADD(@end_date, INTERVAL 1 DAY))" if end else ""
    sql = f"""
SELECT DATE_TRUNC(DATE(feedback_timestamp), WEEK(MONDAY)) AS week,
  COUNT(*) AS ratings, COUNTIF(is_positive = FALSE) AS thumbs_down,
  ROUND(100 * COUNTIF(is_positive = FALSE) / COUNT(*), 1) AS thumbs_down_pct
FROM {ds}.cooklist_feedback
WHERE user_id NOT IN UNNEST(@automated_ids)
    AND feedback_timestamp >= TIMESTAMP(@start_date){end_filter}
GROUP BY week
ORDER BY week
"""
    params = [
        bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids),
        bigquery.ScalarQueryParameter("start_date", "DATE", start),
    ]
    if end:
        params.append(bigquery.ScalarQueryParameter("end_date", "DATE", end))
    job_config = bigquery.QueryJobConfig(
        maximum_bytes_billed=MAX_BYTES_BILLED, query_parameters=params,
        labels={"app": "cooklist-insights-agent", "tool": "feedback-by-week"},
    )
    sql_shown = f"-- params: start_date={start}, end_date={end or 'today'}\n{sql}"
    try:
        rows = [dict(r) for r in bigquery.Client(project=PROJECT).query(sql, job_config=job_config).result()]
    except Exception as exc:
        return {"status": "ERROR", "error_details": str(exc), "sql": sql_shown}
    return {
        "status": "SUCCESS",
        "date_range": {"start": str(start), "end": str(end) if end else "today"},
        "weekly": [{"week": str(r["week"]), "ratings": r["ratings"], "thumbs_down": r["thumbs_down"],
                    "thumbs_down_pct": r["thumbs_down_pct"]} for r in rows],
        "sql": sql_shown,
    }


def returning_users_cohort(window_days: int = RETURN_WINDOW_DAYS, start_date: str = "", end_date: str = "") -> dict:
    """Do users return? Cohorts by first-seen week, each with a full follow-up window.

    Fixes the baseline's flaw of mixing a user who just started (no time to come
    back yet) with one who started months ago (lots of time): only cohorts whose
    full follow-up window has already elapsed are included, and each cohort's
    week is reported next to its own return rate. "Returned" = at least one
    more session within `window_days` of the user's first-ever session.

    Args:
        window_days: Follow-up window in days (default 30).
        start_date: First cohort week to include, YYYY-MM-DD. Empty means the
            earliest data (2026-08-17).
        end_date: Last possible first-seen date to include, YYYY-MM-DD. Empty
            means up to window_days ago (any later cohort has not had time to
            finish its follow-up window yet).

    Returns:
        One row per cohort (first-seen) week: cohort size, returned count, %.
        Plus an overall figure across all included cohorts.
    """
    try:
        window_days = max(1, min(int(window_days), 180))
        latest_eligible = date.today() - timedelta(days=window_days)
        end = date.fromisoformat(end_date) if end_date else latest_eligible
        if end > latest_eligible:
            return {
                "status": "ERROR",
                "error_details": (
                    f"end_date must be at least {window_days} days ago ({latest_eligible}) "
                    "so every included cohort has had its full follow-up window."
                ),
            }
        start = date.fromisoformat(start_date) if start_date else None  # None = earliest data
        automated_ids, automated_sessions = automated_accounts()
    except ValueError:
        return {"status": "ERROR", "error_details": "Dates must be YYYY-MM-DD."}
    except Exception as exc:
        return {"status": "ERROR", "error_details": f"Automated-account lookup failed: {exc}"}

    ds = f"`{PROJECT}.{DATASET}`"
    start_filter = "\n    AND first_seen >= @start_date" if start else ""
    sql = f"""
WITH sessions AS (
  SELECT DISTINCT session_id, user_id, DATE(timestamp) AS session_date
  FROM {ds}.cooklist_events
  WHERE user_id NOT IN UNNEST(@automated_ids)
),
user_first_seen AS (
  SELECT user_id, MIN(session_date) AS first_seen
  FROM sessions
  GROUP BY user_id
),
cohort AS (
  -- Only cohorts whose full follow-up window has already elapsed (fixes the
  -- baseline bug of comparing a brand-new cohort to a months-old one).
  SELECT user_id, first_seen, DATE_TRUNC(first_seen, WEEK(MONDAY)) AS cohort_week
  FROM user_first_seen
  WHERE first_seen <= @end_date{start_filter}
),
user_returns AS (
  SELECT c.user_id, c.cohort_week,
    EXISTS(
      SELECT 1 FROM sessions AS s
      WHERE s.user_id = c.user_id
        AND s.session_date > c.first_seen
        AND s.session_date <= DATE_ADD(c.first_seen, INTERVAL {window_days} DAY)
    ) AS returned
  FROM cohort AS c
)
SELECT cohort_week, COUNT(*) AS cohort_size, COUNTIF(returned) AS returned,
  ROUND(100 * COUNTIF(returned) / COUNT(*), 1) AS pct_returned
FROM user_returns
GROUP BY cohort_week
ORDER BY cohort_week
"""
    params = [
        bigquery.ArrayQueryParameter("automated_ids", "STRING", automated_ids),
        bigquery.ScalarQueryParameter("end_date", "DATE", end),
    ]
    if start:
        params.append(bigquery.ScalarQueryParameter("start_date", "DATE", start))
    job_config = bigquery.QueryJobConfig(
        maximum_bytes_billed=MAX_BYTES_BILLED, query_parameters=params,
        labels={"app": "cooklist-insights-agent", "tool": "returning-users-cohort"},
    )
    sql_shown = f"-- params: window_days={window_days}, start_date={start or 'earliest data'}, end_date={end}\n{sql}"
    try:
        rows = [dict(r) for r in bigquery.Client(project=PROJECT).query(sql, job_config=job_config).result()]
    except Exception as exc:
        return {"status": "ERROR", "error_details": str(exc), "sql": sql_shown}

    total_cohort = sum(r["cohort_size"] for r in rows)
    total_returned = sum(r["returned"] for r in rows)
    return {
        "status": "SUCCESS",
        "definition": f"returned = at least one more session within {window_days} days of a user's first-ever session",
        "cohorts_included": f"users first seen on or before {end} (so every cohort's {window_days}-day window has elapsed)",
        "overall_cohort_size": total_cohort,
        "overall_returned": total_returned,
        "overall_pct_returned": round(100 * total_returned / total_cohort, 1) if total_cohort else None,
        "automated_accounts_excluded": len(automated_ids),
        "automated_sessions_excluded_all_time": automated_sessions,
        "by_cohort_week": [
            {"cohort_week": str(r["cohort_week"]), "cohort_size": r["cohort_size"],
             "returned": r["returned"], "pct_returned": r["pct_returned"]}
            for r in rows
        ],
        "sql": sql_shown,
    }
