"""Cooklist Insights: dashboard + chat (Streamlit) on top of the ADK agent.

Run from the project folder:
    .venv/bin/streamlit run app.py

The dashboard and the chat sit side by side (the chat can be hidden from the
sidebar). Each chat answer shows a collapsible progress section, a short answer,
a chart drawn from the tool results, and the data and SQL in their own
collapsible sections.
"""

import asyncio
import json
import queue
import re
import shutil
import threading
import time
from datetime import date, timedelta
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st
from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / "cooklist_insights_agent" / ".env")  # must run before importing the agent

from google.adk.runners import InMemoryRunner  # noqa: E402
from google.genai import types  # noqa: E402

from cooklist_insights_agent.agent import DATA_START, DATASET, PROJECT, root_agent  # noqa: E402
from cooklist_insights_agent.classify_tool import (  # noqa: E402
    classify_messages,
    feedback_by_week,
    returning_users_cohort,
    session_signal_rates,
    sessions_overview,
    thumbs_down_reasons,
)

APP_NAME = "cooklist_insights"
USER_ID = "local_user"
SQL_MESSAGE_PREFIX = "SQL run for this answer:"  # posted by the agent for adk web; shown here in an expander instead

# Chart colors (validated reference palette): one hue for single-series charts,
# categorical slots 1-5 in fixed order for multi-series trend lines.
BAR_COLOR = "#257de0"
LINE_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac"]

EXAMPLES = [
    "What are the most common things people ask for?",
    "What do people ask for that Cooklist can't do?",
    "How often does a conversation end with a cart add?",
    "Do users return?",
]

st.set_page_config(page_title="Cooklist Insights", page_icon="🥕", layout="wide")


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
    return {
        "list_table_ids": "Listing tables",
        "get_table_info": "Reading table schema",
        "sessions_overview": "Counting sessions and cart adds by week",
        "thumbs_down_reasons": "Counting thumbs-down reasons",
        "returning_users_cohort": "Building returning-user cohorts",
    }.get(name, f"Calling {name}")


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
    if name == "sessions_overview":
        return f"Counted {resp.get('total_sessions', 0):,} sessions in {secs:.1f}s"
    if name == "thumbs_down_reasons":
        return f"Counted {resp.get('total_negative_feedback', 0):,} thumbs-downs in {secs:.1f}s"
    if name == "returning_users_cohort":
        return f"Cohorts built: {resp.get('overall_cohort_size', 0):,} new users in {secs:.1f}s"
    return f"Done in {secs:.1f}s"


# ---------- charts ----------
def humanize(value) -> str:
    """add_items_or_list -> Add items or list. Text without underscores is left alone."""
    s = str(value)
    return s.replace("_", " ").capitalize() if "_" in s else s


