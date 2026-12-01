from __future__ import annotations

import datetime as dt
import json
from typing import Any

from db import Database
from modules.common import B, I, N, S, ToolContext, obj, tool_def

STREAK_FREEZE_COST_XP = 60


def xp_to_level(xp: int) -> dict[str, int]:
    """Progressive level curve: L1->L2 = 100 XP, L2->L3 = 150 XP, L3->L4 = 200 XP, ..."""
    level = 1
    rem = max(0, int(xp))
    needed = 100
    while rem >= needed:
        rem -= needed
        level += 1
        needed = 100 + 50 * (level - 1)
    return {"level": level, "xp_in_level": rem, "xp_for_next": needed, "total_xp": max(0, int(xp))}


def total_earned_xp(db: Database) -> int:
    row = db.execute("SELECT COALESCE(SUM(amount), 0) FROM xp_log").fetchone()
    return int(row[0] or 0)


def total_spent_xp(db: Database) -> int:
    row = db.execute("SELECT COALESCE(SUM(cost_xp), 0) FROM reward_redemptions").fetchone()
    return int(row[0] or 0)


def spendable_xp(db: Database) -> int:
    return max(0, total_earned_xp(db) - total_spent_xp(db))


def area_xp_totals(db: Database) -> dict[str, int]:
    rows = db.execute(
        "SELECT COALESCE(NULLIF(area, ''), 'Life'), SUM(amount) FROM xp_log "
        "GROUP BY COALESCE(NULLIF(area, ''), 'Life') ORDER BY SUM(amount) DESC"
    ).fetchall()
    return {str(a): int(v or 0) for a, v in rows}


def today_xp(db: Database) -> int:
    prefix = db.today().isoformat()
    row = db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM xp_log WHERE created_at LIKE ?",
        (f"{prefix}%",),
    ).fetchone()
    return int(row[0] or 0)


def freezes_available(db: Database) -> int:
    return int(db.get_state("streak_freezes", "0") or 0)


def award_xp(db: Database, area: str, amount: int, reason: str) -> dict[str, Any]:
    area_clean = (area or "Life").strip() or "Life"
    amount = max(1, int(amount))
    before_row = db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM xp_log WHERE lower(area)=lower(?)",
        (area_clean,),
    ).fetchone()
    before_xp = int(before_row[0] or 0)
    before_lvl = xp_to_level(before_xp)["level"]

    db.execute(
        "INSERT INTO xp_log(area, amount, reason, created_at) VALUES(?,?,?,?)",
        (area_clean, amount, reason, db.now_iso()),
    )
    db.commit()

    after_xp = before_xp + amount
    lvl_info = xp_to_level(after_xp)
    return {
        "xp_added": amount,
        "area": area_clean,
        "area_xp": after_xp,
        "area_level": lvl_info["level"],
        "leveled_up": lvl_info["level"] > before_lvl,
        "xp_to_next_level": lvl_info["xp_for_next"] - lvl_info["xp_in_level"],
        "spendable_xp": spendable_xp(db),
        "today_xp": today_xp(db),
    }


def xp_summary(db: Database) -> dict[str, Any]:
    earned = total_earned_xp(db)
    avail = spendable_xp(db)
    areas_raw = area_xp_totals(db)
    areas_detail = {a: xp_to_level(v) for a, v in areas_raw.items()}
    recent = db.execute(
        "SELECT area, amount, reason, created_at FROM xp_log ORDER BY id DESC LIMIT 8"
    ).fetchall()
    return {
        "overall": xp_to_level(earned),
        "spendable_xp": avail,
        "today_xp": today_xp(db),
        "streak_freezes": freezes_available(db),
        "areas": areas_detail,
        "recent_xp": [{"area": r[0], "amount": r[1], "reason": r[2], "at": r[3]} for r in recent],
    }


def list_rewards_data(db: Database) -> dict[str, Any]:
    avail = spendable_xp(db)
    rows = db.execute(
        "SELECT id, name, cost_xp, description FROM rewards_shop WHERE active=1 ORDER BY cost_xp ASC"
    ).fetchall()
    items = [
        {
            "id": r[0],
            "name": r[1],
            "cost_xp": r[2],
            "description": r[3],
            "can_afford": avail >= r[2],
            "xp_needed": max(0, r[2] - avail),
        }
        for r in rows
    ]
    return {
        "spendable_xp": avail,
        "streak_freezes": freezes_available(db),
        "streak_freeze_cost_xp": STREAK_FREEZE_COST_XP,
        "rewards": items,
    }


