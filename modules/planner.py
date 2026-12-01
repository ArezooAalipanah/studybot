from __future__ import annotations

import datetime as dt
import json
from typing import Any

import httpx

from config import Config
from db import Database
from modules.common import B, I, INTS, S, STRS, ToolContext, obj, tool_def
from modules.dayplan import replace_step
from modules.learning import behavioral_insights, latest_energy_today
from modules.projects import habits_state, projects_rows, study_totals
from modules.rewards import award_xp, savings_goals_data, xp_summary


def areas(db: Database) -> list[str]:
    return db.get_json_state("areas", [])


def is_rescue_mode_today(db: Database) -> bool:
    return db.get_state("rescue_mode_day") == db.today().isoformat()


def rollover_overdue_todos(db: Database) -> int:
    """Increment rollover_count once per day for open tasks whose due date has passed."""
    t = db.today().isoformat()
    rows = db.execute(
        "SELECT id, due, last_rolled FROM todos WHERE done=0 AND due != '' AND substr(due, 1, 10) < ?",
        (t,),
    ).fetchall()
    bumped = 0
    for tid, _, last_rolled in rows:
        if last_rolled != t:
            db.execute(
                "UPDATE todos SET rollover_count = COALESCE(rollover_count, 0) + 1, last_rolled=? WHERE id=?",
                (t, tid),
            )
            bumped += 1
    if bumped:
        db.commit()
    return bumped


def open_items(db: Database, include_future: bool = False) -> list[tuple[Any, ...]]:
    """Open todos: (id, text, due, priority, area, project, rollover_count, effort_min, is_mit)."""
    t = db.today().isoformat()
    rows = db.execute(
        "SELECT id, text, due, priority, area, project, COALESCE(rollover_count, 0), "
        "COALESCE(effort_min, 0), COALESCE(is_mit, 0) FROM todos WHERE done=0"
    ).fetchall()
    rows = [r for r in rows if include_future or not r[2] or r[2][:10] <= t]
    rank = lambda r: (
        0 if r[8] else 1,  # MITs first
        0 if r[2] and r[2][:10] < t else 1 if r[2] and r[2][:10] == t else 2,
        r[3],
        r[2] or "",
    )
    return sorted(rows, key=rank)


def render_list(db: Database, rows: list[tuple[Any, ...]], compact: bool = True) -> str:
    if not rows:
        return "Nothing open right now. 🎉"
    today_d = db.today()
    t = today_d.isoformat()
    stale_cutoff = (today_d - dt.timedelta(days=14)).isoformat()

    def is_stale(r: tuple[Any, ...]) -> bool:
        return bool(r[2] and r[2][:10] < stale_cutoff and not r[8])

    stale_rows = [r for r in rows if is_stale(r)] if compact else []
    active_rows = [r for r in rows if r not in stale_rows]

    mits = [r for r in active_rows if r[8]]
    rest = [r for r in active_rows if not r[8]]
    lines: list[str] = []

    def fmt(r: tuple[Any, ...]) -> str:
        i, text, due, pri, _, proj, roll, eff, is_mit = r
        bits: list[str] = []
        if due and due[:10] < t:
            bits.append(f"overdue x{roll}" if roll >= 2 else "overdue")
        if due and len(due) > 10:
            bits.append(due[11:16])
        if eff:
            bits.append(f"~{eff}m")
        prefix = "⭐ " if is_mit else ("❗" if pri == 1 else "")
        return (
            f"  {i}. {prefix}{text}"
            + (f" [{proj}]" if proj else "")
            + (f" ({', '.join(bits)})" if bits else "")
        )

    if mits:
        lines.append("**🎯 TODAY'S FOCUS**")
        for r in mits[:3]:
            lines.append(fmt(r))

    if compact:
        # Show at most 5 extra active non-MIT items so DM never feels overwhelming
        shown_rest = rest[:5]
        hidden_rest = len(rest) - len(shown_rest)
        if shown_rest:
            lines.append("\n**📋 NEXT UP**")
            for r in shown_rest:
                lines.append(fmt(r))
        extra = hidden_rest + len(stale_rows)
        if extra > 0:
            lines.append(
                f"\n📦 *+{extra} older/backlog item(s) tucked away so this stays calm — say 'show all' or 'clean backlog' anytime.*"
            )
    else:
        groups: dict[str, list[tuple[Any, ...]]] = {}
        for r in rest:
            groups.setdefault(r[4] or "Other", []).append(r)
        for area, rs in groups.items():
            lines.append(f"\n**{area.upper()}**")
            for r in rs:
                lines.append(fmt(r))
    return "\n".join(lines).strip()


