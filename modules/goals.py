from __future__ import annotations

import datetime as dt
import json
from typing import Any

from db import Database
from modules.common import B, I, N, S, ToolContext, obj, tool_def
from modules.rewards import award_xp

OPP_STAGES = ["idea", "researching", "applying", "negotiating", "active", "won", "archived"]
OPP_STAGE_XP = {
    "idea": 5,
    "researching": 10,
    "applying": 30,     # High reward for uncomfortable outreach/applications!
    "negotiating": 40,
    "active": 50,
    "won": 100,
}


def _goal_progress(start: float, current: float, target: float, direction: str) -> tuple[float, float]:
    """Return (pct_complete, remaining_distance)."""
    if direction == "down":
        remaining = max(0.0, round(current - target, 2))
        span = start - target
        if span <= 0:
            pct = 100.0 if current <= target else 0.0
        else:
            pct = round(max(0.0, min(100.0, (start - current) / span * 100.0)), 1)
    else:
        remaining = max(0.0, round(target - current, 2))
        span = target - start
        if span <= 0:
            pct = 100.0 if current >= target else 0.0
        else:
            pct = round(max(0.0, min(100.0, (current - start) / span * 100.0)), 1)
    return pct, remaining


def life_goals_data(db: Database) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT id, name, area, start_value, current_value, target_value, unit, direction, "
        "deadline, why, next_milestone, updated_at FROM life_goals WHERE active=1 ORDER BY id ASC"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for gid, name, area, sv, cv, tv, unit, direction, deadline, why, milestone, updated in rows:
        pct, rem = _goal_progress(sv, cv, tv, direction)
        item: dict[str, Any] = {
            "id": gid,
            "name": name,
            "area": area,
            "start": round(sv, 2),
            "current": round(cv, 2),
            "target": round(tv, 2),
            "unit": unit,
            "direction": direction,
            "pct": pct,
            "remaining": rem,
            "deadline": deadline,
            "why": why,
            "next_milestone": milestone,
            "updated_at": updated,
        }
        if deadline:
            try:
                days_left = (dt.date.fromisoformat(deadline[:10]) - db.today()).days
                item["days_left"] = days_left
                if days_left > 0 and rem > 0:
                    item["needed_per_week"] = round(rem / max(1.0, days_left / 7.0), 2)
            except ValueError:
                pass
        out.append(item)
    return out


def weight_trend_data(db: Database, days: int = 30) -> dict[str, Any]:
    since = (db.today() - dt.timedelta(days=days - 1)).isoformat()
    rows = db.execute(
        "SELECT id, day, weight, unit, note FROM weight_log WHERE day >= ? ORDER BY day ASC, id ASC",
        (since,),
    ).fetchall()
    if not rows:
        return {"entries": [], "count": 0}
    entries = [{"id": r[0], "day": r[1], "weight": round(r[2], 2), "unit": r[3], "note": r[4]} for r in rows]
    latest = entries[-1]
    first = entries[0]
    recent7 = entries[-7:]
    avg7 = round(sum(e["weight"] for e in recent7) / len(recent7), 2)
    change = round(latest["weight"] - first["weight"], 2)

    # Find matching active weight goal if any
    wgoal = next(
        (g for g in life_goals_data(db) if g["direction"] == "down" and ("weight" in g["name"].lower() or g["unit"].lower() in ("kg", "lb", "lbs"))),
        None,
    )
    return {
        "count": len(entries),
        "latest": latest,
        "rolling_7_entry_avg": avg7,
        "change_over_window": change,
        "unit": latest["unit"],
        "weight_goal": wgoal,
        "entries": entries,
    }


