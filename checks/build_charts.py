"""Draws the four baseline charts for the knowledge-transfer page from the saved insight results.

    .venv/bin/python checks/build_charts.py
    .venv/bin/python checks/build_charts.py --results outputs/insight_results_2026-12-15.json --out docs/charts

Reads only the aggregate counts saved by the insight queries (no message text, no session or user IDs) and writes
four PNG files. Every number on a chart comes from that results file, so the charts match the tables on the page.
Needs matplotlib (installed in .venv only; the project has no dependency file).

Design follows the dataviz skill: ranked horizontal bars in one hue, bars at most 24 px thick with a 4 px rounded data end
and a square baseline end, value at the bar tip, a 2 px line with a surface-ringed end dot, direct labels (the orange and
aqua line colors are below 3:1 contrast on white, so labels are required), text in text colors and never the data color.
"""

import argparse
import json
from datetime import date
from math import sqrt
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import PathPatch  # noqa: E402
from matplotlib.path import Path as MPath  # noqa: E402
from matplotlib.transforms import IdentityTransform  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

# Light-mode tokens (palette.md). Series 1-3 validated together by validate_palette.py.
SURFACE = "#ffffff"
TEXT = "#191919"
TEXT_2 = "#666666"
GRID = "#e6e6e6"
BLUE, ORANGE, AQUA = "#257de0", "#f47230", "#00b894"

DPI = 200
PX = DPI / 100  # device pixels per CSS pixel (figures are laid out at 100 dpi, saved at 200)

REQUEST_NAMES = {
    "product_lookup": "Product lookup", "add_items_or_list": "Add items or list",
    "recipe_or_meal_ideas": "Recipes and meal ideas", "deals_and_rewards": "Deals and rewards",
    "customer_service": "Customer service", "cart_and_orders": "Cart and orders", "other": "Other",
    "pharmacy_and_health": "Pharmacy and health", "greeting_or_chitchat": "Greeting or chitchat",
}
FAIL_NAMES = {
    "account_or_order_action": "Account or order action", "unsupported_feature": "Unsupported feature",
    "deals_and_pricing_info": "Deals and pricing", "product_not_found": "Product not found",
    "non_food_service": "Non-food service", "other": "Other", "unsupported_input": "Unsupported input",
}


def margin(p: float, n: int) -> float:
    """95% margin of error in percentage points for a share p (0-1) from n random items."""
    return 1.96 * sqrt(p * (1 - p) / n) * 100


def new_figure(width_in: float, height_in: float):
    fig = plt.figure(figsize=(width_in, height_in), dpi=DPI, facecolor=SURFACE)
    return fig


def header(fig, title: str, subtitle: str, width_in: float, height_in: float):
    fig.text(0.3 / width_in, 1 - 0.30 / height_in, title, fontsize=12, fontweight="semibold", color=TEXT, va="center")
    fig.text(0.3 / width_in, 1 - 0.56 / height_in, subtitle, fontsize=8.5, color=TEXT_2, va="center")


def footer(fig, note: str, width_in: float, height_in: float):
    fig.text(0.3 / width_in, 0.28 / height_in, note, fontsize=7.5, color=TEXT_2, va="center", wrap=True)


