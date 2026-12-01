"""Daily plan: morning goal check -> calibrate with the owner -> hand out small tasks one at a time.

State lives in `state['day_plan']` (one plan per local day). Every event is also written to
`plan_log` so there is a permanent record of what was planned, given, done, skipped or split.
"""
from __future__ import annotations

import datetime as dt
import json
from typing import Any

from db import Database
from modules.common import B, I, S, ToolContext, obj, tool_def

KEY = "day_plan"


# --- state helpers ---
def get_plan(db: Database) -> dict[str, Any]:
    p = db.get_json_state(KEY, {})
    return p if p.get("day") == db.today().isoformat() else {}


def save_plan(db: Database, plan: dict[str, Any]) -> None:
    db.set_json_state(KEY, plan)


def log_event(db: Database, event: str, todo_id: int | None = None, text: str = "") -> None:
    now = db.now()
    db.execute(
        "INSERT INTO plan_log(day, time, event, todo_id, text) VALUES(?,?,?,?,?)",
        (now.date().isoformat(), now.strftime("%H:%M"), event, todo_id, text),
    )
    db.commit()


def _step(plan: dict[str, Any], todo_id: int) -> dict[str, Any] | None:
    return next((s for s in plan.get("steps", []) if s["id"] == todo_id), None)


def current_step(plan: dict[str, Any]) -> dict[str, Any] | None:
    cur = plan.get("current")
    return _step(plan, cur) if cur else None


def progress(plan: dict[str, Any]) -> tuple[int, int]:
    steps = [s for s in plan.get("steps", []) if s["state"] != "dropped"]
    return sum(1 for s in steps if s["state"] == "done"), len(steps)


# --- plan building ---
def set_plan(db: Database, user_id: int, steps: list[dict[str, Any]], append: bool = False) -> dict[str, Any]:
    """Create/replace today's plan. Each step: {text, effort_min, area, why, todo_id?}."""
    plan = get_plan(db)
    now_iso = db.now_iso()
    today = db.today().isoformat()
    if not plan:
        # New day: yesterday's "today focus" flags no longer apply
        db.execute("UPDATE todos SET is_mit=0 WHERE done=0 AND is_mit=1")
    if not plan or not append:
        # Remove plan-created todos from an earlier draft that were never started
        old = plan.get("steps", []) if plan else []
        keep_ids = {int(s["todo_id"]) for s in steps if s.get("todo_id")}
        for s in old:
            if s.get("created") and s["state"] == "todo" and s["id"] not in keep_ids:
                db.execute("DELETE FROM todos WHERE id=? AND done=0", (s["id"],))
        done_steps = [s for s in old if s["state"] == "done"]
        plan = {
            "day": today,
            "status": plan.get("status", "proposed") if plan else "proposed",
            "steps": done_steps,
            "current": None,
            "given_at": "",
            "nudged": False,
            "resume_at": "",
            "proposed_at": now_iso,
            "reminded": False,
        }
    existing = {s["id"] for s in plan["steps"]}
    for st in steps:
        tid = st.get("todo_id")
        created = False
        row = (
            db.execute("SELECT id, text, area, COALESCE(effort_min,0) FROM todos WHERE id=? AND done=0", (int(tid),)).fetchone()
            if tid
            else None
        )
        if row:
            tid, text, area, eff = row
            text = st.get("text") or text
            eff = int(st.get("effort_min") or eff or 15)
            db.execute("UPDATE todos SET is_mit=1, effort_min=? WHERE id=?", (eff, tid))
        else:
            text = st["text"]
            area = st.get("area", "")
            eff = int(st.get("effort_min") or 15)
            cur = db.execute(
                "INSERT INTO todos(user_id, text, due, priority, area, project, created_at, effort_min, is_mit) "
                "VALUES(?,?,?,?,?,?,?,?,1)",
                (user_id, text, today, 2, area, st.get("project", ""), now_iso, eff),
            )
            tid = cur.lastrowid
            created = True
        if tid in existing:
            continue
        existing.add(tid)
        plan["steps"].append(
            {"id": tid, "text": text, "effort": eff, "why": st.get("why", ""), "state": "todo", "created": created}
        )
    db.commit()
    save_plan(db, plan)
    log_event(db, "plan_appended" if append else "plan_proposed", None, "; ".join(s["text"] for s in plan["steps"]))
    return plan


