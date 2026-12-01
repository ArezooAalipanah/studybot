from __future__ import annotations

import datetime as dt
import io
from collections import Counter
from typing import Any

from db import Database
from modules.finance import finance_summary_data
from modules.french import french_status_data
from modules.goals import weight_trend_data
from modules.projects import habits_state
from modules.rewards import savings_goals_data, xp_summary

BG = "#0F172A"
CARD = "#1E293B"
TEXT = "#F8FAFC"
MUTED = "#94A3B8"
ACCENTS = ["#38BDF8", "#A78BFA", "#34D399", "#FBBF24", "#FB7185", "#60A5FA"]


def _mpl():
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        return plt
    except ImportError:
        return None


def _fig_to_png(plt: Any, fig: Any) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=160, bbox_inches="tight", facecolor=BG)
    plt.close(fig)
    return buf.getvalue()


def _style_ax(ax: Any) -> None:
    ax.set_facecolor(CARD)
    ax.tick_params(colors=TEXT, labelsize=10)
    for spine in ax.spines.values():
        spine.set_color("#334155")


def render_xp_chart(db: Database) -> tuple[bytes | None, str]:
    summary = xp_summary(db)
    areas = summary["areas"]
    overall = summary["overall"]
    caption = (
        f"⭐ Life XP Dashboard — Overall Lv.{overall['level']} ({overall['total_xp']} XP) | "
        f"Spendable: {summary['spendable_xp']} XP | Today: +{summary['today_xp']} XP | "
        f"❄️ Freezes: {summary['streak_freezes']}"
    )
    plt = _mpl()
    if plt is None:
        return None, caption + "\n(Install matplotlib to enable PNG charts: pip install matplotlib)"
    if not areas:
        return None, caption + "\nNo XP logged yet — finish a task, habit, or skipped spend to light this up!"

    labels = list(areas.keys())
    values = [areas[a]["total_xp"] for a in labels]
    levels = [areas[a]["level"] for a in labels]

    fig, ax = plt.subplots(figsize=(7.5, max(3.2, 0.75 * len(labels) + 1.4)), facecolor=BG)
    _style_ax(ax)
    colors = [ACCENTS[i % len(ACCENTS)] for i in range(len(labels))]
    y = list(range(len(labels)))
    bars = ax.barh(y, values, color=colors, height=0.58, edgecolor="none")
    ax.set_yticks(y)
    ax.set_yticklabels([f"{lbl}  (Lv.{lvl})" for lbl, lvl in zip(labels, levels)], color=TEXT, fontweight="bold")
    ax.invert_yaxis()
    ax.set_xlabel("Total Area XP", color=MUTED, fontsize=10)
    ax.set_title(
        f"Remy Life Balance  •  Lv.{overall['level']}  •  {summary['spendable_xp']} XP Spendable",
        color=TEXT,
        fontsize=12,
        fontweight="bold",
        pad=12,
    )
    max_v = max(values) if values else 1
    ax.set_xlim(0, max_v * 1.25)
    for bar, val in zip(bars, values):
        ax.text(val + max_v * 0.03, bar.get_y() + bar.get_height() / 2, f"{val} XP", va="center", color=TEXT, fontsize=10)
    return _fig_to_png(plt, fig), caption


def render_savings_chart(db: Database) -> tuple[bytes | None, str]:
    goals = savings_goals_data(db)
    if not goals:
        return None, "💰 Savings Goals — No active goals yet. Tell Remy a target in #Finance!"
    lines = ["💰 Savings Goals Progress:"]
    for g in goals:
        lines.append(
            f"• {g['name']}: {g['currency']} {g['current']:,.2f} / {g['target']:,.2f} "
            f"({g['pct']}% — {g['currency']} {g['remaining']:,.2f} left; "
            f"{g['currency']} {g['saved_via_skipped_spends']:,.2f} from skipped spends)"
        )
    caption = "\n".join(lines)
    plt = _mpl()
    if plt is None:
        return None, caption

    fig, ax = plt.subplots(figsize=(7.8, max(3.0, 0.9 * len(goals) + 1.4)), facecolor=BG)
    _style_ax(ax)
    y = list(range(len(goals)))
    pcts_total = [g["pct"] for g in goals]
    pcts_skip = [
        min(g["pct"], round((g["saved_via_skipped_spends"] / g["target"]) * 100.0, 1)) if g["target"] > 0 else 0.0
        for g in goals
    ]
    pcts_base = [max(0.0, tot - sk) for tot, sk in zip(pcts_total, pcts_skip)]

    ax.barh(y, [100] * len(goals), color="#334155", height=0.55)
    ax.barh(y, pcts_base, color="#34D399", height=0.55, label="Regular Savings")
    ax.barh(y, pcts_skip, left=pcts_base, color="#FBBF24", height=0.55, label="Skipped Spends")
    ax.set_yticks(y)
    ax.set_yticklabels([g["name"] for g in goals], color=TEXT, fontweight="bold")
    ax.invert_yaxis()
    ax.set_xlim(0, 118)
    ax.set_xlabel("% of Goal Reached", color=MUTED, fontsize=10)
    ax.set_title("Savings Goals & Skipped-Spend Boosts", color=TEXT, fontsize=12, fontweight="bold", pad=12)
    for idx, g in enumerate(goals):
        ax.text(
            min(102, g["pct"] + 2),
            idx,
            f"{g['pct']}% ({g['currency']} {g['remaining']:,.0f} left)",
            va="center",
            color=TEXT,
            fontsize=9.5,
        )
    ax.legend(facecolor=CARD, edgecolor="#334155", labelcolor=TEXT, loc="lower right", fontsize=9)
    return _fig_to_png(plt, fig), caption