async def fetch_calendar(cfg: Config, days: int = 1) -> str:
    import icalendar
    import recurring_ical_events

    if not cfg.ics_url:
        return "Calendar not configured (CALENDAR_ICS_URL missing)."
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(cfg.ics_url)
        resp.raise_for_status()
    cal = icalendar.Calendar.from_ical(resp.content)
    start = dt.datetime.now(cfg.tz)
    evs = recurring_ical_events.of(cal).between(start, start + dt.timedelta(days=days))
    out = []
    for e in evs:
        s = e["DTSTART"].dt
        if isinstance(s, dt.datetime):
            s = s.astimezone(cfg.tz).strftime("%a %b %d %H:%M")
        else:
            s = s.strftime("%a %b %d (all day)")
        out.append((s, str(e.get("SUMMARY", "(no title)"))))
    return json.dumps(sorted(out)) if out else "No events."


def add_reminder(
    db: Database,
    cfg: Config,
    chat_id: int,
    user_id: int,
    text: str,
    due_local: str,
    repeat: str = "",
    mention_all: bool = False,
) -> str:
    due = dt.datetime.fromisoformat(due_local).replace(tzinfo=cfg.tz).astimezone(dt.timezone.utc)
    cur = db.execute(
        "INSERT INTO reminders(chat_id, user_id, text, due, mention_all, repeat) VALUES(?,?,?,?,?,?)",
        (chat_id, user_id, text, due.isoformat(), int(mention_all), repeat),
    )
    db.commit()
    return f"Reminder set (id {cur.lastrowid})"


def complete_todo_ids(db: Database, ids: list[int]) -> dict[str, Any]:
    """Complete one or more todos, record completed_at, and award XP per task."""
    now_iso = db.now_iso()
    xp_events = []
    completed = []
    for tid in ids:
        row = db.execute(
            "SELECT id, text, priority, area, COALESCE(rollover_count, 0), COALESCE(is_mit, 0), done "
            "FROM todos WHERE id=?",
            (tid,),
        ).fetchone()
        if not row or row[6]:
            continue
        _, text, pri, area, roll, is_mit, _ = row
        db.execute("UPDATE todos SET done=1, completed_at=? WHERE id=?", (now_iso, tid))
        base = 25 if is_mit else (20 if pri == 1 else (15 if pri == 2 else 10))
        comeback_bonus = 10 if roll >= 2 else 0
        reason = f"Done: {text[:45]}" + (" (conquered stalled task!)" if comeback_bonus else "")
        xp_events.append(award_xp(db, area or "Life", base + comeback_bonus, reason))
        completed.append({"id": tid, "text": text, "area": area or "Life", "xp": base + comeback_bonus})
    db.commit()
    return {
        "completed": completed,
        "total_xp_earned": sum(x["xp_added"] for x in xp_events),
        "leveled_up_areas": [x["area"] for x in xp_events if x["leveled_up"]],
        "xp_events": xp_events,
    }


async def overview(db: Database, cfg: Config) -> str:
    t = db.today().isoformat()
    todos = open_items(db, include_future=True)
    now = dt.datetime.now(dt.timezone.utc)
    soon = db.execute(
        "SELECT id, text, due FROM reminders WHERE done=0 AND chat_id=? AND due<=? ORDER BY due",
        (cfg.owner_id, (now + dt.timedelta(hours=24)).isoformat()),
    ).fetchall()
    rem = [(i, x, dt.datetime.fromisoformat(d).astimezone(cfg.tz).strftime("%a %H:%M")) for i, x, d in soon]
    try:
        cal = await fetch_calendar(cfg, 1)
    except Exception as ex:
        cal = f"Calendar error: {ex}"
    return json.dumps(
        {
            "today": t,
            "rescue_mode_today": is_rescue_mode_today(db),
            "energy_today": latest_energy_today(db),
            "fields": "id,text,due,priority,area,project,rollover_count,effort_min,is_mit",
            "mits_today": [x for x in todos if x[8]],
            "overdue_todos": [x for x in todos if x[2] and x[2][:10] < t],
            "due_today": [x for x in todos if x[2] and x[2][:10] == t],
            "upcoming_todos": [x for x in todos if x[2] and x[2][:10] > t],
            "undated_todos": [x for x in todos if not x[2]],
            "stuck_todos_2plus_rollovers": [x for x in todos if x[6] >= 2],
            "reminders_next_24h": rem,
            "calendar_today": cal,
            "areas": areas(db),
            "projects": projects_rows(db),
            "habits": habits_state(db),
            "study_minutes_7d": study_totals(db, 7),
            "savings_goals": savings_goals_data(db),
            "xp": xp_summary(db),
            "insights_14d": behavioral_insights(db, 14),
        }
    )


