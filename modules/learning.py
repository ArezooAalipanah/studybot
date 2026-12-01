from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from typing import Any

from db import Database
from modules.common import I, S, ToolContext, obj, tool_def


def latest_energy_today(db: Database) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT time, energy, mood, note FROM energy_log WHERE day=? ORDER BY id DESC LIMIT 1",
        (db.today().isoformat(),),
    ).fetchone()
    if not row:
        return None
    return {"time": row[0], "energy": row[1], "mood": row[2], "note": row[3]}


def log_energy_entry(db: Database, energy: int, mood: str = "", note: str = "") -> dict[str, Any]:
    energy = max(1, min(5, int(energy)))
    now = db.now()
    db.execute(
        "INSERT INTO energy_log(day, time, energy, mood, note) VALUES(?,?,?,?,?)",
        (now.date().isoformat(), now.strftime("%H:%M"), energy, mood, note),
    )
    db.commit()
    return {"day": now.date().isoformat(), "time": now.strftime("%H:%M"), "energy": energy, "mood": mood}


def self_model_dict(db: Database) -> dict[str, dict[str, str]]:
    rows = db.execute("SELECT section, content, updated_at FROM self_model ORDER BY section").fetchall()
    return {r[0]: {"content": r[1], "updated_at": r[2]} for r in rows}


def behavioral_insights(db: Database, days: int = 14) -> dict[str, Any]:
    since = (db.today() - dt.timedelta(days=days - 1)).isoformat()

    # Completion peak hours & daily capacity
    completed = db.execute(
        "SELECT completed_at, area, rollover_count FROM todos "
        "WHERE done=1 AND completed_at >= ?",
        (since,),
    ).fetchall()
    hour_counts: Counter[int] = Counter()
    day_counts: Counter[str] = Counter()
    area_counts: Counter[str] = Counter()
    for ts, area, _ in completed:
        if ts and len(ts) >= 13:
            try:
                h = int(ts[11:13])
                hour_counts[h] += 1
            except ValueError:
                pass
            day_counts[ts[:10]] += 1
        area_counts[area or "Other"] += 1

    created = db.execute(
        "SELECT created_at FROM todos WHERE created_at >= ?", (since,)
    ).fetchall()
    created_per_day = Counter(r[0][:10] for r in created if r[0])

    # Chronically rolled-over (procrastination) open tasks
    stuck = db.execute(
        "SELECT id, text, area, rollover_count FROM todos "
        "WHERE done=0 AND rollover_count >= 2 ORDER BY rollover_count DESC LIMIT 6"
    ).fetchall()

    # Energy averages
    energy_rows = db.execute(
        "SELECT day, time, energy, mood FROM energy_log WHERE day >= ? ORDER BY id DESC",
        (since,),
    ).fetchall()
    avg_energy = round(sum(r[2] for r in energy_rows) / len(energy_rows), 2) if energy_rows else None
    energy_by_bucket: dict[str, list[int]] = {"morning": [], "afternoon": [], "evening": []}
    for _, tstr, e, _ in energy_rows:
        try:
            hr = int(tstr[:2])
        except Exception:
            continue
        if hr < 12:
            energy_by_bucket["morning"].append(e)
        elif hr < 17:
            energy_by_bucket["afternoon"].append(e)
        else:
            energy_by_bucket["evening"].append(e)
    energy_curve = {
        k: round(sum(v) / len(v), 2) for k, v in energy_by_bucket.items() if v
    }

    peak_hours = [f"{h:02d}:00 ({c} done)" for h, c in hour_counts.most_common(3)]
    avg_done_per_active_day = (
        round(sum(day_counts.values()) / len(day_counts), 1) if day_counts else 0.0
    )
    avg_planned_per_day = (
        round(sum(created_per_day.values()) / len(created_per_day), 1) if created_per_day else 0.0
    )

    active_exps = db.execute(
        "SELECT id, hypothesis, metric, start_day FROM life_experiments WHERE status='active'"
    ).fetchall()

    return {
        "window_days": days,
        "tasks_completed": len(completed),
        "avg_completed_per_active_day": avg_done_per_active_day,
        "avg_planned_per_active_day": avg_planned_per_day,
        "overplanning_warning": avg_planned_per_day > 0 and avg_planned_per_day > avg_done_per_active_day * 1.6,
        "peak_completion_hours": peak_hours,
        "completed_by_area": dict(area_counts),
        "stuck_tasks": [{"id": r[0], "text": r[1], "area": r[2], "rollovers": r[3]} for r in stuck],
        "avg_energy": avg_energy,
        "energy_by_time_of_day": energy_curve,
        "active_experiments": [
            {"id": r[0], "hypothesis": r[1], "metric": r[2], "since": r[3]} for r in active_exps
        ],
    }


