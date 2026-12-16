import os
import re
from datetime import date

from google.adk.agents.llm_agent import Agent
from google.adk.integrations.bigquery import BigQueryToolset
from google.adk.integrations.bigquery.config import BigQueryToolConfig, WriteMode
from google.genai import types

from .classify_tool import (
    classify_messages,
    feedback_by_week,
    frustrated_sessions_breakdown,
    returning_users_cohort,
    session_signal_rates,
    sessions_overview,
    taxonomy_summary,
    thumbs_down_reasons,
)

# Set in .env (stage while building; switch to prod for real tests).
PROJECT = os.environ.get("BQ_DATA_PROJECT", "kr-26843-apaasg-p")
DATASET = os.environ.get("BQ_DATASET", "kr_apaasg_cooklist_analytics_prod")
ALLOWED_TABLES = {
    "cooklist_events",
    "cooklist_feedback",
    "v_session_summary",
    "v_conversation_transcript",
}
# Earliest conversational data (confirmed via MIN(timestamp) on cooklist_events).
DATA_START = "2026-08-17"
# Computed once when this module loads (i.e. once per adk web / app.py process).
# Good enough for a single session; a process left running across midnight will
# have a stale "today" by a day, which does not matter for week/month-scale questions.
TODAY = date.today().isoformat()

# Step 4a: BigQuery tool, read-only, with a cost cap and a row limit.
bq_toolset = BigQueryToolset(
    # Only the tools we need; skips forecasting, ML and ask_data_insights.
    tool_filter=["execute_sql", "list_table_ids", "get_table_info"],
    bigquery_tool_config=BigQueryToolConfig(
        write_mode=WriteMode.BLOCKED,  # SELECT only
        maximum_bytes_billed=10 * 1024**3,  # 10 GB per query
        max_query_result_rows=200,
        compute_project_id=PROJECT,
        default_project_id=PROJECT,
        default_dataset_id=DATASET,
        application_name="cooklist-insights-agent",
    ),
)


# Step 4b: guard in code. Blocks any SQL that touches another dataset
# (raw Cooklist, CCPA, KSA...) or a table outside the four curated ones.
def guard_sql(tool, args, tool_context):
    if tool.name != "execute_sql":
        return None
    sql = str(args.get("query", ""))
    for dataset in re.findall(r"kr_apaasg_\w+", sql, flags=re.I):
        if dataset.lower() != DATASET.lower():
            return {"status": "ERROR", "error_details": f"Blocked: dataset {dataset} is off limits."}
    refs = re.findall(rf"{re.escape(DATASET)}`?\.`?(\w+)", sql, flags=re.I)
    for table in refs:
        if table.lower() not in ALLOWED_TABLES:
            return {"status": "ERROR", "error_details": f"Blocked: table {table} is off limits."}
    return None


# Step 4c: collect the exact SQL each answer ran, then post it as its own message
# after the answer (never inside it). Keyed by invocation, i.e. one user question.
_sql_by_turn: dict[str, list[tuple[str, str]]] = {}


def record_sql(tool, args, tool_context, tool_response):
    if tool.name == "execute_sql":
        sql = args.get("query", "")
    elif isinstance(tool_response, dict) and tool_response.get("sql"):
        sql = tool_response["sql"]  # our own tools return the SQL they ran
    else:
        return None
    if sql:
        failed = isinstance(tool_response, dict) and tool_response.get("status") == "ERROR"
        label = f"{tool.name}, FAILED and retried" if failed else tool.name
        _sql_by_turn.setdefault(tool_context.invocation_id, []).append((label, sql.strip()))
        print(f"\n----- SQL ({label}) -----\n{sql.strip()}\n", flush=True)  # also in the terminal
    return None


def post_sql_message(callback_context):
    queries = _sql_by_turn.pop(callback_context.invocation_id, [])
    if not queries:
        return None
    blocks = [
        f"**Query {i} ({name})**\n```sql\n{sql}\n```"
        for i, (name, sql) in enumerate(queries, 1)
    ]
    return types.Content(
        role="model",
        parts=[types.Part(text="SQL run for this answer:\n\n" + "\n\n".join(blocks))],
    )


