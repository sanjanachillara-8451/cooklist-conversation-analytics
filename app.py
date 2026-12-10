"""Cooklist Insights chat UI (Streamlit) on top of the ADK agent.

Run from the project folder:
    .venv/bin/streamlit run app.py

Each answer shows: a collapsible progress section (analyzing, running query,
query complete), a short answer, a chart drawn from the tool results, and the
data and SQL in their own collapsible sections.
"""

import asyncio
import queue
import re
import threading
import time
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st
from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / "cooklist_insights_agent" / ".env")  # must run before importing the agent

from google.adk.runners import InMemoryRunner  # noqa: E402
from google.genai import types  # noqa: E402

from cooklist_insights_agent.agent import DATASET, PROJECT, root_agent  # noqa: E402

APP_NAME = "cooklist_insights"
USER_ID = "local_user"
SQL_MESSAGE_PREFIX = "SQL run for this answer:"  # posted by the agent for adk web; shown here in an expander instead

# Chart colors (validated reference palette): one hue for ranked bars,
# categorical slots 1-5 in fixed order for trend lines.
BAR_COLOR = "#257de0"
LINE_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac"]

EXAMPLES = [
    "What are the most common things people ask for?",
    "What do people ask for that Cooklist can't do?",
    "How often does a conversation end with a cart add?",
    "Do users return?",
]

st.set_page_config(page_title="Cooklist Insights", page_icon="🥕", layout="centered")


# ---------- agent plumbing ----------
@st.cache_resource
def engine():
    """One event loop in a background thread + one runner, shared across reruns."""
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    return loop, InMemoryRunner(agent=root_agent, app_name=APP_NAME)


def run_coro(coro):
    loop, _ = engine()
    return asyncio.run_coroutine_threadsafe(coro, loop)


def new_session():
    _, runner = engine()
    session = run_coro(
        runner.session_service.create_session(app_name=APP_NAME, user_id=USER_ID)
    ).result()
    st.session_state.session_id = session.id
    st.session_state.history = []


def stream_events(prompt: str, session_id: str):
    """Run the agent in the background loop and yield its events as they arrive."""
    _, runner = engine()
    q: queue.Queue = queue.Queue()

    async def pump():
        try:
            msg = types.Content(role="user", parts=[types.Part(text=prompt)])
            async for event in runner.run_async(
                user_id=USER_ID, session_id=session_id, new_message=msg
            ):
                q.put(("event", event))
        except Exception as exc:  # surfaced in the UI
            q.put(("error", exc))
        finally:
            q.put(("done", None))

    run_coro(pump())
    while True:
        kind, item = q.get()
        if kind == "done":
            return
        yield kind, item


# ---------- step labels ----------
def thought_title(text: str) -> str:
    match = re.search(r"\*\*(.+?)\*\*", text or "")
    return match.group(1).strip() if match else (text or "").strip().split("\n")[0][:80]


def describe_call(name: str, args: dict) -> str:
    if name == "execute_sql":
        return "Running query"
    if name == "classify_messages":
        n = int(args.get("sample_size", 1000))
        week = ", week by week" if args.get("by_week") else ""
        return f"Classifying {n:,} messages ({args.get('taxonomy', '?')}{week})"
    if name == "session_signal_rates":
        n = int(args.get("sample_sessions", 500))
        return f"Labeling messages in {n:,} sessions ({args.get('taxonomy', 'user_sentiment')})"
    return {"list_table_ids": "Listing tables", "get_table_info": "Reading table schema"}.get(
        name, f"Calling {name}"
    )


def describe_result(name: str, resp: dict, secs: float) -> str:
    if resp.get("status") == "ERROR":
        return f"Query failed, retrying: {str(resp.get('error_details', ''))[:140]}"
    if name == "execute_sql":
        n = len(resp.get("rows", []))
        return f"Query complete: {n:,} row{'s' if n != 1 else ''} in {secs:.1f}s"
    if name == "classify_messages":
        sampled = sum(g.get("sampled", 0) for g in resp.get("groups", []))
        return f"Classification complete: {sampled:,} messages labeled in {secs:.1f}s"
    if name == "session_signal_rates":
        segs = resp.get("segments", [])
        n = segs[0]["sessions"] if segs else 0
        msgs = segs[0]["messages_labeled"] if segs else 0
        return f"Labeling complete: {n:,} sessions ({msgs:,} messages) in {secs:.1f}s"
    return f"Done in {secs:.1f}s"