def income_opportunities_data(db: Database) -> dict[str, Any]:
    rows = db.execute(
        "SELECT id, title, stream_type, stage, est_monthly_value, est_oneoff_value, next_action, deadline, notes "
        "FROM income_opportunities WHERE active=1 AND stage != 'archived' ORDER BY id DESC"
    ).fetchall()
    items = [
        {
            "id": r[0],
            "title": r[1],
            "stream_type": r[2],
            "stage": r[3],
            "est_monthly": round(r[4], 2),
            "est_oneoff": round(r[5], 2),
            "next_action": r[6],
            "deadline": r[7],
            "notes": r[8],
        }
        for r in rows
    ]
    target_monthly = float(db.get_state("monthly_income_target", "0") or 0)
    month = db.today().strftime("%Y-%m")
    actual_month = round(
        float(
            db.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE kind='income' AND day LIKE ?",
                (f"{month}%",),
            ).fetchone()[0]
            or 0.0
        ),
        2,
    )
    potential_monthly = round(sum(i["est_monthly"] for i in items if i["stage"] in ("applying", "negotiating", "active", "won")), 2)
    return {
        "monthly_income_target": target_monthly,
        "actual_income_this_month": actual_month,
        "monthly_gap": max(0.0, round(target_monthly - actual_month, 2)) if target_monthly > 0 else None,
        "active_pipeline_monthly_potential": potential_monthly,
        "opportunities": items,
    }


TOOLS: list[dict[str, Any]] = [
    tool_def(
        "set_life_goal",
        "Create or update any measurable North Star goal (weight loss, French B2, side income, research paper, video count). "
        "Set direction='down' for goals where lower is better (e.g. losing weight from 70 to 60 kg), or 'up' otherwise.",
        obj(
            {
                "name": S,
                "area": S,
                "start_value": N,
                "current_value": N,
                "target_value": N,
                "unit": S,
                "direction": {"type": "string", "enum": ["up", "down"]},
                "deadline": S,
                "why": S,
                "next_milestone": S,
                "active": B,
            },
            ["name"],
        ),
    ),
    tool_def(
        "update_goal_progress",
        "Update current_value (and optional next_milestone) on a life goal by id or name. Awards Area XP and computes exact remaining pace.",
        obj({"id": I, "name": S, "current_value": N, "next_milestone": S}, ["current_value"]),
    ),
    tool_def("list_life_goals", "List all active North Star life goals with % progress, remaining delta, and weekly pace needed.", obj({})),
    tool_def(
        "log_weight",
        "Log a weigh-in (kg or lbs). Computes 7-entry rolling average (ignoring noisy daily spikes), auto-updates any active weight goal, and awards Health XP.",
        obj({"weight": N, "unit": {"type": "string", "enum": ["kg", "lbs"]}, "note": S, "day": S}, ["weight"]),
    ),
    tool_def("weight_trend", "Get weight trend over the last N days (default 30) with rolling average and goal distance.", obj({"days": I})),
    tool_def(
        "set_income_target",
        "Set the owner's monthly income target so Remy can track the gap and coach income-generating actions.",
        obj({"monthly_target": N}, ["monthly_target"]),
    ),
    tool_def(
        "add_income_opportunity",
        "Add an income growth idea or opportunity (fellowship, grant, AI consulting, freelancing, tutoring, paid product, sponsorship, job/internship).",
        obj(
            {
                "title": S,
                "stream_type": {"type": "string", "enum": ["freelance", "consulting", "fellowship", "job", "content", "product", "tutoring", "other"]},
                "est_monthly_value": N,
                "est_oneoff_value": N,
                "next_action": S,
                "deadline": S,
                "notes": S,
            },
            ["title"],
        ),
    ),
    tool_def(
        "update_income_opportunity",
        "Advance or update an income opportunity (stages: idea -> researching -> applying -> negotiating -> active -> won / archived). "
        "Awards strong Finance XP when taking action (applying/pitching/negotiating/winning)!",
        obj(
            {
                "id": I,
                "stage": {"type": "string", "enum": OPP_STAGES},
                "est_monthly_value": N,
                "est_oneoff_value": N,
                "next_action": S,
                "deadline": S,
                "notes": S,
            },
            ["id"],
        ),
    ),
    tool_def("list_income_opportunities", "List income growth opportunities, monthly target vs actual income, and gap to close.", obj({})),
]