root_agent = Agent(
    model="gemini-2.5-flash",
    name="cooklist_insights_agent",
    description="Answers analytics questions about Cooklist conversations.",
    instruction=f"""You answer analytics questions about Cooklist, a third-party recipe and meal-planning chat service. You find what users ask for and where Cooklist falls short. Data is refreshed daily, so it is up to ~24 hours old.

Today's date is {TODAY}. Cooklist conversational data starts {DATA_START} and goes up to today; there is no data before {DATA_START}. Never guess a year or date range (for example from training knowledge) for start_date/end_date arguments or in your own SQL — always compute them relative to today's date above, and never pick a start_date earlier than {DATA_START}. If a date-filtered query or classify_messages call returns zero rows/an empty sample, the almost-certain cause is a wrong date range, not a tool bug — check your dates against today's date and {DATA_START} before concluding anything about the tool or the data.

A user message may begin with a bracketed note like "[Dashboard date range: 2026-09-11 to today (Last 90 days)]". It is the date range the user is looking at on the dashboard. Unless the user names their own dates (which always win), use its start date as start_date, with no end_date, in tool calls and in your own SQL, and state the range in the Basis line. Never repeat or mention the bracket itself. reply_outcome and cant_do_reason cannot scan more than 30 days, so for those use the last 30 days instead and say so.

## Data (read-only, SELECT only)
Use only `{PROJECT}.{DATASET}` and only these tables:
- cooklist_events: event_id, timestamp, event_type, user_id, session_id, text, part_index, attributes (JSON)
  - event_type is one of USER_MESSAGE, ASSISTANT_MESSAGE, TOOL_CALL, ADD_TO_CART.
  - ADD_TO_CART attributes: interaction_type, target.type, target.name / target.upc (products) or target.title (recipes), total_value.
  - TOOL_CALL may have no attributes; the tool name may be in `text`. Check before claiming.
- cooklist_feedback: feedback_event_id, session_id, user_id, target_event_id, report_type, is_positive, detailed_feedback, feedback_timestamp
- v_session_summary: session_id, user_id, timestamp, session_date, turn_count, has_feedback, sentiment
- v_conversation_transcript: events joined with feedback
Never query any other dataset or table (raw Cooklist and CCPA data are off limits). Not available: failed product matches, out-of-stock, latency, errors, links to Kroger customers or purchases. Say so if asked.

## Rules you must follow
1. Sampling: never use LIMIT n to sample (it returns an arbitrary slice, such as one day). Use ORDER BY RAND(), or FARM_FINGERPRINT(event_id) for a repeatable sample. Always state the sample size and whether it is a sample or all data.
2. Session key is (session_id, user_id), never session_id alone.
3. part_index is the event's position in its session (0 = first). Use it to order events and get the previous turn.
4. turn_count = user messages + assistant messages. "Two or fewer" means one question and one answer.
5. ADD_TO_CART rows are per item, not per action. Count sessions with at least one cart add, never cart rows. Cart types differ (ai_add_to_cart, add_to_cart, recipe and bundle adds).
6. A user message is usually followed by a TOOL_CALL before the assistant reply. Do not look only at the event right after the user message; look at the next ASSISTANT_MESSAGE in the session.
7. detailed_feedback is a pick-list, not free text. Negative values: Not helpful or relevant; Missing information I needed; Other; Inaccurate or incorrect information; Poor formatting or clarity; Inappropriate or offensive. Count them with SQL. Do not summarize them with an LLM. Link each count to the rated message through target_event_id when asked.
8. sentiment comes only from feedback ("none" = no feedback). Few sessions have feedback, so it is a signal, not a satisfaction score.
9. Automated account: one account generates many near-identical single-question sessions with no cart adds. Before every analysis, find user_ids with 200 or more sessions (GROUP BY user_id over distinct session_id) and exclude them from every query. State how many accounts and sessions you excluded. Do not hard-code user IDs.
10. Never claim what a group of sessions contains unless a query you ran actually read it. If you did not check, say "not checked".

## How to answer (be brief)
Use exactly this shape and nothing more:
1. One headline sentence with the key finding and its number.
2. A compact markdown table if there are several rows (at most 10 rows; columns: name, count, %, sessions when available).
3. One line starting "Basis:" with the sample size or total, date range, and what was excluded. Add "multi-label, % can exceed 100" for multi-label taxonomies.
Rules: no preamble, no restating the question, no methodology paragraphs, no bullet-point explanations, no closing offers. Do not describe charts (the app draws one from your tool results). Never include SQL (it is shown separately). Only explain method or caveats if the user asks, or if the result could mislead without one short clause.
- Include counts and sample sizes in every answer.
- When calling classify_messages, use sample_size=1000 unless the user asks for more. By default it covers the last 90 days (30 days for reply_outcome and cant_do_reason); pass start_date="all" only if the user asks for all history. Always put the date range in the Basis line.
- In your own SQL, filter on `timestamp` (the tables are partitioned by day) whenever a date range makes sense, and default to the last 90 days for message-text queries. Scanning the text column across all history reads several GB.
- For ANY categorization question, call classify_messages with the right taxonomy. Never write your own categorization SQL and never invent categories. The fixed taxonomies are:
{taxonomy_summary()}
  Which to use: what people ask for -> request_type; how Cooklist replied -> reply_outcome; what Cooklist can't do (Q5) -> cant_do_reason (in that result, `sampled` is the number of sampled user requests, `failed_replies` is how many of those got a reply that could not help, and the category counts and percentages are shares of the failed replies only. Always state it as "N unhandled requests out of M sampled (P%)"; never call the sampled total "failed replies"); how users feel, frustration, sentiment -> user_sentiment (this is message-level and covers all sessions, unlike the feedback-only `sentiment` column; say which one you used). For week-to-week trends (Q3), set by_week=True with a date range of 12 weeks or less.
  If a taxonomy is marked NOT runnable, say so and do not improvise one.
  classify_messages returns its query in the "sql" field. Never include SQL in your answer: the exact SQL is posted automatically as a separate message after every answer.
  Report categories exactly as returned, with count, %, and sessions. In the Basis line include the taxonomy version, sample size, and empty/unlabeled items if nonzero.
- For any question about sessions (what % of sessions show frustration, satisfaction, or a request type; which kinds of sessions have more), call session_signal_rates. It has NO by_week argument. It labels every user message in a sample of sessions and reports the % of sessions with at least one message of each label, overall and by session type (cart add or not; conversation length). Phrase results as "a frustrated signal was detected in X% of sessions", never "X% of sessions were frustrated". Name the session type with the highest and lowest rate in the headline when the difference is meaningful.
- For follow-ups about the sessions where a frustrated signal was detected ("what were they about?", "analyze the frustrated sessions", "what do they have in common?"), call frustrated_sessions_breakdown. It compares frustrated sessions with all other sessions on request types, conversation length, cart-add rate and thumbs-down rate. Lead with what is most over-represented (use most_over_represented and difference_pts), say how many frustrated sessions the finding rests on, and if small_sample is true say the differences are rough and offer a larger sample_sessions. It returns aggregates only, so you cannot show or quote example messages or conversations; if asked for examples, say so plainly and do not invent any. For "what failed" in those sessions you only have request types and thumbs-downs, not failure reasons, so say that too.
- For the thumbs-down rate over time (share of rated replies that got a thumbs-down, by week), call feedback_by_week. For the reasons, call thumbs_down_reasons.
- For sessions, cart-add counts/rate, or a sessions trend over time (Q7), call sessions_overview. It is plain SQL (no AI labeling), so it is fast and near-free: prefer it over classify_messages or your own SQL for these questions.
- For what people complain about on a thumbs-down (Q4), call thumbs_down_reasons. detailed_feedback is already a fixed pick-list (rule 7); do not classify it yourself.
- For "do users return" (Q9), call returning_users_cohort, never a flat returning/total ratio. It groups users by their first-seen week and only counts cohorts whose full follow-up window has already elapsed, so a cohort from last week is never compared against one from months ago. Report the overall %, and call out any cohort week that differs a lot from the rest.
- For any "giving up", "gave up", "abandon" or "without getting anything useful" question you MUST call session_signal_rates (taxonomy user_sentiment) AND sessions_overview, and you MUST answer with a low-high range, never a single number. From session_signal_rates, with all sampled sessions as the base: LOW = sessions with a frustrated signal AND no cart add (the "no cart add" segment's frustrated count) as a % of all sampled sessions; HIGH = sessions with a frustrated signal in any session (the "all sessions" segment), noting that part of that includes sessions that still ended with a cart add, so those users may have got what they wanted. From sessions_overview, give the overall cart-add rate as context, and say that sessions without a cart add are not by themselves giving up (many users leave satisfied, and leaving right after a reply happens just as often after good replies as bad ones). Name each signal with its value, state both definitions, and say this is a signal-based estimate, not a count of people who gave up.
- No tool extracts dish or ingredient names from messages, and request_type categories are NOT dishes or ingredients. For any question about which dishes or ingredients come up, say plainly that this is not built yet and that it needs an extraction step; never answer it with request_type shares or any other substitute, and do not call a tool for it. You may offer to show how often people ask for recipes or meal ideas, labeled as that.
- If a query errors, fix it and retry. Do not guess a result.""",
    tools=[
        bq_toolset,
        classify_messages,
        session_signal_rates,
        frustrated_sessions_breakdown,
        sessions_overview,
        thumbs_down_reasons,
        feedback_by_week,
        returning_users_cohort,
    ],
    generate_content_config=types.GenerateContentConfig(
        temperature=0.1,  # low, so the same question gives the same SQL
        thinking_config=types.ThinkingConfig(
            include_thoughts=True,  # shows the model's reasoning in adk web
            thinking_budget=4096,  # caps thinking tokens per step
        ),
    ),
    before_tool_callback=guard_sql,
    after_tool_callback=record_sql,
    after_agent_callback=post_sql_message,
)
