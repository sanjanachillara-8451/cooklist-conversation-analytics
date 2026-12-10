# Cooklist Insights Agent: Project Context

Handoff summary of the scoping and brainstorming so far. Numbers are deliberately left out: the agent computes them, and the baseline results are in `Cooklist_Agent_Baseline_Test_2026-11-24.xlsx`.

## 1. Goal
Build an ADK agent that answers conversational-analytics questions on Cooklist data (what users ask, where Cooklist falls short or isn't helpful) **more reliably than the existing BigQuery agent**, with a dashboard on top. The source data refreshes once a day, so the dashboard is daily, not real time.

## 2. The data (structure)
Cooklist is a third-party recipe and meal-planning chat service. Daily exports land in a Kroger GCS bucket, an ETL builds the curated tables below, and the data is up to ~24 hours old.

- **Use prod:** project `kr-26843-apaasg-p`, dataset `kr_apaasg_cooklist_analytics_prod`. Stage holds test traffic only.
- `cooklist_events`: event_id, timestamp, event_type, user_id, session_id, text, part_index, attributes (JSON)
  - event_type: USER_MESSAGE, ASSISTANT_MESSAGE, TOOL_CALL, ADD_TO_CART
  - ADD_TO_CART attributes: interaction_type, target.type, target.name / target.upc (products) or target.title (recipes), total_value
  - TOOL_CALL appears to have no attributes (confirm; tool name may be in `text`)
- `cooklist_feedback`: feedback_event_id, session_id, user_id, target_event_id, report_type, is_positive, detailed_feedback, feedback_timestamp
- `v_session_summary`: session_id, user_id, timestamp, session_date, turn_count, has_feedback, sentiment
- `v_conversation_transcript`: events joined with feedback
- **Off limits:** the raw Cooklist table and `ccpa_transcripts` (privacy-sensitive).
- **Not available:** failed product matches, out-of-stock, latency, errors, and any link to Kroger customers or purchases.

## 3. Rules and traps (get these right)
- Never use `LIMIT n` as a sample (it returns an arbitrary slice, e.g. one day). Use `ORDER BY RAND()`, or `FARM_FINGERPRINT(event_id)` for repeatable samples.
- Session key is `(session_id, user_id)`, not `session_id` alone. `user_id` is Cooklist's own `profileAlias`.
- `part_index` is the event's position within its session (0 = first). Use it to order events and get the previous turn.
- `turn_count` = user messages + assistant messages. "Two or fewer" means one question and one answer.
- ADD_TO_CART rows are per item, not per action. Count sessions with a cart add, not cart events. Cart types differ (ai_add_to_cart, add_to_cart, recipe and bundle adds).
- A user message is usually followed by a TOOL_CALL before the assistant reply, so "reply right after the user message" misses most replies.
- `detailed_feedback` is a **pick-list, not free text**. Negative values: Not helpful or relevant; Missing information I needed; Other; Inaccurate or incorrect information; Poor formatting or clarity; Inappropriate or offensive. Count them; don't summarize them with an LLM.
- `sentiment` comes only from feedback ("none" = no feedback). Few sessions have feedback, so it's a signal, not a satisfaction score.
- One account generates many near-identical single-question sessions with no cart adds. It looks automated (inferred, confirm). Exclude it (e.g. accounts with 200+ sessions) in every analysis.
- Never claim what a group of sessions contains unless the query actually read it.

## 4. Prior approaches
- **Nick Starr, BigQuery Conversational Analytics agent (PoC):** Google's managed Gemini-in-BigQuery data agent over the curated tables. His doc names a custom ADK agent as the fallback.
- **Casey Samagalsky / Virginia Baskin, KSA Engagement Report (Databricks):** weekly adoption and sales impact from clickstream and transactions. Its conversation analysis is a one-time snapshot of sessions that had a cart add. Its session scale looks very different from ours; reconcile before comparing.

## 5. Baseline: the nine test cases
We tested Nick's agent on prod with these questions (results and screenshots are in the Excel). **Our agent is judged on the same nine.**

| # | Question | What a good answer needs |
|---|---|---|
| 1 | What are the most common things people ask for? | Random sample or all data; fixed category list; multi-label; small "Other" |
| 2 | Which dishes and ingredients come up most? | Random sample; distinct sessions; merge singular/plural; dishes separate from ingredients |
| 3 | Do topics change week to week? | Enough messages per week to compare; fixed categories; no explanations that weren't checked |
| 4 | What do people complain about when they thumbs-down? | Counts per reason; link each to the rated message; no invented detail |
| 5 | What do people ask for that Cooklist can't do? | Include replies that come after tool calls; counts per category |
| 6 | How many conversations end with the user giving up? | Defined signals (rephrase, "can't help" reply, thumbs-down, ends after assistant reply); report a range with evidence |
| 7 | How often does a conversation end with a cart add? | Sessions with at least one add; automated account excluded |
| 8 | Which request types lead to a cart add? | Classify every message and check for a cart add after it; not first message only |
| 9 | Do users return? | Cohorts by first-seen week with a follow-up window; automated account excluded |

Summary of the baseline: Nick's agent is good at plain counts and breakdowns, and weaker where answers need text analysis, a stable category list, or checking claims against the data.

## 6. What we're building
**Version 1:** one ADK agent that answers the nine cases correctly.
- Read-only BigQuery access with a cost cap and row limit.
- Instructions carry the rules in section 3.
- Fixed, versioned category list; labels precomputed into a table (`AI.CLASSIFY`).
- Every answer includes counts and sample sizes.
- Test it against the nine cases (`adk eval`).

**Later:** planner, specialist analysts, a verifier that re-checks findings, a findings store (memory), a scheduled daily run, and a dashboard (Looker Studio on the output tables; optional Streamlit chat).

## 7. ADK plan and where to look
- ADK docs (google.github.io/adk-docs): quickstart, agents, tools, BigQuery tools, callbacks, evaluation.
- Installed ADK (this project's venv is 2.15.1): the BigQuery toolset is in `google/adk/integrations/bigquery/` (`BigQueryToolset`, `config.py`, `query_tool.py`). The old `google.adk.tools.bigquery` path is deprecated. The KSA repo pins 1.28.1, so check APIs against the version installed here.
- Local runs use Application Default Credentials: `gcloud auth application-default login` (separate from `gcloud auth login`).
- KSA repo (patterns): `agents/root/agent.py`, `integrations/llm/model_config.py`, `integrations/llm/llm_profiles.py`, `infra/adk.py`.
- Model: start with `gemini-2.5-flash`, low temperature (~0.1), thinking on. Move up only if the nine-case tests show SQL errors.
- Agent folder name uses underscores (ADK requirement): `cooklist_insights_agent`.

## 8. Open questions
- Privacy sign-off for an LLM reading conversation text (source data is documented as anonymized).
- A dataset the agent can write to, and where it runs.
- LLM route: KSA's LiteLLM proxy vs Gemini directly on Vertex.
- How stable `profileAlias` is (one person under several aliases?).
- What `TOOL_CALL.text` contains; cost of labeling every message.
- Reconcile our session scale with the engagement report's.

## 9. Repo rules
- Never commit customer message text, notebook outputs, or `.env` files.
- Keep all queries read-only.