def plan_from_open_items(db: Database, user_id: int, rows: list[tuple[Any, ...]], n: int = 3) -> dict[str, Any]:
    """Deterministic fallback when the LLM is unavailable: top open todos become today's plan."""
    steps = [{"todo_id": r[0], "text": r[1], "effort_min": r[7] or 20} for r in rows[:n]]
    return set_plan(db, user_id, steps) if steps else {}


def start(db: Database) -> dict[str, Any]:
    plan = get_plan(db)
    if plan and plan["status"] == "proposed":
        plan["status"] = "active"
        save_plan(db, plan)
        log_event(db, "plan_started", None, f"{len(plan['steps'])} steps")
    return plan


# --- task flow ---
def sync_with_todos(db: Database, plan: dict[str, Any]) -> dict[str, Any]:
    """Mark steps done if their todo was completed elsewhere (chat, /today buttons)."""
    changed = False
    for s in plan.get("steps", []):
        if s["state"] in ("todo", "given"):
            row = db.execute("SELECT done FROM todos WHERE id=?", (s["id"],)).fetchone()
            if row is None or row[0]:
                s["state"] = "done" if row else "dropped"
                changed = True
                if plan.get("current") == s["id"]:
                    plan["current"] = None
    if changed:
        save_plan(db, plan)
    return plan


def next_step(db: Database) -> dict[str, Any] | None:
    plan = sync_with_todos(db, get_plan(db))
    if not plan or plan["status"] != "active":
        return None
    cur = current_step(plan)
    if cur:
        return cur
    nxt = next((s for s in plan["steps"] if s["state"] == "todo"), None)
    if nxt:
        nxt["state"] = "given"
        plan["current"] = nxt["id"]
        plan["given_at"] = db.now_iso()
        plan["nudged"] = False
        plan["resume_at"] = ""
        save_plan(db, plan)
        log_event(db, "task_given", nxt["id"], nxt["text"])
    return nxt


def mark_done(db: Database, todo_id: int) -> None:
    plan = get_plan(db)
    s = _step(plan, todo_id) if plan else None
    if s:
        s["state"] = "done"
        if plan.get("current") == todo_id:
            plan["current"] = None
        save_plan(db, plan)
    log_event(db, "task_done", todo_id, s["text"] if s else "")


def skip(db: Database, todo_id: int) -> str:
    """First skip moves the step to the end of today's queue; a second skip drops it from today."""
    plan = get_plan(db)
    s = _step(plan, todo_id) if plan else None
    if not s:
        return "missing"
    plan["current"] = None
    plan["steps"].remove(s)
    if s.get("skipped"):
        s["state"] = "dropped"
        result = "dropped"
    else:
        s["state"] = "todo"
        s["skipped"] = True
        result = "later"
    plan["steps"].append(s)
    save_plan(db, plan)
    log_event(db, f"task_skipped_{result}", todo_id, s["text"])
    return result


def take_break(db: Database, minutes: int) -> str:
    plan = get_plan(db)
    if not plan:
        return ""
    resume = db.now() + dt.timedelta(minutes=minutes)
    plan["resume_at"] = resume.isoformat(timespec="seconds")
    plan["nudged"] = True
    save_plan(db, plan)
    log_event(db, "break", plan.get("current"), f"{minutes} min")
    return resume.strftime("%H:%M")