async def _handle_set_life_goal(a: dict[str, Any], ctx: ToolContext) -> str:
    existing = ctx.db.execute(
        "SELECT id FROM life_goals WHERE lower(name)=lower(?)", (a["name"],)
    ).fetchone()
    now = ctx.db.now_iso()
    if existing:
        gid = existing[0]
        for col in ("area", "start_value", "current_value", "target_value", "unit", "direction", "deadline", "why", "next_milestone"):
            if col in a:
                ctx.db.execute(f"UPDATE life_goals SET {col}=? WHERE id=?", (a[col], gid))
        if "active" in a:
            ctx.db.execute("UPDATE life_goals SET active=? WHERE id=?", (int(a["active"]), gid))
        ctx.db.execute("UPDATE life_goals SET updated_at=? WHERE id=?", (now, gid))
    else:
        if "target_value" not in a:
            return "Please include target_value when creating a new goal."
        sv = float(a.get("start_value", a.get("current_value", 0.0)))
        cv = float(a.get("current_value", sv))
        tv = float(a["target_value"])
        direction = a.get("direction") or ("down" if tv < sv else "up")
        ctx.db.execute(
            "INSERT INTO life_goals(name, area, start_value, current_value, target_value, unit, direction, "
            "deadline, why, next_milestone, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                a["name"].strip(),
                (a.get("area") or "Life").strip(),
                sv,
                cv,
                tv,
                a.get("unit", ""),
                direction,
                a.get("deadline", ""),
                a.get("why", ""),
                a.get("next_milestone", ""),
                now,
                now,
            ),
        )
    ctx.db.commit()
    return json.dumps(life_goals_data(ctx.db))


async def _handle_update_goal_progress(a: dict[str, Any], ctx: ToolContext) -> str:
    row = None
    if a.get("id"):
        row = ctx.db.execute(
            "SELECT id, name, area, start_value, target_value, direction, unit FROM life_goals WHERE active=1 AND id=?",
            (a["id"],),
        ).fetchone()
    elif a.get("name"):
        row = ctx.db.execute(
            "SELECT id, name, area, start_value, target_value, direction, unit FROM life_goals WHERE active=1 AND lower(name) LIKE ? LIMIT 1",
            (f"%{a['name'].lower()}%",),
        ).fetchone()
    if not row:
        return "Active goal not found. Call list_life_goals."
    gid, name, area, sv, tv, direction, unit = row
    cv = float(a["current_value"])
    ctx.db.execute("UPDATE life_goals SET current_value=?, updated_at=? WHERE id=?", (cv, ctx.db.now_iso(), gid))
    if "next_milestone" in a:
        ctx.db.execute("UPDATE life_goals SET next_milestone=? WHERE id=?", (a["next_milestone"], gid))
    ctx.db.commit()
    pct, rem = _goal_progress(sv, cv, tv, direction)
    xp = award_xp(ctx.db, area, 25 if pct >= 100 else 15, f"Goal progress: {name} ({cv} {unit})")
    return json.dumps({"goal": name, "current": cv, "target": tv, "unit": unit, "pct": pct, "remaining": rem, "xp": xp})


async def _handle_list_life_goals(a: dict[str, Any], ctx: ToolContext) -> str:
    goals = life_goals_data(ctx.db)
    return json.dumps(goals) if goals else "No active life goals set yet. Use set_life_goal to create one."