def ranked_bars(path: Path, title: str, subtitle: str, note: str, items: list[tuple[str, float, float | None]]):
    """items: (label, percent, margin in points or None), already sorted largest first."""
    n = len(items)
    pitch_in, bar_in = 0.40, 0.20  # a 40 px row with a 20 px bar (spec: at most 24 px thick)
    width_in, left_in, right_in = 8.0, 2.45, 0.85
    top_in, bottom_in = 0.85, 0.60
    height_in = top_in + n * pitch_in + bottom_in
    fig = new_figure(width_in, height_in)
    ax = fig.add_axes([left_in / width_in, bottom_in / height_in, (width_in - left_in - right_in) / width_in,
                       n * pitch_in / height_in])
    xmax = max(p + (m or 0) for _, p, m in items) * 1.02
    ax.set_xlim(0, xmax)
    ax.set_ylim(n, 0)  # first item on top
    for side in ("top", "right", "bottom"):
        ax.spines[side].set_visible(False)
    ax.spines["left"].set_color(GRID)
    ax.spines["left"].set_linewidth(1)
    ax.set_xticks([])
    ax.set_yticks([i + 0.5 for i in range(n)])
    ax.set_yticklabels([label for label, _, _ in items], fontsize=9, color=TEXT)
    ax.tick_params(axis="y", length=0, pad=8)
    ax.set_facecolor(SURFACE)

    r = 4 * PX  # 4 CSS px rounded data end
    half_h_px = bar_in / 2 * DPI
    for i, (_, pct, m) in enumerate(items):
        x0, yc = ax.transData.transform((0, i + 0.5))
        x1 = ax.transData.transform((pct, i + 0.5))[0]
        y0, y1 = yc - half_h_px, yc + half_h_px
        rr = min(r, max(x1 - x0, 0.1))
        verts = [(x0, y0), (x1 - rr, y0), (x1, y0), (x1, y0 + rr), (x1, y1 - rr), (x1, y1), (x1 - rr, y1), (x0, y1),
                 (x0, y0)]
        codes = [MPath.MOVETO, MPath.LINETO, MPath.CURVE3, MPath.CURVE3, MPath.LINETO, MPath.CURVE3, MPath.CURVE3,
                 MPath.LINETO, MPath.CLOSEPOLY]
        fig.add_artist(PathPatch(MPath(verts, codes), facecolor=BLUE, edgecolor="none", transform=IdentityTransform(),
                                 zorder=3))
        tip = pct
        if m:  # margin whisker, thin, in the text color
            lo, hi = max(pct - m, 0), pct + m
            ax.plot([lo, hi], [i + 0.5, i + 0.5], color=TEXT, linewidth=1.0, solid_capstyle="butt", zorder=4)
            for xe in (lo, hi):
                ax.plot([xe, xe], [i + 0.5 - 0.11, i + 0.5 + 0.11], color=TEXT, linewidth=1.0, zorder=4)
            tip = hi
        ax.annotate(f"{pct:.1f}%", xy=(tip, i + 0.5), xytext=(6 * 0.72, 0), textcoords="offset points",
                    va="center", ha="left", fontsize=9, color=TEXT, fontweight="semibold")
    header(fig, title, subtitle, width_in, height_in)
    footer(fig, note, width_in, height_in)
    fig.savefig(path, dpi=DPI, facecolor=SURFACE)  # no tight bbox: the bars are drawn in pixel coordinates
    plt.close(fig)