TOOLS: list[dict[str, Any]] = [
    tool_def(
        "log_energy",
        "Log the owner's current energy (1=exhausted to 5=peak) and optional mood/note. "
        "Use whenever they mention feeling tired, energized, stressed, or tap an energy check-in.",
        obj({"energy": I, "mood": S, "note": S}, ["energy"]),
    ),
    tool_def(
        "get_behavioral_insights",
        "Analyze the owner's last N days (default 14) of task timestamps, peak hours, over-planning ratio, "
        "chronically rolled-over tasks, and energy patterns.",
        obj({"days": I}),
    ),
    tool_def(
        "update_self_model",
        "Update a durable section of Remy's structured understanding of the owner. "
        "Suggested sections: peak_hours, daily_capacity, procrastination_triggers, coaching_preferences, north_stars, reward_motivators.",
        obj({"section": S, "content": S}, ["section", "content"]),
    ),
    tool_def(
        "get_self_model",
        "Read Remy's structured self-model of how the owner works best.",
        obj({}),
    ),
    tool_def(
        "search_history",
        "Search past chat messages and saved notes beyond the immediate conversation window.",
        obj({"query": S, "limit": I}, ["query"]),
    ),
    tool_def(
        "start_experiment",
        "Start a weekly personal life experiment (e.g. 'No email before 11am' measured by 'deep work minutes').",
        obj({"hypothesis": S, "metric": S}, ["hypothesis"]),
    ),
    tool_def(
        "finish_experiment",
        "Conclude a life experiment by id with what you learned.",
        obj({"id": I, "outcome": S}, ["id", "outcome"]),
    ),
    tool_def(
        "list_experiments",
        "List active and recent personal life experiments.",
        obj({}),
    ),
    # Legacy v1 memory tools preserved
    tool_def(
        "remember",
        "Store a durable fact about the owner (goals, routines, preferences, people, diet) known in every future chat.",
        obj({"fact": S}, ["fact"]),
    ),
    tool_def("list_memory", "List stored memory facts with ids.", obj({})),
    tool_def("forget", "Delete a stored memory fact by id.", obj({"id": I}, ["id"])),
]


async def _handle_log_energy(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(log_energy_entry(ctx.db, a["energy"], a.get("mood", ""), a.get("note", "")))


async def _handle_insights(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(behavioral_insights(ctx.db, a.get("days", 14)))


async def _handle_update_self_model(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.execute(
        "INSERT OR REPLACE INTO self_model(section, content, updated_at) VALUES(?,?,?)",
        (a["section"].strip().lower(), a["content"].strip(), ctx.db.now_iso()),
    )
    ctx.db.commit()
    return f"Updated self_model[{a['section']}]"


async def _handle_get_self_model(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(self_model_dict(ctx.db))


async def _handle_search_history(a: dict[str, Any], ctx: ToolContext) -> str:
    q = f"%{a['query']}%"
    lim = min(20, max(1, int(a.get("limit", 10))))
    notes = ctx.db.execute(
        "SELECT id, text, created FROM notes WHERE text LIKE ? ORDER BY id DESC LIMIT ?",
        (q, lim),
    ).fetchall()
    msgs = ctx.db.execute(
        "SELECT role, content, created_at FROM chat_history WHERE chat_id=? AND content LIKE ? "
        "ORDER BY id DESC LIMIT ?",
        (ctx.chat_id, q, lim),
    ).fetchall()
    return json.dumps(
        {
            "notes": [{"id": r[0], "text": r[1], "created": r[2]} for r in notes],
            "messages": [{"role": r[0], "text": r[1][:300], "at": r[2]} for r in msgs],
        }
    )


async def _handle_start_experiment(a: dict[str, Any], ctx: ToolContext) -> str:
    cur = ctx.db.execute(
        "INSERT INTO life_experiments(hypothesis, metric, start_day) VALUES(?,?,?)",
        (a["hypothesis"], a.get("metric", ""), ctx.db.today().isoformat()),
    )
    ctx.db.commit()
    return json.dumps({"experiment_id": cur.lastrowid, "hypothesis": a["hypothesis"], "status": "active"})


async def _handle_finish_experiment(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.execute(
        "UPDATE life_experiments SET status='done', end_day=?, outcome=? WHERE id=?",
        (ctx.db.today().isoformat(), a["outcome"], a["id"]),
    )
    ctx.db.commit()
    return f"Experiment #{a['id']} finished."


async def _handle_list_experiments(a: dict[str, Any], ctx: ToolContext) -> str:
    rows = ctx.db.execute(
        "SELECT id, hypothesis, metric, start_day, end_day, status, outcome "
        "FROM life_experiments ORDER BY id DESC LIMIT 10"
    ).fetchall()
    return json.dumps(
        [
            {
                "id": r[0],
                "hypothesis": r[1],
                "metric": r[2],
                "start_day": r[3],
                "end_day": r[4],
                "status": r[5],
                "outcome": r[6],
            }
            for r in rows
        ]
    )


async def _handle_remember(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.execute("INSERT INTO memory(fact) VALUES(?)", (a["fact"],))
    ctx.db.commit()
    return "Remembered"


async def _handle_list_memory(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(ctx.db.execute("SELECT id, fact FROM memory").fetchall())


async def _handle_forget(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.execute("DELETE FROM memory WHERE id=?", (a["id"],))
    ctx.db.commit()
    return "Forgotten"


HANDLERS = {
    "log_energy": _handle_log_energy,
    "get_behavioral_insights": _handle_insights,
    "update_self_model": _handle_update_self_model,
    "get_self_model": _handle_get_self_model,
    "search_history": _handle_search_history,
    "start_experiment": _handle_start_experiment,
    "finish_experiment": _handle_finish_experiment,
    "list_experiments": _handle_list_experiments,
    "remember": _handle_remember,
    "list_memory": _handle_list_memory,
    "forget": _handle_forget,
}