TOOLS: list[dict[str, Any]] = [
    tool_def(
        "set_reminder",
        "Schedule a reminder. due_local is local ISO time e.g. 2026-10-08T18:00. "
        "repeat: '', 'daily', 'weekly'. mention_all tags the whole group (admin only).",
        obj(
            {
                "text": S,
                "due_local": S,
                "repeat": {"type": "string", "enum": ["", "daily", "weekly"]},
                "mention_all": B,
            },
            ["text", "due_local"],
        ),
    ),
    tool_def("list_reminders", "List pending reminders in this chat.", obj({})),
    tool_def("cancel_reminder", "Cancel a reminder by id.", obj({"id": I}, ["id"])),
    tool_def(
        "snooze_reminder",
        "Push a pending reminder later by N minutes.",
        obj({"id": I, "minutes": I}, ["id", "minutes"]),
    ),
    tool_def(
        "get_overview",
        "One-shot planning snapshot: MITs, overdue/today/upcoming/stuck todos, reminders in 24h, calendar, "
        "habits, projects, study mins, savings goals, XP summary, and behavioral insights.",
        obj({}),
    ),
    tool_def(
        "add_items",
        "Save one or many todos/events at once (ideal for brain dumps). Mark at most 3 as is_mit=true for today's "
        "Must-Do priorities so the owner doesn't over-plan.",
        obj(
            {
                "items": {
                    "type": "array",
                    "items": obj(
                        {
                            "text": S,
                            "area": S,
                            "project": S,
                            "due_local": S,
                            "priority": I,
                            "effort_min": I,
                            "is_mit": B,
                            "remind_at": S,
                        },
                        ["text"],
                    ),
                }
            },
            ["items"],
        ),
    ),
    tool_def("list_todos", "List all open todos (with ids, rollover counts, MIT flags).", obj({})),
    tool_def(
        "complete_todos",
        "Mark todos done by id (one or many). Automatically records timestamp and awards Area XP.",
        obj({"ids": INTS}, ["ids"]),
    ),
    tool_def(
        "edit_todo",
        "Change a todo's text, area, project, due date ('' clears), priority, effort_min, or is_mit.",
        obj(
            {
                "id": I,
                "text": S,
                "area": S,
                "project": S,
                "due_local": S,
                "priority": I,
                "effort_min": I,
                "is_mit": B,
            },
            ["id"],
        ),
    ),
    tool_def(
        "break_down_todo",
        "Beat procrastination: split a big or stalled todo (by id) into tiny 10-15 min starter micro-steps "
        "(marks the parent done or replaces it with the small steps).",
        obj({"id": I, "steps": STRS, "effort_min_each": I}, ["id", "steps"]),
    ),
    tool_def(
        "activate_rescue_mode",
        "Turn on Rescue Mode for today when the owner is overwhelmed or low-energy: shrinks today's focus "
        "guilt-free to 1 tiny starter win and defers non-urgent tasks.",
        obj({"tiny_win_todo_id": I, "reason": S}),
    ),
    tool_def(
        "set_areas",
        "Set the owner's main life areas (e.g. Research, Finance, Videos, Health, Home). Replaces the list.",
        obj({"areas": STRS}, ["areas"]),
    ),
    tool_def("save_note", "Save a note, idea or snippet for later.", obj({"text": S}, ["text"])),
    tool_def("search_notes", "Search saved notes by keyword (empty query = latest 10).", obj({"query": S})),
    tool_def("get_calendar", "Read the owner's Google Calendar (read-only) for the next N days.", obj({"days": I})),
    tool_def(
        "create_poll",
        "Create a poll in the chat, e.g. to pick a meeting time.",
        obj({"question": S, "options": STRS}, ["question", "options"]),
    ),
    tool_def(
        "send_visuals",
        "Generate and post fresh PNG progress charts (XP, savings, finance budgets, weight trend, French TCF pillars, "
        "habit heatmap, energy patterns) to the #Visuals topic (or current chat). "
        "kind: 'all', 'xp', 'savings', 'finance', 'weight', 'french', 'habits', 'energy'.",
        obj({"kind": {"type": "string", "enum": ["all", "xp", "savings", "finance", "weight", "french", "habits", "energy"]}}),
    ),
]