def _numeric(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    for col in df.columns:
        converted = pd.to_numeric(df[col], errors="coerce")
        if len(df) and converted.notna().all():
            df[col] = converted
    return df


def ranked_bars(df: pd.DataFrame, cat: str, val: str, title: str) -> alt.Chart:
    d = df.sort_values(val, ascending=False).head(15).copy()
    d[cat] = d[cat].map(humanize)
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
    return (bars + labels).properties(height=28 * len(d) + 20).configure_view(stroke=None)


def trend_lines(df: pd.DataFrame) -> alt.Chart:
    df = df.copy()
    df["category"] = df["category"].map(humanize)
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


def single_line(df: pd.DataFrame, time_col: str, val: str, y_title: str | None = None,
                height: int = 260) -> alt.Chart:
    return (
        alt.Chart(df)
        .mark_line(color=BAR_COLOR, strokeWidth=2, point=alt.OverlayMarkDef(size=64, filled=True))
        .encode(
            x=alt.X(f"{time_col}:T", title=None, axis=alt.Axis(format="%b %d", gridOpacity=0.25)),
            y=alt.Y(f"{val}:Q", title=y_title or val, axis=alt.Axis(gridOpacity=0.25, tickCount=5)),
            tooltip=[alt.Tooltip(c) for c in df.columns],
        )
        .properties(height=height)
        .configure_view(stroke=None)
    )


def weekly_bars(df: pd.DataFrame, time_col: str, val: str, y_title: str, height: int = 260) -> alt.Chart:
    d = df.copy()
    d["week_of"] = d[time_col].dt.strftime("%b %d")
    return (
        alt.Chart(d)
        .mark_bar(color=BAR_COLOR, cornerRadiusEnd=4, width={"band": 0.7})
        .encode(
            x=alt.X("week_of:O", sort=None, title=None, axis=alt.Axis(labelAngle=0, labelOverlap=True)),
            y=alt.Y(f"{val}:Q", title=y_title, axis=alt.Axis(gridOpacity=0.25, tickCount=5)),
            tooltip=[alt.Tooltip("week_of:N", title="Week of"), alt.Tooltip(f"{val}:Q", format=",")],
        )
        .properties(height=height)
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
    return (bars + labels).properties(height=34 * len(df) + 20).configure_view(stroke=None)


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

    if name == "sessions_overview":
        df = pd.DataFrame(resp.get("weekly", []))
        if df.empty:
            return None, None, df
        d = complete_weeks(df, "week", resp.get("date_range", {}).get("start"))
        if d.empty:
            return None, None, df
        return "chart", single_line(d, "week", "cart_add_pct", "% of sessions with a cart add"), df

    if name == "thumbs_down_reasons":
        df = pd.DataFrame(resp.get("reasons", []))
        if df.empty:
            return None, None, df
        return "chart", ranked_bars(df, "reason", "pct", "% of thumbs-downs"), df

    if name == "returning_users_cohort":
        df = pd.DataFrame(resp.get("by_cohort_week", []))
        if df.empty:
            return None, None, df
        d = df.assign(cohort_week=pd.to_datetime(df["cohort_week"])).sort_values("cohort_week")
        return "chart", single_line(d, "cohort_week", "pct_returned", "% returned within window"), df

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


# ---------- dashboard ----------
# No daily pipeline yet, so every number is computed live from a fresh sample
# and saved to .cache/dashboard as JSON (aggregate counts only, no message
# text). Saved results are reused for DASH_CACHE_TTL, across app restarts too,
# so reruns don't repeat the Gemini/BigQuery cost.
DASH_CACHE_TTL = 6 * 60 * 60
CACHE_DIR = ROOT / ".cache" / "dashboard" / f"{PROJECT}.{DATASET}"  # never mix stage and prod results
REPLY_MAX_DAYS = 30  # reply text is large; longer windows would exceed the 10 GB scan cap
RANGES = {"Last 30 days": 30, "Last 90 days": 90, "Since launch": None}


def cached(name: str, fn, spinner: str, **kwargs) -> dict:
    key = name + "".join(f"_{k}={v}" for k, v in sorted(kwargs.items()))
    path = CACHE_DIR / (re.sub(r"[^\w=.-]", "_", key) + ".json")
    try:
        if time.time() - path.stat().st_mtime < DASH_CACHE_TTL:
            return json.loads(path.read_text())
    except (OSError, ValueError):
        pass
    with st.spinner(spinner):
        result = fn(**kwargs)
    if result.get("status") == "SUCCESS":
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, default=str))
    return result


def clear_dashboard_cache():
    shutil.rmtree(CACHE_DIR, ignore_errors=True)


def complete_weeks(df: pd.DataFrame, col: str, start: str | None) -> pd.DataFrame:
    """Drop the partial first and current weeks so they don't read as dips."""
    d = df.copy()
    d[col] = pd.to_datetime(d[col])
    cutoff = pd.Timestamp(date.today()) - pd.Timedelta(days=7)
    keep = d[col] <= cutoff
    if start and start[:1].isdigit():
        keep &= d[col] >= pd.Timestamp(start)
    return d[keep].sort_values(col)


def ok(result: dict) -> bool:
    if result.get("status") == "ERROR":
        st.error(result.get("error_details", "Something went wrong."))
        return False
    return True


def section(title: str, what: str):
    st.markdown(f"##### {title}")
    st.caption(what)


def chart_actions(key: str, df: pd.DataFrame, question: str):
    ask_col, csv_col = st.columns(2)
    ask_col.button("💬 Ask about this", key=f"ask-{key}", type="tertiary",
                   on_click=ask, args=(question,), help=question)
    csv_col.download_button("⬇ Download CSV", df.to_csv(index=False), file_name=f"cooklist_{key}.csv",
                            mime="text/csv", key=f"csv-{key}", type="tertiary", on_click="ignore")


def cart_rate_by_request(result: dict) -> pd.DataFrame:
    """Per request type: % of sessions containing it that also had a cart add."""
    counts: dict = {}
    for seg in result.get("segments", []):
        if seg["segment_type"] != "cart_add":
            continue
        with_cart = seg["segment"] == "with cart add"
        for r in seg["rates"]:
            c = counts.setdefault(r["label"], {"with_cart": 0, "sessions": 0})
            c["sessions"] += r["sessions_with_label"]
            c["with_cart"] += r["sessions_with_label"] if with_cart else 0
    rows = [{"category": label, "sessions": c["sessions"], "cart_add_sessions": c["with_cart"],
             "cart_add_pct": round(100 * c["with_cart"] / c["sessions"], 1)}
            for label, c in counts.items() if c["sessions"]]
    return pd.DataFrame(rows)