def render_habits_chart(db: Database, days: int = 14) -> tuple[bytes | None, str]:
    habits = habits_state(db)
    if not habits:
        return None, "🔥 Habits — No active habits tracked yet."
    caption = "🔥 14-Day Habit Grid:\n" + "\n".join(
        f"• {h['name']}: {h['streak']}d streak {'✅' if h['done_today'] else ('❄️' if h['frozen_today'] else '⬜')}"
        for h in habits
    )
    plt = _mpl()
    if plt is None:
        return None, caption

    today = db.today()
    day_list = [(today - dt.timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
    grid: list[list[int]] = []
    for h in habits:
        hid = h["id"]
        done = {r[0] for r in db.execute("SELECT day FROM habit_log WHERE habit_id=?", (hid,))}
        frozen = {r[0] for r in db.execute("SELECT day FROM habit_freezes WHERE habit_id=?", (hid,))}
        row_vals = [2 if d in done else (1 if d in frozen else 0) for d in day_list]
        grid.append(row_vals)

    from matplotlib.colors import ListedColormap

    cmap = ListedColormap(["#1E293B", "#38BDF8", "#34D399"])  # missed, frozen, done
    fig, ax = plt.subplots(figsize=(8.2, max(2.8, 0.65 * len(habits) + 1.4)), facecolor=BG)
    ax.set_facecolor(BG)
    ax.imshow(grid, cmap=cmap, vmin=0, vmax=2, aspect="auto")
    ax.set_xticks(range(days))
    ax.set_xticklabels([d[5:] for d in day_list], color=MUTED, fontsize=8, rotation=45, ha="right")
    ax.set_yticks(range(len(habits)))
    ax.set_yticklabels([f"{h['name']} ({h['streak']}d)" for h in habits], color=TEXT, fontweight="bold")
    ax.set_title("14-Day Habit Consistency  (Green=Done, Blue=Freeze)", color=TEXT, fontsize=11.5, fontweight="bold", pad=10)
    for r in range(len(habits)):
        ax.axhline(r - 0.5, color=BG, linewidth=2)
    for c in range(days):
        ax.axvline(c - 0.5, color=BG, linewidth=2)
    for spine in ax.spines.values():
        spine.set_visible(False)
    return _fig_to_png(plt, fig), caption


def render_energy_chart(db: Database, days: int = 14) -> tuple[bytes | None, str]:
    since = (db.today() - dt.timedelta(days=days - 1)).isoformat()
    completed = db.execute(
        "SELECT completed_at FROM todos WHERE done=1 AND completed_at >= ?", (since,)
    ).fetchall()
    energy_rows = db.execute(
        "SELECT day, energy FROM energy_log WHERE day >= ? ORDER BY id ASC", (since,)
    ).fetchall()
    if not completed and not energy_rows:
        return None, "⚡ Rhythm & Energy — Log a few tasks or energy check-ins to unlock your productivity curve!"
    caption = f"⚡ Your 14-Day Rhythm ({len(completed)} tasks completed, {len(energy_rows)} energy check-ins)"
    plt = _mpl()
    if plt is None:
        return None, caption

    hours = Counter(int(r[0][11:13]) for r in completed if r[0] and len(r[0]) >= 13)
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(7.6, 5.4), facecolor=BG)
    fig.subplots_adjust(hspace=0.45)

    _style_ax(ax1)
    xs = list(range(6, 24))
    ys = [hours.get(h, 0) for h in xs]
    ax1.bar(xs, ys, color="#38BDF8", width=0.72)
    ax1.set_xticks(range(6, 24, 2))
    ax1.set_xticklabels([f"{h:02d}:00" for h in range(6, 24, 2)], color=MUTED, fontsize=8.5)
    ax1.set_ylabel("Tasks Done", color=MUTED, fontsize=9.5)
    ax1.set_title("Peak Completion Hours (Last 14 Days)", color=TEXT, fontsize=11, fontweight="bold")

    _style_ax(ax2)
    by_day: dict[str, list[int]] = {}
    for d, e in energy_rows:
        by_day.setdefault(d, []).append(e)
    days_sorted = sorted(by_day.keys())
    if days_sorted:
        avgs = [sum(by_day[d]) / len(by_day[d]) for d in days_sorted]
        ax2.plot(range(len(days_sorted)), avgs, color="#A78BFA", marker="o", linewidth=2.2)
        ax2.set_xticks(range(len(days_sorted)))
        ax2.set_xticklabels([d[5:] for d in days_sorted], color=MUTED, fontsize=8.5, rotation=35, ha="right")
        ax2.set_ylim(0.5, 5.5)
    else:
        ax2.text(0.5, 0.5, "Tap ⚡ Energy check-ins to chart your energy curve", ha="center", va="center", color=MUTED, transform=ax2.transAxes)
    ax2.set_ylabel("Energy (1-5)", color=MUTED, fontsize=9.5)
    ax2.set_title("Daily Average Energy", color=TEXT, fontsize=11, fontweight="bold")

    return _fig_to_png(plt, fig), caption


def render_finance_chart(db: Database) -> tuple[bytes | None, str]:
    fs = finance_summary_data(db)
    if not fs["budgets"] and not fs["spent_by_category"]:
        return None, f"💳 Finance ({fs['month']}) — No expenses or budgets logged yet."

    lines = [
        f"💳 Monthly Finance ({fs['month']}): Income ${fs['income']:,.2f} | Spent ${fs['expenses']:,.2f} | "
        f"Skipped-Spend Wins +${fs['skipped_spends_this_month']:,.2f}"
    ]
    if fs["safe_to_spend_per_day"] is not None:
        lines.append(
            f"Safe to spend: ${fs['safe_to_spend_per_day']:,.2f}/day "
            f"(${fs['safe_to_spend_remaining']:,.2f} across {fs['days_left_in_month']}d left)"
        )
    for b in fs["budgets"]:
        flag = "🔴" if b["remaining"] < 0 else "🟢"
        lines.append(f"  {flag} {b['category']}: ${b['spent']:,.0f} / ${b['limit']:,.0f} ({b['pct_used']}%)")
    caption = "\n".join(lines)

    plt = _mpl()
    if plt is None:
        return None, caption

    if fs["budgets"]:
        labels = [b["category"] for b in fs["budgets"]]
        spent_vals = [b["spent"] for b in fs["budgets"]]
        lim_vals = [b["limit"] for b in fs["budgets"]]
        colors = ["#FB7185" if s > l else "#34D399" for s, l in zip(spent_vals, lim_vals)]
    else:
        labels = list(fs["spent_by_category"].keys())
        spent_vals = list(fs["spent_by_category"].values())
        lim_vals = [0.0] * len(labels)
        colors = [ACCENTS[i % len(ACCENTS)] for i in range(len(labels))]

    fig, ax = plt.subplots(figsize=(7.8, max(3.0, 0.75 * len(labels) + 1.5)), facecolor=BG)
    _style_ax(ax)
    y = list(range(len(labels)))
    if any(lim_vals):
        ax.barh(y, lim_vals, color="#334155", height=0.58, label="Budget Limit")
    ax.barh(y, spent_vals, color=colors, height=0.42, label="Spent")
    ax.set_yticks(y)
    ax.set_yticklabels(labels, color=TEXT, fontweight="bold")
    ax.invert_yaxis()
    max_v = max(spent_vals + lim_vals) if (spent_vals or lim_vals) else 1
    ax.set_xlim(0, max_v * 1.28)
    ax.set_xlabel("Amount ($)", color=MUTED, fontsize=10)
    ax.set_title(f"Monthly Spending vs. Budgets ({fs['month']})", color=TEXT, fontsize=12, fontweight="bold", pad=12)
    for idx, (s, l) in enumerate(zip(spent_vals, lim_vals)):
        lbl = f"${s:,.0f} / ${l:,.0f}" if l > 0 else f"${s:,.0f}"
        ax.text(max(s, l) + max_v * 0.03, idx, lbl, va="center", color=TEXT, fontsize=9.5)
    return _fig_to_png(plt, fig), caption


def render_weight_chart(db: Database, days: int = 30) -> tuple[bytes | None, str]:
    wt = weight_trend_data(db, days)
    if not wt.get("count"):
        return None, "⚖️ Weight Trend — Log a weigh-in in #Food & Health or DM to chart your rolling trend!"
    latest = wt["latest"]
    goal = wt.get("weight_goal")
    goal_bit = f" | Goal: {goal['target']} {wt['unit']} ({goal['remaining']} {wt['unit']} left)" if goal else ""
    caption = (
        f"⚖️ Weight Trend ({days}d): Latest {latest['weight']} {wt['unit']} | "
        f"7-entry avg: {wt['rolling_7_entry_avg']} {wt['unit']} | Change: {wt['change_over_window']:+.1f} {wt['unit']}{goal_bit}"
    )
    plt = _mpl()
    if plt is None:
        return None, caption

    entries = wt["entries"]
    xs = list(range(len(entries)))
    ys = [e["weight"] for e in entries]
    avgs = [sum(ys[max(0, i - 6) : i + 1]) / len(ys[max(0, i - 6) : i + 1]) for i in range(len(ys))]

    fig, ax = plt.subplots(figsize=(7.6, 3.8), facecolor=BG)
    _style_ax(ax)
    ax.scatter(xs, ys, color="#94A3B8", s=26, alpha=0.75, label="Daily Weigh-in")
    ax.plot(xs, avgs, color="#34D399", linewidth=2.5, label="7-Entry Rolling Avg")
    if goal:
        ax.axhline(goal["target"], color="#FBBF24", linestyle="--", linewidth=1.6, label=f"Target ({goal['target']} {wt['unit']})")
    step = max(1, len(entries) // 7)
    ax.set_xticks(xs[::step])
    ax.set_xticklabels([entries[i]["day"][5:] for i in xs[::step]], color=MUTED, fontsize=8.5, rotation=30, ha="right")
    ax.set_ylabel(f"Weight ({wt['unit']})", color=MUTED, fontsize=10)
    ax.set_title("Weight Trend & Rolling Average", color=TEXT, fontsize=12, fontweight="bold", pad=10)
    ax.legend(facecolor=CARD, edgecolor="#334155", labelcolor=TEXT, fontsize=9)
    return _fig_to_png(plt, fig), caption


def render_french_chart(db: Database) -> tuple[bytes | None, str]:
    fr = french_status_data(db)
    caption = (
        f"🇫🇷 French TCF B2 ({fr['current_level']} → B2) | Streak: {fr['practice_streak_days']}d | "
        f"7d: {fr['minutes_last_7d']} min ({fr['core_tcf_7d']}) | Next focus: {fr['recommended_pillar_today']} | "
        f"Vocab due: {fr['vocab_due_today']}"
    )
    plt = _mpl()
    if plt is None:
        return None, caption

    pillars = ["CO", "CE", "EE", "EO"]
    labels = ["CO\n(Listening)", "CE\n(Reading)", "EE\n(Writing)", "EO\n(Speaking)"]
    vals = [fr["core_tcf_7d"].get(p, 0) for p in pillars]

    fig, ax = plt.subplots(figsize=(7.4, 3.6), facecolor=BG)
    _style_ax(ax)
    colors = ["#38BDF8", "#A78BFA", "#FBBF24", "#34D399"]
    bars = ax.bar(range(4), vals, color=colors, width=0.55)
    ax.set_xticks(range(4))
    ax.set_xticklabels(labels, color=TEXT, fontsize=9.5, fontweight="bold")
    ax.set_ylabel("Minutes (Last 7 Days)", color=MUTED, fontsize=10)
    ax.set_title(
        f"French TCF B2 Balance  •  {fr['current_level']}  •  {fr['practice_streak_days']}d Streak",
        color=TEXT,
        fontsize=11.5,
        fontweight="bold",
        pad=10,
    )
    max_v = max(vals) if max(vals) > 0 else 30
    ax.set_ylim(0, max_v * 1.25)
    for bar, v in zip(bars, vals):
        ax.text(bar.get_x() + bar.get_width() / 2, v + max_v * 0.04, f"{v}m", ha="center", color=TEXT, fontsize=10)
    return _fig_to_png(plt, fig), caption


def generate_charts(db: Database, kind: str = "all") -> list[tuple[bytes | None, str]]:
    if kind == "xp":
        return [render_xp_chart(db)]
    if kind == "savings":
        return [render_savings_chart(db)]
    if kind == "finance":
        return [render_finance_chart(db)]
    if kind == "weight":
        return [render_weight_chart(db)]
    if kind == "french":
        return [render_french_chart(db)]
    if kind == "habits":
        return [render_habits_chart(db)]
    if kind == "energy":
        return [render_energy_chart(db)]
    # "all": include charts that have data (always include XP)
    out = [render_xp_chart(db)]
    if savings_goals_data(db):
        out.append(render_savings_chart(db))
    fs = finance_summary_data(db)
    if fs["budgets"] or fs["spent_by_category"]:
        out.append(render_finance_chart(db))
    if weight_trend_data(db, 30).get("count"):
        out.append(render_weight_chart(db))
    if french_status_data(db)["minutes_last_30d"] > 0:
        out.append(render_french_chart(db))
    if habits_state(db):
        out.append(render_habits_chart(db))
    out.append(render_energy_chart(db))
    return out
