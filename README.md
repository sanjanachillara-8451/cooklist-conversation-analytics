# Cooklist conversation analytics

Analysis of Cooklist conversation data in BigQuery: what users ask for, how Cooklist's replies go, cart adds, feedback and return rate. Messages and replies are labeled with BigQuery `AI.CLASSIFY`. The full write-up (data, labels, findings, gaps, customer journey) is on the Confluence page: (https://kroger.atlassian.net/wiki/spaces/AC/pages/2135392274/Cooklist+Conversation+Analytics#Taxonomies-and-Label-Validation).

## Layout

| Folder or file | What it holds |
| --- | --- |
| `taxonomy/` | The label lists (`request_type`, `user_sentiment`, `reply_outcome`, `cant_do_reason`). The category descriptions are what the model sees. `session_outcome` is defined but not built. |
| `sql/` | Generated SQL: the weekly scheduled query (the platform team has been asked to run it every Tuesday at 05:00), the baseline insight queries, and the DDL for the planned summary tables. Change the taxonomy files or the generators in `checks/`, not these files. |
| `docs/` | Written notes: the knowledge-transfer page (repo copy) and the column-by-column design of the planned tables. |
| `checks/` | Scripts that build the SQL and validate the labels. Regenerate the SQL with `.venv/bin/python checks/build_weekly_job_sql.py` and `.venv/bin/python checks/build_insight_queries.py`. |
| `cooklist_insights_agent/` | The ADK agent (`agent.py`) and the classification tools (`classify_tool.py`). |
| `app.py` | Streamlit prototype (dashboard and chat), run with `.venv/bin/streamlit run app.py`. Not the planned path forward. |

## Setup

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
gcloud auth application-default login
```

- The data is in project `kr-26843-apaasg-p`, dataset `kr_apaasg_cooklist_analytics_prod`. The code defaults to these. Before running a script against prod, export:
  ```
  export BQ_DATA_PROJECT=kr-26843-apaasg-p
  export BQ_DATASET=kr_apaasg_cooklist_analytics_prod
  ```
- The labeling runs inside BigQuery. The agent and `app.py` also need Gemini access, configured in `cooklist_insights_agent/.env`.
- Queries are capped at 10 GB scanned.