# ---------- charts ----------
def _numeric(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    for col in df.columns:
        converted = pd.to_numeric(df[col], errors="coerce")
        if len(df) and converted.notna().all():
            df[col] = converted
    return df


def ranked_bars(df: pd.DataFrame, cat: str, val: str, title: str) -> alt.Chart:
    d = df.sort_values(val, ascending=False).head(15)
    fmt = ",.1f" if d[val].dtype.kind == "f" else ","
    base = alt.Chart(d).encode(
        y=alt.Y(f"{cat}:N", sort="-x", title=None, axis=alt.Axis(labelLimit=240, ticks=False)),
        x=alt.X(f"{val}:Q", title=title, axis=alt.Axis(gridOpacity=0.25, tickCount=5)),
        tooltip=[alt.Tooltip(c) for c in d.columns],
    )
    bars = base.mark_bar(color=BAR_COLOR, cornerRadiusEnd=4, height={"band": 0.62})
    labels = base.mark_text(align="left", dx=4, fontSize=12).encode(
        text=alt.Text(f"{val}:Q", format=fmt)
    )
    return (bars + labels).properties(height=30 * len(d) + 20).configure_view(stroke=None)


def trend_lines(df: pd.DataFrame) -> alt.Chart:
    top = df.groupby("category")["pct"].mean().sort_values(ascending=False).head(5).index.tolist()
    d = df[df["category"].isin(top)]
    return (
        alt.Chart(d)
        .mark_line(strokeWidth=2, point=alt.OverlayMarkDef(size=64, filled=True))
        .encode(
            x=alt.X("week:T", title=None, axis=alt.Axis(format="%b %d", gridOpacity=0.25)),
            y=alt.Y("pct:Q", title="% of weekly sample", axis=alt.Axis(gridOpacity=0.25)),
            color=alt.Color(
                "category:N",
                scale=alt.Scale(domain=top, range=LINE_COLORS[: len(top)]),
                legend=alt.Legend(orient="top", title=None),
            ),
            tooltip=["week:T", "category:N", "pct:Q", "count:Q", "sessions:Q"],
        )
        .properties(height=320)
        .configure_view(stroke=None)
    )


def single_line(df: pd.DataFrame, time_col: str, val: str) -> alt.Chart:
    return (
        alt.Chart(df)
        .mark_line(color=BAR_COLOR, strokeWidth=2, point=alt.OverlayMarkDef(size=64, filled=True))
        .encode(
            x=alt.X(f"{time_col}:T", title=None, axis=alt.Axis(gridOpacity=0.25)),
            y=alt.Y(f"{val}:Q", title=val, axis=alt.Axis(gridOpacity=0.25)),
            tooltip=[alt.Tooltip(c) for c in df.columns],
        )
        .properties(height=300)
        .configure_view(stroke=None)
    )


def segment_bars(df: pd.DataFrame, title: str) -> alt.Chart:
    """Horizontal bars per session type, kept in their natural order (not ranked)."""
    order = df["segment"].tolist()
    base = alt.Chart(df).encode(
        y=alt.Y("segment:N", sort=order, title=None, axis=alt.Axis(labelLimit=240, ticks=False)),
        x=alt.X("pct_of_sessions:Q", title=title, axis=alt.Axis(gridOpacity=0.25, tickCount=5)),
        tooltip=["segment:N", "pct_of_sessions:Q", "sessions_with_label:Q", "sessions:Q"],
    )
    bars = base.mark_bar(color=BAR_COLOR, cornerRadiusEnd=4, height={"band": 0.62})
    labels = base.mark_text(align="left", dx=4, fontSize=12).encode(
        text=alt.Text("pct_of_sessions:Q", format=".1f")
    )
    return (bars + labels).properties(height=30 * len(df) + 20).configure_view(stroke=None)


def visual_for(name: str, resp: dict):
    """Return (kind, chart_or_None, dataframe) for one successful tool result."""
    if name == "session_signal_rates":
        rows = [
            {"segment_type": s["segment_type"], "segment": s["segment"], "sessions": s["sessions"], **r}
            for s in resp.get("segments", [])
            for r in s["rates"]
        ]
        df = pd.DataFrame(rows)
        if df.empty:
            return None, None, df
        if resp.get("taxonomy") == "user_sentiment":
            # Headline signal: % of sessions with a frustrated message, per session type.
            d = df[df["label"] == "frustrated"].reset_index(drop=True)
            return "chart", segment_bars(d, "% of sessions with a frustrated signal"), df
        d = df[df["segment_type"] == "all"]
        return "chart", ranked_bars(d, "label", "pct_of_sessions", "% of sessions"), df

    if name == "classify_messages":
        groups = resp.get("groups", [])
        title = "% of " + resp.get("pct_base", "sample")
        if len(groups) == 1:
            df = pd.DataFrame(groups[0].get("categories", []))
            if df.empty:
                return None, None, df
            return "chart", ranked_bars(df, "category", "pct", title), df
        df = pd.DataFrame([{"week": g["week"], **c} for g in groups for c in g.get("categories", [])])
        if df.empty:
            return None, None, df
        df["week"] = pd.to_datetime(df["week"])
        return "chart", trend_lines(df), df

    if name == "execute_sql":
        df = _numeric(pd.DataFrame(resp.get("rows", [])))
        if df.empty:
            return None, None, df
        nums = [c for c in df.columns if df[c].dtype.kind in "if"]
        others = [c for c in df.columns if c not in nums]
        if len(df) == 1 and nums and not others:
            return "metrics", None, df
        time_cols = [c for c in others if re.search(r"week|date|day|month|cohort", c, re.I)]
        if time_cols and nums and len(df) >= 3:
            d = df.copy()
            d[time_cols[0]] = pd.to_datetime(d[time_cols[0]], errors="coerce")
            if d[time_cols[0]].notna().all() and len(others) == 1:
                return "chart", single_line(d.sort_values(time_cols[0]), time_cols[0], nums[0]), df
        if len(others) == 1 and nums and 2 <= len(df) <= 25:
            return "chart", ranked_bars(df, others[0], nums[0], nums[0]), df
        return None, None, df
    return None, None, pd.DataFrame()


def render_extras(turn: dict, key: str):
    # Chart the most recent result that can be charted (skips helper lookups).
    for i, (name, resp) in enumerate(reversed(turn["results"])):
        kind, chart, df = visual_for(name, resp)
        if kind == "metrics":
            cols = st.columns(min(len(df.columns), 4))
            for col, (label, value) in zip(cols, df.iloc[0].items()):
                col.metric(label.replace("_", " ").capitalize(), f"{value:,}")
        elif kind == "chart":
            st.altair_chart(chart, width="stretch", key=f"{key}-chart-{i}")
        if kind:
            with st.expander("Data"):
                st.dataframe(df, hide_index=True, width="stretch", key=f"{key}-data-{i}")
            break
    if turn["sql"]:
        with st.expander(f"SQL ({len(turn['sql'])} quer{'y' if len(turn['sql']) == 1 else 'ies'})"):
            for n, (label, sql) in enumerate(turn["sql"], 1):
                st.caption(f"Query {n} · {label}")
                st.code(sql, language="sql")


# ---------- page ----------
if "session_id" not in st.session_state:
    new_session()

with st.sidebar:
    st.subheader("Cooklist Insights")
    st.caption(f"Data: `{PROJECT}.{DATASET}`")
    if st.button("New conversation", width="stretch"):
        new_session()
        st.rerun()
    st.divider()
    st.caption("Try asking")
    for example in EXAMPLES:
        if st.button(example, width="stretch"):
            st.session_state.pending_prompt = example

st.title("Cooklist Insights")
st.caption("Ask about what people ask Cooklist, where it falls short, and what leads to cart adds.")

# Replay the conversation so far.
for idx, msg in enumerate(st.session_state.history):
    with st.chat_message(msg["role"]):
        if msg["role"] == "user":
            st.markdown(msg["text"])
            continue
        with st.expander(f"✓ Analysis complete in {msg['seconds']:.0f}s"):
            for step in msg["steps"]:
                st.markdown(f"- {step}")
        st.markdown(msg["text"])
        render_extras(msg, key=f"h{idx}")

prompt = st.chat_input("Ask about Cooklist conversations…") or st.session_state.pop(
    "pending_prompt", None
)

if prompt:
    st.session_state.history.append({"role": "user", "text": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        turn = {"role": "assistant", "text": "", "steps": [], "results": [], "sql": [], "seconds": 0}
        status = st.status("Analyzing your question…", expanded=True)
        answer_box = st.empty()
        pending: dict = {}  # call id -> (tool name, start time, sql)
        started = time.time()

        def step(text: str):
            turn["steps"].append(text)
            status.markdown(f"- {text}")

        for kind, item in stream_events(prompt, st.session_state.session_id):
            if kind == "error":
                turn["text"] = f"Something went wrong: `{item}`"
                status.update(label="Error", state="error")
                break
            event = item
            parts = event.content.parts if event.content and event.content.parts else []
            final = event.is_final_response()
            for part in parts:
                if part.thought and part.text:
                    step(f"Analyzing: {thought_title(part.text)}")
                elif part.function_call:
                    fc = part.function_call
                    args = dict(fc.args or {})
                    label = describe_call(fc.name, args)
                    pending[fc.id or fc.name] = (fc.name, time.time(), args.get("query", ""))
                    step(label + "…")
                    status.update(label=label + "…")
                elif part.function_response:
                    fr = part.function_response
                    resp = dict(fr.response or {})
                    name, t0, sql = pending.pop(fr.id or fr.name, (fr.name, time.time(), ""))
                    step(describe_result(name, resp, time.time() - t0))
                    failed = resp.get("status") == "ERROR"
                    sql = resp.get("sql") or sql  # our own tools return their SQL
                    if sql:
                        turn["sql"].append((f"{name} · failed" if failed else name, sql.strip()))
                    if not failed:
                        turn["results"].append((name, resp))
                elif part.text and not part.text.startswith(SQL_MESSAGE_PREFIX):
                    if final:
                        turn["text"] += part.text
                        answer_box.markdown(turn["text"])
                    else:
                        step(part.text.strip()[:160])

        turn["seconds"] = time.time() - started
        if not turn["text"].startswith("Something went wrong"):
            status.update(
                label=f"✓ Analysis complete in {turn['seconds']:.0f}s",
                state="complete",
                expanded=False,
            )
        answer_box.markdown(turn["text"] or "_No answer was returned._")
        render_extras(turn, key=f"h{len(st.session_state.history)}")
    st.session_state.history.append(turn)
