# Cooklist Conversation Analytics: Knowledge Transfer

Draft v2, 2026-12-15. Items in [brackets] still need filling in or confirming.

## 1. Overview

**Purpose.** This page documents the Cooklist conversation analytics work: the data available, how conversations are labeled, what the data can and cannot tell us, and how it could connect to clickstream and transaction data.

## 2. Data Sources and Curated Schema

**Raw export.** Cooklist's conversation export is loaded into BigQuery as the raw table [`kr_apaasg_cooklist_raw_prod.cooklist_conversations_raw`: confirm name, owner and refresh schedule]. Each row is one chat session. An `items` column holds all of that session's events (messages, tool calls, cart actions and feedback) as nested JSON. The data can be about a day behind. The curated layer below flattens this into one row per event, and the analysis tools read only the curated layer. The raw table is readable with normal access, but it is not flattened, so use it only to check a field the curated layer drops (see section 5). CCPA data is not accessible.

**Curated layer.** The dataset `kr_apaasg_cooklist_analytics_prod` holds two tables and two views built on the raw export. All analysis reads these.

| Object | One row per | Key columns |
| --- | --- | --- |
| `cooklist_events` (table) | event: user message, assistant reply, tool call or add-to-cart | `event_id`, `timestamp`, `event_type`, `user_id`, `session_id`, `text`, `part_index`, `attributes` |
| `cooklist_feedback` (table) | thumbs up or down on one assistant message | `feedback_event_id`, `target_event_id`, `is_positive`, `detailed_feedback`, `feedback_timestamp` |
| `v_session_summary` (view) | session | `session_date`, `turn_count`, `has_feedback`, `sentiment` |
| `v_conversation_transcript` (view) | message, with its feedback | `part_index`, `text`, `feedback_is_positive`, `feedback_detailed` |

**Things to know about the data.**
- **Identifiers.** `user_id` is a Cooklist profile ID, not a Kroger customer ID. A session is identified by `(session_id, user_id)`, as the curated views define it. In the current prod data every `session_id` belongs to one user, so either key gives the same count today. Use both as a safeguard in case an ID is ever reused.
- **One automated account.** One `user_id` has 24,738 sessions, about 4% of all sessions. Almost all are a single question (24,737 of 24,738), none has a cart add, and its 24,740 messages contain only 398 distinct texts. The next highest user has 108 sessions and the median user has 1. Exclude any `user_id` with 200 or more sessions from every analysis. The threshold sits in the gap between 108 and 24,738, so any value from about 110 up to several thousand gives the same result today. Compute the list once and pass it into the query, because a subquery on the sessions view inside the main query stops BigQuery from pruning partitions. This is the only filter for automated or test traffic. Other test or internal accounts under 200 sessions are not removed and have not been checked for.
- **Cart adds are events.** Each item added to a cart is its own `ADD_TO_CART` row, so one session can have many. In prod there are 1,052,336 cart-add rows but 107,935 sessions with a cart add. For a conversation-level rate, count each session once.
- **A tool call sits between a user message and its reply.** To link a message to its reply, order events by `part_index` and skip tool calls. The reply is not the next row.
- **Feedback is sparse.** `detailed_feedback` is a fixed pick-list, not free text, so it is counted with SQL. `sentiment` in `v_session_summary` comes only from feedback, so it is not a satisfaction score.
- **Date range and volume.** Data starts in the week of 2026-08-17 (a partial week). A normal week is about 37,000 sessions and 270,000 events. Sampled results should always state the date range and sample size.
- **Sampling.** Sample with a hash (`FARM_FINGERPRINT(event_id)`), not `LIMIT`. `LIMIT 500` returns the first rows, not a sample.
- **Environments.** The stage dataset is mostly test traffic. Use prod.

**Note: weekly aggregate tables.** A request has been submitted to the platform team to create five tables in one prod dataset, `kr-26843-apaasg-p.kr_apaasg_cooklist_insights_prod`: one table of labels for every message and reply, one table of per-session facts, and three small report tables with weekly summaries. A weekly scheduled query would add each new week's rows. No message text is stored in them. The request is on hold due to the production freeze. Until the tables exist, every number is computed live from a sample. For more on the request, see [link].

| Table | One row per | Holds |
| --- | --- | --- |
| `cooklist_labels` | label on a message or reply | the only model output; a `taxonomy` column says which list |
| `cooklist_session_facts` | session | cart add, thumbs-down, frustrated signal, request types, failed reply |
| `cooklist_report_weekly` | week | headline numbers |
| `cooklist_report_by_category` | category, report and week | breakdowns by request type, reason and so on |
| `cooklist_report_returning` | cohort week | returning users within 30 days |