async def _handle_set_reminder(a: dict[str, Any], ctx: ToolContext) -> str:
    if a.get("mention_all") and ctx.user_id not in ctx.cfg.admin_ids:
        return "Refused: admin only."
    return add_reminder(
        ctx.db,
        ctx.cfg,
        ctx.chat_id,
        ctx.user_id,
        a["text"],
        a["due_local"],
        a.get("repeat", ""),
        bool(a.get("mention_all", False)),
    )


async def _handle_list_reminders(a: dict[str, Any], ctx: ToolContext) -> str:
    rows = ctx.db.execute(
        "SELECT id, text, due, repeat FROM reminders WHERE chat_id=? AND done=0 ORDER BY due",
        (ctx.chat_id,),
    ).fetchall()
    return json.dumps(
        [
            (i, x, dt.datetime.fromisoformat(d).astimezone(ctx.cfg.tz).strftime("%a %b %d %H:%M"), r)
            for i, x, d, r in rows
        ]
    )


async def _handle_cancel_reminder(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.execute("UPDATE reminders SET done=1 WHERE id=? AND chat_id=?", (a["id"], ctx.chat_id))
    ctx.db.commit()
    return "Cancelled"


async def _handle_snooze_reminder(a: dict[str, Any], ctx: ToolContext) -> str:
    row = ctx.db.execute(
        "SELECT due FROM reminders WHERE id=? AND chat_id=? AND done=0", (a["id"], ctx.chat_id)
    ).fetchone()
    if not row:
        return "No such pending reminder."
    new = max(dt.datetime.fromisoformat(row[0]), dt.datetime.now(dt.timezone.utc)) + dt.timedelta(
        minutes=a["minutes"]
    )
    ctx.db.execute("UPDATE reminders SET due=? WHERE id=?", (new.isoformat(), a["id"]))
    ctx.db.commit()
    return f"Snoozed to {new.astimezone(ctx.cfg.tz).strftime('%a %H:%M')}"


async def _handle_get_overview(a: dict[str, Any], ctx: ToolContext) -> str:
    return await overview(ctx.db, ctx.cfg)


async def _handle_add_items(a: dict[str, Any], ctx: ToolContext) -> str:
    out = []
    now_iso = ctx.db.now_iso()
    for it in a["items"]:
        cur = ctx.db.execute(
            "INSERT INTO todos(user_id, text, due, priority, area, project, created_at, effort_min, is_mit) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                ctx.user_id,
                it["text"],
                it.get("due_local", ""),
                it.get("priority", 2),
                it.get("area", ""),
                it.get("project", ""),
                now_iso,
                int(it.get("effort_min", 0)),
                int(bool(it.get("is_mit", False))),
            ),
        )
        out.append(f"#{cur.lastrowid} {it['text']}")
        if it.get("remind_at"):
            add_reminder(ctx.db, ctx.cfg, ctx.chat_id, ctx.user_id, it["text"], it["remind_at"])
    ctx.db.commit()
    return "Saved: " + "; ".join(out)