def replace_step(db: Database, old_id: int, new: list[tuple[int, str, int]]) -> None:
    """Called when a planned todo is broken into smaller steps: swap it in place."""
    plan = get_plan(db)
    s = _step(plan, old_id) if plan else None
    if not s:
        return
    idx = plan["steps"].index(s)
    plan["steps"][idx : idx + 1] = [
        {"id": i, "text": t, "effort": e, "why": s.get("why", ""), "state": "todo", "created": True} for i, t, e in new
    ]
    if plan.get("current") == old_id:
        plan["current"] = None
    save_plan(db, plan)
    log_event(db, "task_split", old_id, " | ".join(t for _, t, _ in new))


def finish(db: Database) -> None:
    plan = get_plan(db)
    if plan and plan["status"] != "finished":
        plan["status"] = "finished"
        plan["current"] = None
        save_plan(db, plan)
        d, n = progress(plan)
        log_event(db, "plan_finished", None, f"{d}/{n} done")


def summary_line(plan: dict[str, Any]) -> str:
    if not plan:
        return "No plan for today yet."
    d, n = progress(plan)
    cur = current_step(plan)
    line = f"Today's plan: status={plan['status']}, {d}/{n} done"
    if cur:
        line += f", current task #{cur['id']} '{cur['text']}' (given at {plan['given_at'][11:16]})"
    todo = [f"#{s['id']} {s['text']}" for s in plan["steps"] if s["state"] == "todo"]
    if todo:
        line += f", still queued: {'; '.join(todo)}"
    return line + "."


def log_for_day(db: Database, day: str) -> list[tuple[str, str, int | None, str]]:
    return db.execute(
        "SELECT time, event, todo_id, text FROM plan_log WHERE day=? ORDER BY id", (day,)
    ).fetchall()


# --- LLM tools ---
TOOLS: list[dict[str, Any]] = [
    tool_def(
        "plan_today",
        "Set today's plan: 3-5 SMALL concrete steps (10-25 min each) the owner will get ONE AT A TIME. "
        "Reuse an existing todo by passing todo_id; otherwise text creates a new todo. `why` = one short line linking "
        "the step to a goal. append=true adds steps to the current plan instead of replacing it (e.g. 'one more task').",
        obj(
            {
                "steps": {
                    "type": "array",
                    "items": obj(
                        {"text": S, "effort_min": I, "area": S, "project": S, "why": S, "todo_id": I},
                        ["text"],
                    ),
                },
                "append": B,
            },
            ["steps"],
        ),
    ),
    tool_def(
        "start_day_plan",
        "Call when the owner confirms today's plan (e.g. 'ok', 'let's go', 'looks good'). The bot then sends task 1.",
        obj({}),
    ),
    tool_def("get_day_plan", "Today's plan, progress and the event log (what was given/done/skipped).", obj({"day": S})),
]


async def _handle_plan_today(a: dict[str, Any], ctx: ToolContext) -> str:
    plan = set_plan(ctx.db, ctx.user_id, a.get("steps", []), append=bool(a.get("append")))
    if a.get("append") and plan.get("status") == "finished":
        plan["status"] = "active"
        save_plan(ctx.db, plan)
    return summary_line(plan) + " The owner sees calibration buttons under your reply (Let's go / Lighter / More)."


async def _handle_start_day_plan(a: dict[str, Any], ctx: ToolContext) -> str:
    plan = start(ctx.db)
    if not plan:
        return "No plan for today yet — call plan_today first."
    return "Plan started. The bot will send task 1 right after your reply, so keep your reply to one short hype line."


async def _handle_get_day_plan(a: dict[str, Any], ctx: ToolContext) -> str:
    day = a.get("day") or ctx.db.today().isoformat()
    plan = ctx.db.get_json_state(KEY, {})
    return json.dumps(
        {
            "plan": plan if plan.get("day") == day else None,
            "log": log_for_day(ctx.db, day),
        }
    )


HANDLERS = {
    "plan_today": _handle_plan_today,
    "start_day_plan": _handle_start_day_plan,
    "get_day_plan": _handle_get_day_plan,
}