def render_dashboard(range_label: str):
    days = RANGES[range_label]
    today = date.today()
    start = (today - timedelta(days=days)).isoformat() if days else DATA_START
    reply_start = max(start, (today - timedelta(days=REPLY_MAX_DAYS)).isoformat())

    # Fast, plain-SQL numbers first.
    so = cached("sessions", sessions_overview, "Counting sessions…", start_date=start)
    ru = cached("returning", returning_users_cohort, "Building returning-user cohorts…")
    fb = cached("feedback_weekly", feedback_by_week, "Counting thumbs up/down…", start_date=start)
    td = cached("thumbs_down", thumbs_down_reasons, "Counting thumbs-down reasons…", start_date=start)

    weeks = pd.DataFrame()
    if so.get("status") == "SUCCESS" and so.get("weekly"):
        weeks = complete_weeks(pd.DataFrame(so["weekly"]), "week", start)

    # ---- headline tiles (the two AI-labeled ones fill in at the end) ----
    tiles = st.columns(5)
    if len(weeks) >= 2:
        last, prev = weeks.iloc[-1], weeks.iloc[-2]
        week_label = f"week of {last['week']:%b %d}"
        tiles[0].metric(
            "Sessions / week", f"{int(last['sessions']):,}",
            delta=f"{(last['sessions'] / prev['sessions'] - 1) * 100:+.1f}% vs prior week",
            help=f"Last complete week ({week_label}). {range_label}: {so['total_sessions']:,} sessions.",
        )
        tiles[1].metric(
            "Cart-add rate", f"{last['cart_add_pct']:.1f}%",
            delta=f"{last['cart_add_pct'] - prev['cart_add_pct']:+.1f} pts vs prior week",
            help=f"% of sessions with at least one item added to cart, {week_label}. "
                 f"{range_label}: {so['cart_add_pct']}%.",
        )
    else:
        tiles[0].metric("Sessions / week", "—")
        tiles[1].metric("Cart-add rate", "—")
    if ru.get("status") == "SUCCESS":
        tiles[2].metric("Return within 30 days", f"{ru['overall_pct_returned']}%",
                        help=f"{ru['definition']}. Based on {ru['overall_cohort_size']:,} new users. "
                             "Not affected by the date range.")
    else:
        tiles[2].metric("Return within 30 days", "—")
    frustration_tile, failed_tile = tiles[3].empty(), tiles[4].empty()
    frustration_tile.metric("Frustration signal", "…")
    failed_tile.metric("Replies that couldn't help", "…")

    # ---- engagement and feedback (plain SQL) ----
    st.divider()
    section("Engagement and feedback", "Complete weeks only; the current partial week is left out.")
    c1, c2 = st.columns(2)
    if ok(so) and not weeks.empty:
        with c1:
            st.markdown("**Sessions per week**")
            st.altair_chart(weekly_bars(weeks, "week", "sessions", "Sessions"), width="stretch")
            chart_actions("sessions", weeks, "How many sessions were there each week, and how many "
                                             "came from new vs. returning users?")
        with c2:
            st.markdown("**Cart-add rate per week**")
            st.altair_chart(single_line(weeks, "week", "cart_add_pct", "% of sessions with a cart add"),
                            width="stretch")
            chart_actions("cart_add_rate", weeks, "What do people ask for in sessions that end without "
                                                  "a cart add, compared with sessions that have one?")
    c3, c4 = st.columns(2)
    with c3:
        st.markdown("**Came back within 30 days** · by the week they first used Cooklist")
        if ok(ru) and ru.get("by_cohort_week"):
            cdf = pd.DataFrame(ru["by_cohort_week"])
            cdf["cohort_week"] = pd.to_datetime(cdf["cohort_week"])
            cdf = cdf.sort_values("cohort_week")
            st.altair_chart(single_line(cdf, "cohort_week", "pct_returned", "% returned within 30 days"),
                            width="stretch")
            st.caption("Only weeks whose 30-day follow-up has fully passed. Not affected by the date range.")
            chart_actions("returning", cdf, "Do users who add to cart in their first session come back "
                                            "within 30 days more often than users who don't?")
    with c4:
        st.markdown("**Thumbs-down rate per week** · % of rated replies")
        if ok(fb) and fb.get("weekly"):
            fdf = complete_weeks(pd.DataFrame(fb["weekly"]), "week", start)
            if not fdf.empty:
                st.altair_chart(single_line(fdf, "week", "thumbs_down_pct", "% of ratings that were thumbs-down"),
                                width="stretch")
                st.caption(f"{int(fdf['ratings'].sum()):,} ratings in these weeks.")
                chart_actions("thumbs_down_rate", fdf, "Has the thumbs-down rate changed week to week, and "
                                                       "which reasons are growing?")

    # ---- what people ask (AI-labeled) ----
    st.divider()
    section("What people ask", "AI-labeled random samples using fixed, versioned categories "
            "(v1, still a draft). A message or session can have more than one category.")
    c5, c6 = st.columns(2)
    with c5:
        st.markdown("**What people ask for** · % of messages")
        slot_requests = st.container()
    with c6:
        st.markdown("**Which requests end in a cart add** · % of sessions with that request")
        slot_cart_by_request = st.container()

    # ---- where it falls short ----
    st.divider()
    section("Where Cooklist falls short", "Frustration and failed replies are AI-labeled signals, checked "
            "against thumbs up/down, not exact counts. Thumbs-down reasons are users' own picks.")
    c7, c8 = st.columns(2)
    with c7:
        st.markdown("**Thumbs-down reasons** · % of thumbs-downs")
        if ok(td) and td.get("reasons"):
            tdf = pd.DataFrame(td["reasons"])
            st.altair_chart(ranked_bars(tdf, "reason", "pct", "% of thumbs-downs"), width="stretch")
            st.caption(f"{td['total_negative_feedback']:,} thumbs-downs, {td['date_range']['start']} to "
                       f"{td['date_range']['end']}.")
            chart_actions("thumbs_down_reasons", tdf, "What were people asking for in sessions that got a "
                                                      "thumbs-down for 'Not helpful or relevant'?")
    with c8:
        st.markdown("**Why Cooklist couldn't help** · % of failed replies")
        slot_cant_do = st.container()
    c9, _ = st.columns(2)
    with c9:
        st.markdown("**Frustration signal, with vs. without a cart add** · % of sessions")
        slot_frustration = st.container()

    # ---- fill the AI-labeled charts last, so everything above shows first ----
    with slot_requests:
        rt = cached("request_types", classify_messages, "Classifying a sample of messages…",
                    taxonomy="request_type", sample_size=1000, start_date=start)
        if ok(rt) and rt.get("groups") and rt["groups"][0]["categories"]:
            rdf = pd.DataFrame(rt["groups"][0]["categories"])
            st.altair_chart(ranked_bars(rdf, "category", "pct", "% of sampled messages"), width="stretch")
            st.caption(f"{rt['sample_size_per_group']:,} messages, {rt['date_range']['start']} to "
                       f"{rt['date_range']['end']}.")
            chart_actions("request_types", rdf, "How do request types change week to week over the "
                                                "last 8 weeks?")

    with slot_cart_by_request:
        rq = cached("cart_by_request", session_signal_rates, "Labeling requests in a sample of sessions…",
                    taxonomy="request_type", sample_sessions=500, start_date=start)
        if ok(rq):
            qdf = cart_rate_by_request(rq)
            if not qdf.empty:
                qdf = qdf[qdf["sessions"] >= 20]
                st.altair_chart(ranked_bars(qdf, "category", "cart_add_pct", "% of those sessions with a cart add"),
                                width="stretch")
                st.caption(f"Sample of {rq['sample_sessions']:,} sessions; request types seen in fewer than "
                           "20 sessions are hidden. Counts sessions that included the request, not only "
                           "the message right before the cart add.")
                chart_actions("cart_by_request", qdf, "Which request types lead to a cart add?")

    with slot_cant_do:
        cd = cached("cant_do", classify_messages, "Classifying replies that couldn't help…",
                    taxonomy="cant_do_reason", sample_size=1000, start_date=reply_start)
        if ok(cd):
            g = cd["groups"][0] if cd.get("groups") else {}
            if g.get("sampled"):
                pct = round(100 * g.get("failed_replies", 0) / g["sampled"], 1)
                failed_tile.metric(
                    "Replies that couldn't help", f"{pct}%",
                    help="% of user requests where Cooklist's next reply couldn't help, redirected, or "
                         f"found nothing. AI-labeled sample of {g['sampled']:,} requests since {reply_start}.")
            if g.get("categories"):
                cdf = pd.DataFrame(g["categories"])
                st.altair_chart(ranked_bars(cdf, "category", "pct", "% of failed replies"), width="stretch")
                st.caption(f"{g.get('failed_replies', 0):,} failed replies out of {g['sampled']:,} sampled "
                           f"requests, {reply_start} to today (replies are capped at {REPLY_MAX_DAYS} days).")
                chart_actions("cant_do", cdf, "How has the share of replies that couldn't help changed week "
                                              "to week over the last 4 weeks?")
            else:
                st.caption("No failed replies found in this sample.")
        else:
            failed_tile.metric("Replies that couldn't help", "—")

    with slot_frustration:
        fr = cached("frustration", session_signal_rates, "Labeling a sample of sessions for sentiment…",
                    taxonomy="user_sentiment", sample_sessions=300, start_date=start)
        if ok(fr):
            rows = [{"segment_type": s["segment_type"], "segment": s["segment"], "sessions": s["sessions"], **r}
                    for s in fr["segments"] for r in s["rates"]]
            fdf = pd.DataFrame(rows)
            overall = fdf[(fdf["segment_type"] == "all") & (fdf["label"] == "frustrated")]
            if not overall.empty:
                frustration_tile.metric(
                    "Frustration signal", f"{overall['pct_of_sessions'].iloc[0]}%",
                    help="% of sessions where at least one user message reads as frustrated. "
                         f"AI-labeled sample of {fr['sample_sessions']:,} sessions.")
            fdf = fdf[(fdf["label"] == "frustrated") & (fdf["segment_type"] == "cart_add")]
            if not fdf.empty:
                st.altair_chart(segment_bars(fdf, "% of sessions with a frustrated message"), width="stretch")
                st.caption(f"Sample of {fr['sample_sessions']:,} sessions, {fr['date_range']['start']} to "
                           f"{fr['date_range']['end']}.")
                chart_actions("frustration", fdf, "Is the frustration signal higher in longer conversations?")
        else:
            frustration_tile.metric("Frustration signal", "—")