async def _handle_list_todos(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(open_items(ctx.db, include_future=True))


async def _handle_complete_todos(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(complete_todo_ids(ctx.db, a["ids"]))


async def _handle_edit_todo(a: dict[str, Any], ctx: ToolContext) -> str:
    for col, key in (
        ("text", "text"),
        ("area", "area"),
        ("project", "project"),
        ("due", "due_local"),
        ("priority", "priority"),
        ("effort_min", "effort_min"),
    ):
        if key in a:
            ctx.db.execute(f"UPDATE todos SET {col}=? WHERE id=?", (a[key], a["id"]))
    if "is_mit" in a:
        ctx.db.execute("UPDATE todos SET is_mit=? WHERE id=?", (int(bool(a["is_mit"])), a["id"]))
    ctx.db.commit()
    return "Updated"


async def _handle_break_down_todo(a: dict[str, Any], ctx: ToolContext) -> str:
    parent = ctx.db.execute(
        "SELECT text, due, priority, area, project FROM todos WHERE id=? AND done=0", (a["id"],)
    ).fetchone()
    if not parent:
        return "Open todo not found."
    _, due, pri, area, proj = parent
    eff = int(a.get("effort_min_each", 15))
    now_iso = ctx.db.now_iso()
    created_ids = []
    new_steps: list[tuple[int, str, int]] = []
    for idx, step in enumerate(a["steps"]):
        cur = ctx.db.execute(
            "INSERT INTO todos(user_id, text, due, priority, area, project, created_at, effort_min, is_mit) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                ctx.user_id,
                step,
                due if idx == 0 else "",
                pri,
                area,
                proj,
                now_iso,
                eff,
                1 if idx == 0 else 0,
            ),
        )
        created_ids.append(f"#{cur.lastrowid} {step}")
        new_steps.append((cur.lastrowid, step, eff))
    ctx.db.execute("UPDATE todos SET done=1, completed_at=? WHERE id=?", (now_iso, a["id"]))
    ctx.db.commit()
    replace_step(ctx.db, a["id"], new_steps)  # keep today's plan pointing at the new small steps
    return f"Replaced #{a['id']} with {len(created_ids)} tiny steps: " + "; ".join(created_ids)


async def _handle_rescue_mode(a: dict[str, Any], ctx: ToolContext) -> str:
    today_iso = ctx.db.today().isoformat()
    tomorrow_iso = (ctx.db.today() + dt.timedelta(days=1)).isoformat()
    ctx.db.set_state("rescue_mode_day", today_iso)
    keep_id = a.get("tiny_win_todo_id")
    # Defer other today-dated non-kept todos gently to tomorrow (without incrementing rollover guilt)
    if keep_id:
        ctx.db.execute(
            "UPDATE todos SET is_mit=0 WHERE done=0 AND id != ?", (keep_id,)
        )
        ctx.db.execute(
            "UPDATE todos SET is_mit=1, due=? WHERE id=?", (today_iso, keep_id)
        )
        ctx.db.execute(
            "UPDATE todos SET due=? WHERE done=0 AND id != ? AND substr(due, 1, 10) = ?",
            (tomorrow_iso, keep_id, today_iso),
        )
        ctx.db.commit()
    return json.dumps(
        {
            "rescue_mode": True,
            "day": today_iso,
            "tiny_win_todo_id": keep_id,
            "note": "Today is officially Rescue Mode. Focus on 1 tiny win — zero guilt.",
        }
    )


async def _handle_set_areas(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.set_json_state("areas", a["areas"])
    return "Areas saved"


async def _handle_save_note(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.execute("INSERT INTO notes(text, created) VALUES(?,?)", (a["text"], ctx.db.today().isoformat()))
    ctx.db.commit()
    return "Saved"


async def _handle_search_notes(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(
        ctx.db.execute(
            "SELECT id, text, created FROM notes WHERE text LIKE ? ORDER BY id DESC LIMIT 10",
            (f"%{a.get('query', '')}%",),
        ).fetchall()
    )


async def _handle_get_calendar(a: dict[str, Any], ctx: ToolContext) -> str:
    return await fetch_calendar(ctx.cfg, a.get("days", 7))


async def _handle_create_poll(a: dict[str, Any], ctx: ToolContext) -> str:
    await ctx.bot.send_poll(ctx.chat_id, a["question"], a["options"], is_anonymous=False)
    return "Poll created"


async def _handle_send_visuals(a: dict[str, Any], ctx: ToolContext) -> str:
    if not ctx.send_charts_cb:
        return "Chart sender not wired in this context."
    return await ctx.send_charts_cb(a.get("kind", "all"))


HANDLERS = {
    "set_reminder": _handle_set_reminder,
    "list_reminders": _handle_list_reminders,
    "cancel_reminder": _handle_cancel_reminder,
    "snooze_reminder": _handle_snooze_reminder,
    "get_overview": _handle_get_overview,
    "add_items": _handle_add_items,
    "list_todos": _handle_list_todos,
    "complete_todos": _handle_complete_todos,
    "edit_todo": _handle_edit_todo,
    "break_down_todo": _handle_break_down_todo,
    "activate_rescue_mode": _handle_rescue_mode,
    "set_areas": _handle_set_areas,
    "save_note": _handle_save_note,
    "search_notes": _handle_search_notes,
    "get_calendar": _handle_get_calendar,
    "create_poll": _handle_create_poll,
    "send_visuals": _handle_send_visuals,
}