## 3. Questions the Data Can Answer

Labels mentioned here (request types, failures) are defined in section 4.1.

| Category | Question | Data needed |
| --- | --- | --- |
| **Usage and demand** | What do people ask for, and does the mix of request types change week to week? | User message text in `cooklist_events`, labeled with `request_type`, by `timestamp` week |
| | When do people use Cooklist? | Session start `timestamp` in `v_session_summary`, grouped by day of week and hour |
| | How long are conversations? | `turn_count` in `v_session_summary` (messages per session) |
| **Outcomes** | Do conversations lead to a cart add, and which request types lead to one? | `ADD_TO_CART` events in `cooklist_events` per session, with `request_type` labels on the session's user messages |
| | How much is added to carts? | `total_value` in the `attributes` of `ADD_TO_CART` events. It is the value of items added, not purchases or revenue, and some events have no value |
| **Feedback and satisfaction** | What do people complain about, overall and by request type? | `is_positive` and `detailed_feedback` in `cooklist_feedback`; for the request-type split, feedback joined on `target_event_id` to the message it rates, plus `request_type` labels |
| | How often do users rate a reply? | `has_feedback` in `v_session_summary` |
| | Are people frustrated? | `user_sentiment` labels (`frustrated`) on user messages, counted per session. This is a signal, not a count of unhappy people |
| **Cooklist coverage** | What can't Cooklist do, and why? | `reply_outcome` labels on assistant replies, then `cant_do_reason` labels on the failed request and its reply |
| | Which request types fail most often? | `request_type` labels on user messages, linked to the next assistant reply's `reply_outcome` by `part_index` (skipping tool calls) |
| | Which tools does Cooklist call? | `tool_name` inside the `attributes` of `TOOL_CALL` events |
| **Retention** | Do users come back? | Session dates per `user_id` in `cooklist_events`: first-seen week and a 30-day follow-up window |
| | How many sessions does a user have? | Distinct `session_id` per `user_id` in `v_session_summary` |

Questions the data cannot answer yet are in section 5.

## 4. Insights

### 4.1 Taxonomies and label validation

Messages and replies are labeled with BigQuery `AI.CLASSIFY` on `gemini-2.5-flash`. The model sees each category's name and description, so the description decides the label. The YAML files in `taxonomy/` are the source of truth.

| List | Question it answers | Applies to | Labels |
| --- | --- | --- | --- |
| `request_type` (several per message) | What did the user ask for? | user messages | `add_items_or_list`, `recipe_or_meal_ideas`, `deals_and_rewards`, `product_lookup`, `cart_and_orders`, `customer_service`, `pharmacy_and_health`, `greeting_or_chitchat`, `other` |
| `user_sentiment` | How does the user seem to feel? | user messages | `satisfied`, `neutral`, `confused`, `frustrated` |
| `reply_outcome` | How did Cooklist's reply go? | assistant replies, full text | `answered`, `clarifying_question`, `cannot_help_or_redirected`, `error_or_no_result`, `refusal_or_off_topic`, `greeting_or_closing`, `other` |
| `cant_do_reason` | Why did a failed request fail? | failed request plus its reply | `account_or_order_action`, `deals_and_pricing_info`, `non_food_service`, `product_not_found`, `unsupported_input`, `unsupported_feature`, `other` |

That is 27 labels in total.

**How the labels were determined.** The category lists were drafted from the most common raw user messages (the top 20 from the first baseline run on prod) and domain knowledge of how Cooklist works. Labeling is zero-shot: each message or reply goes to `AI.CLASSIFY` with only the category names and descriptions. Replies are labeled on their full text.

**How the labels were validated.** There is no set of known-correct labels, so validation used two checks.
1. **Comparison with user feedback.** Labels that mean "went badly" should be more common where users gave a thumbs-down. `frustrated` is 2.1 times as common in thumbs-down sessions (5.3 times right after one), and failure outcomes make up 22.3% of thumbs-down replies against 8.3% of thumbs-up replies.
2. **AI-assisted review of samples.** For `request_type`, `reply_outcome` and `cant_do_reason`, up to 15 labeled examples per label were reviewed against the category descriptions. Where a label was often wrong, its description was reworded and checked again. 

### 4.2 Baseline findings