async def _handle_log_weight(a: dict[str, Any], ctx: ToolContext) -> str:
    w = round(float(a["weight"]), 2)
    unit = a.get("unit") or ctx.db.get_state("weight_unit", "kg") or "kg"
    ctx.db.set_state("weight_unit", unit)
    day = a.get("day") or ctx.db.today().isoformat()
    ctx.db.execute(
        "INSERT INTO weight_log(day, weight, unit, note, created_at) VALUES(?,?,?,?,?)",
        (day, w, unit, a.get("note", ""), ctx.db.now_iso()),
    )
    # Auto-sync any active downward weight goal
    wg = ctx.db.execute(
        "SELECT id FROM life_goals WHERE active=1 AND direction='down' "
        "AND (lower(name) LIKE '%weight%' OR lower(unit) IN ('kg','lb','lbs')) LIMIT 1"
    ).fetchone()
    if wg:
        ctx.db.execute("UPDATE life_goals SET current_value=?, updated_at=? WHERE id=?", (w, ctx.db.now_iso(), wg[0]))
    ctx.db.commit()
    xp = award_xp(ctx.db, "Health", 10, f"Weight check-in ({w} {unit})")
    trend = weight_trend_data(ctx.db, 30)
    trend["xp"] = xp
    return json.dumps(trend)


async def _handle_weight_trend(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(weight_trend_data(ctx.db, a.get("days", 30)))


async def _handle_set_income_target(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.set_state("monthly_income_target", str(round(float(a["monthly_target"]), 2)))
    return json.dumps(income_opportunities_data(ctx.db))


async def _handle_add_income_opp(a: dict[str, Any], ctx: ToolContext) -> str:
    now = ctx.db.now_iso()
    cur = ctx.db.execute(
        "INSERT INTO income_opportunities(title, stream_type, stage, est_monthly_value, est_oneoff_value, "
        "next_action, deadline, notes, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            a["title"].strip(),
            a.get("stream_type", "freelance"),
            "idea",
            float(a.get("est_monthly_value", 0.0)),
            float(a.get("est_oneoff_value", 0.0)),
            a.get("next_action", ""),
            a.get("deadline", ""),
            a.get("notes", ""),
            now,
            now,
        ),
    )
    ctx.db.commit()
    xp = award_xp(ctx.db, "Finance", OPP_STAGE_XP["idea"], f"Income idea: {a['title'][:35]}")
    return json.dumps({"opportunity_id": cur.lastrowid, "title": a["title"], "stage": "idea", "xp": xp})


async def _handle_update_income_opp(a: dict[str, Any], ctx: ToolContext) -> str:
    row = ctx.db.execute(
        "SELECT id, title, stage FROM income_opportunities WHERE id=?", (a["id"],)
    ).fetchone()
    if not row:
        return "Income opportunity not found."
    oid, title, old_stage = row
    for col in ("stage", "est_monthly_value", "est_oneoff_value", "next_action", "deadline", "notes"):
        if col in a:
            ctx.db.execute(f"UPDATE income_opportunities SET {col}=? WHERE id=?", (a[col], oid))
    ctx.db.execute("UPDATE income_opportunities SET updated_at=? WHERE id=?", (ctx.db.now_iso(), oid))
    ctx.db.commit()
    xp = None
    new_stage = a.get("stage")
    if new_stage and new_stage != old_stage and new_stage in OPP_STAGE_XP:
        if OPP_STAGES.index(new_stage) > OPP_STAGES.index(old_stage):
            xp = award_xp(ctx.db, "Finance", OPP_STAGE_XP[new_stage], f"Income '{title[:30]}' -> {new_stage}")
    return json.dumps({"opportunity_id": oid, "title": title, "stage": new_stage or old_stage, "xp": xp})


async def _handle_list_income_opps(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(income_opportunities_data(ctx.db))


HANDLERS = {
    "set_life_goal": _handle_set_life_goal,
    "update_goal_progress": _handle_update_goal_progress,
    "list_life_goals": _handle_list_life_goals,
    "log_weight": _handle_log_weight,
    "weight_trend": _handle_weight_trend,
    "set_income_target": _handle_set_income_target,
    "add_income_opportunity": _handle_add_income_opp,
    "update_income_opportunity": _handle_update_income_opp,
    "list_income_opportunities": _handle_list_income_opps,
}