def savings_goals_data(db: Database) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT id, name, target_amount, current_amount, currency, deadline, created_at "
        "FROM savings_goals WHERE active=1 ORDER BY id ASC"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for gid, name, target, current, currency, deadline, created_at in rows:
        remaining = max(0.0, round(target - current, 2))
        pct = round((current / target * 100.0), 1) if target > 0 else 100.0
        skipped_sum = float(
            db.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM skipped_spends WHERE goal_id=?",
                (gid,),
            ).fetchone()[0]
            or 0.0
        )
        skipped_count = int(
            db.execute(
                "SELECT COUNT(*) FROM skipped_spends WHERE goal_id=?",
                (gid,),
            ).fetchone()[0]
            or 0
        )
        entry: dict[str, Any] = {
            "id": gid,
            "name": name,
            "current": round(current, 2),
            "target": round(target, 2),
            "remaining": remaining,
            "pct": min(100.0, pct),
            "currency": currency or "USD",
            "deadline": deadline or "",
            "saved_via_skipped_spends": round(skipped_sum, 2),
            "skipped_spend_count": skipped_count,
        }
        if deadline:
            try:
                dl = dt.date.fromisoformat(deadline[:10])
                days_left = (dl - db.today()).days
                entry["days_to_deadline"] = days_left
                if days_left > 0 and remaining > 0:
                    entry["needed_per_day"] = round(remaining / days_left, 2)
            except ValueError:
                pass
        out.append(entry)
    return out


def _find_goal(db: Database, goal_name: str | None = None) -> tuple[Any, ...] | None:
    if goal_name:
        row = db.execute(
            "SELECT id, name, target_amount, current_amount, currency, deadline FROM savings_goals "
            "WHERE active=1 AND lower(name) LIKE ? ORDER BY id ASC LIMIT 1",
            (f"%{goal_name.lower()}%",),
        ).fetchone()
        if row:
            return row
    return db.execute(
        "SELECT id, name, target_amount, current_amount, currency, deadline FROM savings_goals "
        "WHERE active=1 ORDER BY id ASC LIMIT 1"
    ).fetchone()


# --- Tool definitions ---
TOOLS: list[dict[str, Any]] = [
    tool_def(
        "get_xp_summary",
        "Get overall level, spendable reward XP balance, today's XP, streak freezes, and XP/level per life area.",
        obj({}),
    ),
    tool_def(
        "award_bonus_xp",
        "Award bonus XP for a meaningful win not auto-logged (e.g. overcoming procrastination, hard conversation, workout).",
        obj({"area": S, "amount": I, "reason": S}, ["area", "amount", "reason"]),
    ),
    tool_def(
        "add_reward",
        "Add a real-world reward to the owner's Reward Shop (e.g. 'Guilt-free movie night' for 150 XP).",
        obj({"name": S, "cost_xp": I, "description": S}, ["name", "cost_xp"]),
    ),
    tool_def(
        "list_rewards",
        "List all items in the Reward Shop along with spendable XP balance and whether each is affordable.",
        obj({}),
    ),
    tool_def(
        "redeem_reward",
        "Redeem a reward from the shop by id or name, spending available XP (lifetime levels stay intact).",
        obj({"id": I, "name": S}),
    ),
    tool_def(
        "buy_streak_freeze",
        f"Spend {STREAK_FREEZE_COST_XP} XP to buy 1 streak freeze (protects a habit streak on a rough/sick day).",
        obj({}),
    ),
    tool_def(
        "use_streak_freeze",
        "Apply 1 streak freeze to a habit for a given day (default yesterday) so the streak is preserved.",
        obj({"habit_name": S, "day": S}, ["habit_name"]),
    ),
    tool_def(
        "set_savings_goal",
        "Create or update a savings goal (target_amount, optional current_amount, currency, deadline YYYY-MM-DD, active).",
        obj(
            {
                "name": S,
                "target_amount": N,
                "current_amount": N,
                "currency": S,
                "deadline": S,
                "active": B,
            },
            ["name"],
        ),
    ),
    tool_def(
        "list_savings_goals",
        "List all active savings goals with amount saved, amount remaining, % progress, and skipped-spend totals.",
        obj({}),
    ),
    tool_def(
        "log_skipped_spend",
        "Log an impulse spend the owner skipped (e.g. 'skipped $6 coffee'). Adds that amount to their savings goal, "
        "awards Finance XP, and returns exact remaining amount and progress toward the goal.",
        obj({"item": S, "amount": N, "goal_name": S}, ["item", "amount"]),
    ),
    tool_def(
        "log_savings_deposit",
        "Add a regular savings deposit toward a goal and award Finance XP.",
        obj({"amount": N, "goal_name": S, "note": S}, ["amount"]),
    ),
]