def weekly_lines(path: Path, title: str, subtitle: str, note: str, weeks: list[str], series: list[tuple[str, list[float], str]]):
    width_in, height_in = 8.0, 4.1
    left_in, right_in, top_in, bottom_in = 0.7, 2.1, 0.85, 0.95
    fig = new_figure(width_in, height_in)
    ax = fig.add_axes([left_in / width_in, bottom_in / height_in, (width_in - left_in - right_in) / width_in,
                       (height_in - top_in - bottom_in) / height_in])
    xs = list(range(len(weeks)))
    ax.set_xlim(-0.3, len(weeks) - 0.7)
    ax.set_ylim(0, 35)
    ax.set_facecolor(SURFACE)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.set_yticks([0, 10, 20, 30])
    ax.set_yticklabels(["0%", "10%", "20%", "30%"], fontsize=8.5, color=TEXT_2)
    ax.yaxis.grid(True, color=GRID, linewidth=1, linestyle="-")
    ax.set_axisbelow(True)
    ax.tick_params(axis="y", length=0)
    labels = [date.fromisoformat(w).strftime("%b %-d") for w in weeks]
    ax.set_xticks(xs)
    ax.set_xticklabels([l if i % 2 == 0 else "" for i, l in enumerate(labels)], fontsize=8.5, color=TEXT_2)
    ax.tick_params(axis="x", length=3, color=GRID)
    for name, ys, color in series:
        ax.plot(xs, ys, color=color, linewidth=2, solid_capstyle="round", solid_joinstyle="round", zorder=3)
        ax.plot([xs[-1]], [ys[-1]], marker="o", markersize=6.5, markerfacecolor=color, markeredgecolor=SURFACE,
                markeredgewidth=1.4, zorder=4)
        ax.annotate(f"{name}  {ys[-1]:.1f}%", xy=(xs[-1], ys[-1]), xytext=(9, 0), textcoords="offset points",
                    va="center", ha="left", fontsize=9, color=TEXT, annotation_clip=False)
    ax.set_xlabel("Week starting (Monday)", fontsize=8.5, color=TEXT_2, labelpad=6)
    header(fig, title, subtitle, width_in, height_in)
    footer(fig, note, width_in, height_in)
    fig.savefig(path, dpi=DPI, facecolor=SURFACE)
    plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default=str(ROOT / "outputs" / "insight_results_2026-12-15.json"))
    ap.add_argument("--out", default=str(ROOT / "docs" / "charts"))
    args = ap.parse_args()
    d = json.loads(Path(args.results).read_text())
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    # 1. Top request types (sample of 2,000 messages; a message can carry several labels).
    q1 = [r for r in d["q1"]["rows"] if r["category"]]
    n1 = q1[0]["sampled"]
    items = sorted(((REQUEST_NAMES[r["category"]], 100 * r["messages"] / n1, margin(r["messages"] / n1, n1)) for r in q1),
                   key=lambda t: -t[1])
    ranked_bars(out / "chart_1_top_requests.png", "What people ask for",
                f"Share of {n1:,} sampled user messages, last 90 days",
                "A message can have several labels, so the bars do not add to 100%. Whiskers show the 95% margin of error. "
                "Source: insight query Q1, 2026-12-15.", items)

    # 2. Weekly request mix: three request types over the 13 weekly samples.
    by_week: dict[str, dict[str, float]] = {}
    for r in d["q2"]["rows"]:
        if r["category"]:
            by_week.setdefault(r["week"][:10], {})[r["category"]] = 100 * r["messages"] / r["sampled"]
    weeks = sorted(by_week)
    series = [("Product lookup", [by_week[w].get("product_lookup", 0) for w in weeks], BLUE),
              ("Add items or list", [by_week[w].get("add_items_or_list", 0) for w in weeks], ORANGE),
              ("Recipes and meal ideas", [by_week[w].get("recipe_or_meal_ideas", 0) for w in weeks], AQUA)]
    weekly_lines(out / "chart_2_weekly_request_mix.png", "How requests change week to week",
                 f"Share of user messages, {len(weeks)} weekly samples of 1,000 messages each",
                 f"Each week is a sample, with a margin of about 2 to 3 points, so single weeks are rough. The week of "
                 f"{date.fromisoformat(weeks[0]).strftime('%b %-d')} covers only Sep 16 to 20, the start of the 90-day window. "
                 "Source: insight query Q2, 2026-12-15.", weeks, series)

    # 3. Thumbs-down reasons (full count).
    q4 = d["q4"]["rows"]
    total = sum(r["n"] for r in q4)
    shown = [r for r in q4 if r["reason"] != "test"]
    items = sorted(((r["reason"], 100 * r["n"] / total, None) for r in shown), key=lambda t: -t[1])
    ranked_bars(out / "chart_3_thumbs_down_reasons.png", "Why users gave a thumbs-down",
                f"Share of {total:,} thumbs-downs, last 90 days (full count)",
                f"A full count, so no sampling error. {total - sum(r['n'] for r in shown)} entries labeled \"test\" are not shown. "
                "Source: insight query Q4, 2026-12-15.", items)

    # 4. Why Cooklist could not help (sample; only the failed replies are labeled).
    q5 = [r for r in d["q5"]["rows"] if r["category"]]
    base = q5[0]["labeled_base"]
    items = sorted(((FAIL_NAMES[r["category"]], 100 * r["messages"] / base, margin(r["messages"] / base, base))
                    for r in q5), key=lambda t: -t[1])
    ranked_bars(out / "chart_4_why_cooklist_could_not_help.png", "Why Cooklist could not help",
                f"Share of {base} failed replies in a sample of 2,000 requests, last 30 days",
                "Rough: only 196 failures, so the margin is about 7 points on the top reason and the ranking is uncertain.\n"
                "Whiskers show the 95% margin of error. Source: insight query Q5, 2026-12-15.", items)
    print("Wrote", *sorted(p.name for p in out.glob("chart_*.png")), "to", out)


if __name__ == "__main__":
    main()