# ---------- chat ----------
def ask(example: str):
    st.session_state.pending_prompt = example
    st.session_state.show_chat = True


def run_turn(prompt: str):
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
                    fres = part.function_response
                    resp = dict(fres.response or {})
                    name, t0, sql = pending.pop(fres.id or fres.name, (fres.name, time.time(), ""))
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
            status.update(label=f"✓ Analysis complete in {turn['seconds']:.0f}s",
                          state="complete", expanded=False)
        answer_box.markdown(turn["text"] or "_No answer was returned._")
        render_extras(turn, key=f"h{len(st.session_state.history)}")
    st.session_state.history.append(turn)


def render_chat():
    title, reset = st.columns([3, 2], vertical_alignment="center")
    title.markdown("##### Ask a question")
    reset.button("New conversation", width="stretch", on_click=new_session,
                 disabled=not st.session_state.history)
    box = st.container(height=720, border=True)
    prompt = st.chat_input("Ask about Cooklist conversations…") or st.session_state.pop(
        "pending_prompt", None
    )
    with box:
        if not st.session_state.history and not prompt:
            st.caption("Ask anything about Cooklist conversations. Answers show the steps, "
                       "a chart, the data and the exact SQL. Try one of these:")
            for i, example in enumerate(EXAMPLES):
                st.button(example, key=f"example-{i}", width="stretch", on_click=ask, args=(example,))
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
        if prompt:
            run_turn(prompt)


# ---------- page ----------
if "session_id" not in st.session_state:
    new_session()
st.session_state.setdefault("show_chat", True)

head, range_col, chat_toggle, refresh = st.columns([4, 2, 1, 1], vertical_alignment="center")
range_label = range_col.segmented_control(
    "Date range", list(RANGES), default="Last 90 days", key="range", label_visibility="collapsed"
) or "Last 90 days"
with head:
    st.title("Cooklist Insights")
    st.caption(f"`{PROJECT}.{DATASET}` · {range_label.lower()} · as of {date.today():%b %d, %Y} · "
               "automated account excluded · computed live from samples, saved for "
               f"{DASH_CACHE_TTL // 3600}h (no daily pipeline yet)")
chat_toggle.toggle("Chat panel", key="show_chat")
refresh.button("🔄 Refresh data", width="stretch", on_click=clear_dashboard_cache,
               help="Recompute every number now. The AI-labeled charts take about a minute.")

if st.session_state.show_chat:
    dash_col, chat_col = st.columns([3, 2], gap="large")
    with dash_col:
        render_dashboard(range_label)
    with chat_col:
        render_chat()
else:
    render_dashboard(range_label)