async def _handle_get_xp_summary(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(xp_summary(ctx.db))


async def _handle_award_bonus_xp(a: dict[str, Any], ctx: ToolContext) -> str:
    amt = min(150, max(5, int(a["amount"])))
    return json.dumps(award_xp(ctx.db, a["area"], amt, a["reason"]))


async def _handle_add_reward(a: dict[str, Any], ctx: ToolContext) -> str:
    cur = ctx.db.execute(
        "INSERT INTO rewards_shop(name, cost_xp, description) VALUES(?,?,?)",
        (a["name"], max(10, int(a["cost_xp"])), a.get("description", "")),
    )
    ctx.db.commit()
    return json.dumps({"added_id": cur.lastrowid, "shop": list_rewards_data(ctx.db)})


async def _handle_list_rewards(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(list_rewards_data(ctx.db))


async def _handle_redeem_reward(a: dict[str, Any], ctx: ToolContext) -> str:
    row = None
    if a.get("id"):
        row = ctx.db.execute(
            "SELECT id, name, cost_xp FROM rewards_shop WHERE active=1 AND id=?",
            (a["id"],),
        ).fetchone()
    elif a.get("name"):
        row = ctx.db.execute(
            "SELECT id, name, cost_xp FROM rewards_shop WHERE active=1 AND lower(name) LIKE ? LIMIT 1",
            (f"%{a['name'].lower()}%",),
        ).fetchone()
    if not row:
        return "Reward not found. Call list_rewards to see available rewards."
    rid, name, cost = row
    avail = spendable_xp(ctx.db)
    if avail < cost:
        return json.dumps(
            {"ok": False, "reason": f"Need {cost - avail} more XP", "spendable_xp": avail, "cost_xp": cost}
        )
    ctx.db.execute(
        "INSERT INTO reward_redemptions(reward_id, reward_name, cost_xp, redeemed_at) VALUES(?,?,?,?)",
        (rid, name, cost, ctx.db.now_iso()),
    )
    ctx.db.commit()
    return json.dumps({"ok": True, "redeemed": name, "cost_xp": cost, "remaining_xp": spendable_xp(ctx.db)})


async def _handle_buy_streak_freeze(a: dict[str, Any], ctx: ToolContext) -> str:
    avail = spendable_xp(ctx.db)
    if avail < STREAK_FREEZE_COST_XP:
        return json.dumps(
            {
                "ok": False,
                "reason": f"Need {STREAK_FREEZE_COST_XP - avail} more XP",
                "spendable_xp": avail,
            }
        )
    ctx.db.execute(
        "INSERT INTO reward_redemptions(reward_id, reward_name, cost_xp, redeemed_at) VALUES(?,?,?,?)",
        (0, "Streak Freeze", STREAK_FREEZE_COST_XP, ctx.db.now_iso()),
    )
    new_count = freezes_available(ctx.db) + 1
    ctx.db.set_state("streak_freezes", str(new_count))
    return json.dumps({"ok": True, "streak_freezes": new_count, "remaining_xp": spendable_xp(ctx.db)})


async def _handle_use_streak_freeze(a: dict[str, Any], ctx: ToolContext) -> str:
    avail = freezes_available(ctx.db)
    if avail <= 0:
        return "No streak freezes available. Buy one with buy_streak_freeze (60 XP)."
    h = ctx.db.execute(
        "SELECT id, name FROM habits WHERE active=1 AND lower(name) LIKE ?",
        (f"%{a['habit_name'].lower()}%",),
    ).fetchone()
    if not h:
        return "Habit not found."
    day = a.get("day") or (ctx.db.today() - dt.timedelta(days=1)).isoformat()
    ctx.db.execute("INSERT OR IGNORE INTO habit_freezes(habit_id, day) VALUES(?,?)", (h[0], day))
    ctx.db.set_state("streak_freezes", str(avail - 1))
    return json.dumps({"ok": True, "habit": h[1], "frozen_day": day, "freezes_left": avail - 1})


async def _handle_set_savings_goal(a: dict[str, Any], ctx: ToolContext) -> str:
    existing = ctx.db.execute(
        "SELECT id FROM savings_goals WHERE lower(name)=lower(?)", (a["name"],)
    ).fetchone()
    if existing:
        gid = existing[0]
        for col, key in (
            ("target_amount", "target_amount"),
            ("current_amount", "current_amount"),
            ("currency", "currency"),
            ("deadline", "deadline"),
        ):
            if key in a:
                ctx.db.execute(f"UPDATE savings_goals SET {col}=? WHERE id=?", (a[key], gid))
        if "active" in a:
            ctx.db.execute("UPDATE savings_goals SET active=? WHERE id=?", (int(a["active"]), gid))
        ctx.db.commit()
    else:
        if "target_amount" not in a:
            return "Please provide target_amount when creating a new savings goal."
        ctx.db.execute(
            "INSERT INTO savings_goals(name, target_amount, current_amount, currency, deadline, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (
                a["name"],
                float(a["target_amount"]),
                float(a.get("current_amount", 0.0)),
                a.get("currency", "USD"),
                a.get("deadline", ""),
                ctx.db.now_iso(),
            ),
        )
        ctx.db.commit()
    return json.dumps(savings_goals_data(ctx.db))


async def _handle_list_savings_goals(a: dict[str, Any], ctx: ToolContext) -> str:
    goals = savings_goals_data(ctx.db)
    return json.dumps(goals) if goals else "No active savings goals yet. Set one with set_savings_goal."


async def _handle_log_skipped_spend(a: dict[str, Any], ctx: ToolContext) -> str:
    amount = round(float(a["amount"]), 2)
    item = a["item"].strip()
    goal = _find_goal(ctx.db, a.get("goal_name"))
    gid = goal[0] if goal else 0

    ctx.db.execute(
        "INSERT INTO skipped_spends(goal_id, item, amount, created_at) VALUES(?,?,?,?)",
        (gid, item, amount, ctx.db.now_iso()),
    )
    xp_res = award_xp(ctx.db, "Finance", max(10, min(40, int(round(amount * 2)))), f"Skipped spend: {item}")

    if not goal:
        total_skipped = float(
            ctx.db.execute("SELECT COALESCE(SUM(amount), 0) FROM skipped_spends").fetchone()[0] or 0.0
        )
        return json.dumps(
            {
                "logged": item,
                "amount_saved": amount,
                "total_skipped_spends": round(total_skipped, 2),
                "note": "No active savings goal set yet — ask the owner if they want to set a target goal.",
                "xp": xp_res,
            }
        )

    gid, gname, target, current, currency, deadline = goal
    new_current = round(float(current) + amount, 2)
    ctx.db.execute("UPDATE savings_goals SET current_amount=? WHERE id=?", (new_current, gid))
    ctx.db.commit()

    remaining = max(0.0, round(target - new_current, 2))
    pct = round(min(100.0, new_current / target * 100.0), 1) if target > 0 else 100.0
    total_skipped_goal = float(
        ctx.db.execute("SELECT COALESCE(SUM(amount), 0) FROM skipped_spends WHERE goal_id=?", (gid,)).fetchone()[0]
        or 0.0
    )
    res: dict[str, Any] = {
        "logged": item,
        "amount_saved": amount,
        "goal": gname,
        "currency": currency or "USD",
        "current": new_current,
        "target": round(target, 2),
        "remaining": remaining,
        "pct": pct,
        "total_from_skipped_spends": round(total_skipped_goal, 2),
        "goal_reached": remaining <= 0,
        "xp": xp_res,
    }
    if deadline and target > 0:
        try:
            dl = dt.date.fromisoformat(deadline[:10])
            days_left = (dl - ctx.db.today()).days
            if days_left > 0 and remaining > 0:
                daily_pace = remaining / days_left
                res["days_to_deadline"] = days_left
                res["needed_per_day"] = round(daily_pace, 2)
                if daily_pace > 0:
                    res["days_shaved_est"] = round(amount / daily_pace, 1)
        except ValueError:
            pass
    return json.dumps(res)


async def _handle_log_savings_deposit(a: dict[str, Any], ctx: ToolContext) -> str:
    amount = round(float(a["amount"]), 2)
    goal = _find_goal(ctx.db, a.get("goal_name"))
    if not goal:
        return "No active savings goal found. Create one first with set_savings_goal."
    gid, gname, target, current, currency, _ = goal
    new_current = round(float(current) + amount, 2)
    ctx.db.execute("UPDATE savings_goals SET current_amount=? WHERE id=?", (new_current, gid))
    ctx.db.commit()
    xp_res = award_xp(ctx.db, "Finance", max(15, min(60, int(round(amount / 5)))), f"Saved toward {gname}")
    remaining = max(0.0, round(target - new_current, 2))
    pct = round(min(100.0, new_current / target * 100.0), 1) if target > 0 else 100.0
    return json.dumps(
        {
            "goal": gname,
            "added": amount,
            "currency": currency or "USD",
            "current": new_current,
            "target": round(target, 2),
            "remaining": remaining,
            "pct": pct,
            "goal_reached": remaining <= 0,
            "xp": xp_res,
        }
    )


HANDLERS = {
    "get_xp_summary": _handle_get_xp_summary,
    "award_bonus_xp": _handle_award_bonus_xp,
    "add_reward": _handle_add_reward,
    "list_rewards": _handle_list_rewards,
    "redeem_reward": _handle_redeem_reward,
    "buy_streak_freeze": _handle_buy_streak_freeze,
    "use_streak_freeze": _handle_use_streak_freeze,
    "set_savings_goal": _handle_set_savings_goal,
    "list_savings_goals": _handle_list_savings_goals,
    "log_skipped_spend": _handle_log_skipped_spend,
    "log_savings_deposit": _handle_log_savings_deposit,
}