Results from prod on 2026-12-15, computed with the labels from above. The queries are in `sql/cooklist_insight_queries.sql`, which says how to run them in the BigQuery console. Five of the eight call Gemini and cost money, and three call no model. To refresh these numbers, re-run the queries with a new end date. Once the weekly tables exist (section 2), they can be read from those tables instead.

**Key takeaways**

All figures are from prod data for the last 90 days (2026-09-16 to 2026-12-14, the latest data) unless a bullet gives another window, and they exclude the one automated account. Margins of error in the Basis column are 95% margins and assume a random sample.

- **What people ask for.** Of 2,000 sampled user messages, 28.3% were product lookups and 18.4% were requests to add items to a list or cart. A message can carry several labels, so the shares do not add to 100%.
- **How requests change over time.** Across 13 weekly samples of 1,000 user messages each (the weeks of 2026-09-14 to 2026-12-07), product lookups stayed between 23.9% and 31.5% of messages. Requests to add items rose from 13.3% in the week of 2026-09-14 to 23.6% in the week of 2026-12-07.
- **Cart adds.** 17.6% of conversations included a cart add: 88,523 of 502,341 sessions (a full count, not a sample).
- **Thumbs-down reasons.** Of 4,042 thumbs-downs (a full count), 40.6% gave "Not helpful or relevant", the most common reason.
- **Frustration.** A frustrated signal was detected in 11.0% of 500 sampled sessions.
- **What Cooklist could not do.** In a sample of 2,000 user requests from the last 30 days (2026-11-15 to 2026-12-14), 9.8% (196) had a reply that failed. Account or order actions was the most common reason (34.7% of the 196 failures), but the ranking of the reasons is rough because the sample holds only 196 failures.

| Category | Finding | Result | Basis |
| --- | --- | --- | --- |
| **Usage and demand** | Top requests | Product lookup 28.3%, add items 18.4%, recipes 14.8%, deals 11.7%, customer service 11.6%, cart and orders 9.8% | Sample estimate: 2,000 messages, last 90 days. Margin ±2.0 points for product lookup, ±1.7 for add items |
| | Weekly request mix | Product lookup between 23.9% and 31.5%; adding items from 13.3% to 24.0%; recipes between 9.6% and 18.1% | Sample estimate: 1,000 messages per week, 13 weeks from 2026-09-14. Margin about ±2 to ±3 points per week; the rise in adding items (a 10-point gap) is larger than that |
| **Outcomes** | Cart-add rate | 17.6% of conversations (88,523 of 502,341) | Full count: last 90 days |
| | Request types in sessions with and without a cart add | Product lookup 54.7% and add items 65.1% of cart-add sessions, against 28.0% and 16.9% of sessions without one; customer service 1.2% against 20.5% | Sample estimate: 500 sessions, 86 with a cart add. Margins of ±5 points or more |
| **Feedback and satisfaction** | Thumbs-down reasons | Not helpful or relevant 40.6%, Missing information 20.5%, Other 17.6%, Inaccurate 14.9%, Poor formatting 5.6%, Inappropriate 0.8% | Full count: 4,042 thumbs-downs, last 90 days |
| | Frustrated signal | 11.0% of sessions overall; 4.7% of sessions with a cart add against 12.3% without | Sample estimate: 500 sessions, last 90 days. Margin ±2.7 points overall, ±4.5 for sessions with a cart add (86 sessions). A signal in the messages, not a count of people who gave up |
| **Cooklist coverage** | Why Cooklist couldn't help | Account or order action 34.7%, unsupported feature 22.4%, deals and pricing 18.4%, product not found 10.2%, non-food service 9.7%, other 4.1% | Sample estimate: 196 failed replies out of 2,000 requests, last 30 days. Margin ±6.7 points on the top reason; margins vary for the other reasons. The ranking of reasons is uncertain |
| **Retention** | Return rate | 7.9% of users returned within 30 days of their first session (31,562 of 398,078) | Full count: users grouped by first-seen week, only cohorts with a full 30-day window |

## 5. Data Gaps

The conversation data does not capture the following, so these questions cannot be answered from it today.

| Category | Question | What would be needed |
| --- | --- | --- |
| **Purchases** | Did a conversation lead to a purchase? | A link from Cooklist users to transactions has not been identified yet (see section 6). A cart or order ID on cart-add events would make the match exact |
| **Customer identity** | Who are the users in terms of Kroger customers or households? | A Kroger identifier logged with each session (`guid`, loyalty ID or `ehhn`), or a mapping from Cooklist's account system. `user_id` comes from the export's `kroger_user_id` column, and what it identifies is not known |
| **Context** | Which channel (web or app) or banner did a session come from? | The fields exist in the raw export, but the curated layer drops them. Carry them into the curated layer, or join to clickstream once conversations are linked to it |
| | Which agent handled a request? | An agent identifier logged with each event |
| **Reliability** | How often does Cooklist hit an error, and how slow is it? | Error status and response time logged on each reply |
| | Which products could not be found or were out of stock? | Product-match and stock events logged by Cooklist |

**Other limits to keep in mind**
- **What a join can fix.** Purchases could come from transactions once conversations are linked to them (section 6). Channel and banner are already in the raw export. Customer identity, agent, errors, latency and product-match events would need the Cooklist team to log them.
- **Cart value is partial.** Some cart-add events carry no `total_value`. On the one day checked (2026-12-01), about 19% had none, so cart value totals are understated.
- **Short history.** The data starts in the week of 2026-08-17, so there is no earlier baseline and only a few months of trend.
- **Sparse feedback.** Only a small share of replies are rated, so satisfaction can only be estimated from the labels, not measured directly.
- **Automated and test traffic.** The 200-session rule is the only filter. Other test or internal accounts are not removed and have not been checked for.

## 6. Customer Journey

The goal is a complete view of the customer: what they asked Cooklist, what they did next on the site or app, and what they bought. A customer leaves a trail in three places, and each place records a different ID.

| Step | Where it is recorded | ID used | What it answers |
| --- | --- | --- | --- |
| 1. Talks to Cooklist | Cooklist conversation export | `user_id` | What did they ask for? How did Cooklist reply? Did they add to the cart? Did they give feedback? |
| 2. Browses and adds to cart | Clickstream | `guid` | Which banner and channel? What else did they do? Did the session include an add-to-cart or an order? |
| 3. Buys | Transactions | `ehhn` (household) | What did they buy, when, where, and for how much? |

Following one customer through all three steps means linking each step to the next.

- **Steps 2 and 3 are linked.** A mapping table from `guid` to `ehhn` already exists, and the KSA analysis uses it every week.
- **Steps 1 and 2 are not linked yet.** No mapping between Cooklist's `user_id` and a clickstream ID has been found. Until one exists, a Cooklist conversation cannot be followed into clickstream or transactions. What was tested is described below.

Clickstream, transactions and the `guid` to `ehhn` mapping are described in the README of the KSA analysis repository (`8451LLC/ksa_engagement_analysis`), so they are not repeated here.

**What was tested.** The test checked whether any clickstream ID (`effo_account_guid`, `guid` or `pid`) matches the `user_id` of any of the 531,227 Cooklist users, on a sample of 1,000 IDs from one week of `cooklist`-component events. No direct match was found in the tested sample.

## 7. Repo Map

| What | Where |
| --- | --- |
| Category lists | `taxonomy/*.yaml` |
| Labeling and analysis tools | `cooklist_insights_agent/classify_tool.py` |
| Agent and its rules | `cooklist_insights_agent/agent.py` |
| Prototype dashboard | `app.py` |
| Table design and column sources | `docs/cooklist_report_tables_reference.md` |
| Create-table SQL | `sql/cooklist_tables_ddl.sql` |
| Weekly scheduled query | `sql/cooklist_weekly_job.sql`, generated by `checks/build_weekly_job_sql.py` (`--dry-run` validates the SELECTs) |
| Nine baseline questions | `checks/run_nine_questions.py`, results in `checks/nine_questions_results.json` |
| Number cross-check | `checks/crosscheck_numbers.py` |
| Label validation | `checks/sentiment_vs_feedback.py`, `reply_outcome_vs_feedback.py`, `label_spotcheck.py`, `apply_review.py` |
| Cost estimate | `checks/pipeline_cost_estimate.py` |
| Review files (real customer text, local only) | `outputs/` |

**Setup notes.**
- Run scripts with `.venv/bin/python`.
- Sign in with `gcloud auth application-default login`. Credentials expire.
- The project `.env` points at **stage**. For prod, set `BQ_DATA_PROJECT=kr-26843-apaasg-p` and `BQ_DATASET=kr_apaasg_cooklist_analytics_prod`, or a run silently uses stage.
- Each query has a 10 GB scan cap. Replies are long: about 6.6 GB for 90 days, against 3 GB for user messages.
- Never commit `outputs/`. It holds real customer text.
