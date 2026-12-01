from __future__ import annotations

import calendar
import datetime as dt
import json
from typing import Any

from db import Database
from modules.common import I, N, S, ToolContext, obj, tool_def
from modules.rewards import award_xp, savings_goals_data


def _month_str(db: Database, month: str | None = None) -> str:
    if month and len(month) >= 7:
        return month[:7]
    return db.today().strftime("%Y-%m")


def _days_left_in_month(today: dt.date, month: str) -> int:
    try:
        y, m = int(month[:4]), int(month[5:7])
        last_day = calendar.monthrange(y, m)[1]
    except Exception:
        return 1
    if today.year == y and today.month == m:
        return max(1, last_day - today.day + 1)
    return max(1, last_day)


def _category_spent_month(db: Database, category: str, month: str) -> float:
    row = db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM transactions "
        "WHERE kind='expense' AND lower(category)=lower(?) AND day LIKE ?",
        (category, f"{month}%"),
    ).fetchone()
    return round(float(row[0] or 0.0), 2)


def _budget_for_category(db: Database, category: str) -> float | None:
    row = db.execute(
        "SELECT monthly_limit FROM budgets WHERE lower(category)=lower(?)",
        (category,),
    ).fetchone()
    return round(float(row[0]), 2) if row else None


def recurring_bills_data(db: Database) -> dict[str, Any]:
    rows = db.execute(
        "SELECT id, name, amount, category, due_day FROM recurring_bills WHERE active=1 ORDER BY due_day ASC"
    ).fetchall()
    today_d = db.today().day
    items = []
    upcoming_7d = []
    for bid, name, amt, cat, due_day in rows:
        entry = {"id": bid, "name": name, "amount": round(float(amt), 2), "category": cat, "due_day": due_day}
        items.append(entry)
        diff = due_day - today_d
        if diff < 0:
            diff += 30
        if 0 <= diff <= 7:
            upcoming_7d.append({**entry, "in_days": diff})
    return {
        "bills": items,
        "monthly_total": round(sum(b["amount"] for b in items), 2),
        "upcoming_next_7d": upcoming_7d,
    }


def finance_summary_data(db: Database, month: str | None = None) -> dict[str, Any]:
    m = _month_str(db, month)
    income = round(
        float(
            db.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE kind='income' AND day LIKE ?",
                (f"{m}%",),
            ).fetchone()[0]
            or 0.0
        ),
        2,
    )
    expenses = round(
        float(
            db.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE kind='expense' AND day LIKE ?",
                (f"{m}%",),
            ).fetchone()[0]
            or 0.0
        ),
        2,
    )
    by_cat_rows = db.execute(
        "SELECT category, ROUND(SUM(amount), 2) FROM transactions "
        "WHERE kind='expense' AND day LIKE ? GROUP BY category ORDER BY SUM(amount) DESC",
        (f"{m}%",),
    ).fetchall()
    spent_by_cat = {str(c): round(float(v), 2) for c, v in by_cat_rows}

    budget_rows = db.execute("SELECT category, monthly_limit FROM budgets ORDER BY category").fetchall()
    budgets_status = []
    total_budget = 0.0
    total_budgeted_spent = 0.0
    over_budget_cats = []
    for cat, lim in budget_rows:
        lim_f = round(float(lim), 2)
        spent_f = _category_spent_month(db, cat, m)
        rem = round(lim_f - spent_f, 2)
        pct = round((spent_f / lim_f * 100.0), 1) if lim_f > 0 else 0.0
        total_budget += lim_f
        total_budgeted_spent += spent_f
        if rem < 0:
            over_budget_cats.append(cat)
        budgets_status.append(
            {"category": cat, "spent": spent_f, "limit": lim_f, "remaining": rem, "pct_used": pct}
        )

    skipped_month = round(
        float(
            db.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM skipped_spends WHERE created_at LIKE ?",
                (f"{m}%",),
            ).fetchone()[0]
            or 0.0
        ),
        2,
    )
    bills = recurring_bills_data(db)
    net = round(income - expenses, 2)
    savings_rate = round((net / income * 100.0), 1) if income > 0 else None

    days_left = _days_left_in_month(db.today(), m)
    safe_pool = None
    safe_per_day = None
    if total_budget > 0:
        safe_pool = round(total_budget - total_budgeted_spent, 2)
        safe_per_day = round(max(0.0, safe_pool) / days_left, 2)
    elif income > 0:
        safe_pool = round(income - expenses - bills["monthly_total"], 2)
        safe_per_day = round(max(0.0, safe_pool) / days_left, 2)

    return {
        "month": m,
        "income": income,
        "expenses": expenses,
        "net_cashflow": net,
        "savings_rate_pct": savings_rate,
        "skipped_spends_this_month": skipped_month,
        "days_left_in_month": days_left,
        "safe_to_spend_remaining": safe_pool,
        "safe_to_spend_per_day": safe_per_day,
        "spent_by_category": spent_by_cat,
        "budgets": budgets_status,
        "over_budget_categories": over_budget_cats,
        "recurring_bills_total": bills["monthly_total"],
        "upcoming_bills_7d": bills["upcoming_next_7d"],
        "savings_goals": savings_goals_data(db),
    }


TOOLS: list[dict[str, Any]] = [
    tool_def(
        "log_transaction",
        "Log an expense or income (also use after reading a receipt photo!). "
        "kind: 'expense' or 'income'. Categories e.g. Groceries, Dining, Coffee, Shopping, Transport, Bills, Health, Fun, Salary, Freelance.",
        obj(
            {
                "kind": {"type": "string", "enum": ["expense", "income"]},
                "amount": N,
                "category": S,
                "merchant": S,
                "note": S,
                "day": S,
            },
            ["kind", "amount", "category"],
        ),
    ),
    tool_def("delete_transaction", "Delete a transaction by id (to undo or fix a mistake).", obj({"id": I}, ["id"])),
    tool_def(
        "recent_transactions",
        "List recent expenses/income, optionally filtered by category.",
        obj({"limit": I, "category": S}),
    ),
    tool_def(
        "set_budget",
        "Set or update a monthly spending budget limit for a category (e.g. Dining $250, Shopping $150).",
        obj({"category": S, "monthly_limit": N}, ["category", "monthly_limit"]),
    ),
    tool_def(
        "finance_summary",
        "Full monthly financial snapshot: income, expenses, savings rate, category budgets, safe-to-spend per day, "
        "skipped-spend wins, upcoming bills, and savings goals. Optional month YYYY-MM (default current month).",
        obj({"month": S}),
    ),
    tool_def(
        "can_i_afford",
        "Evaluate a potential purchase against the owner's category budget, monthly safe-to-spend, and active savings goals.",
        obj({"amount": N, "item": S, "category": S}, ["amount", "item"]),
    ),
    tool_def(
        "add_recurring_bill",
        "Track a monthly recurring bill or subscription (e.g. Rent, Spotify, Cloud) with its due_day (1-31).",
        obj({"name": S, "amount": N, "due_day": I, "category": S}, ["name", "amount", "due_day"]),
    ),
    tool_def("list_recurring_bills", "List active monthly bills/subscriptions, total fixed cost, and bills due in 7 days.", obj({})),
    tool_def("remove_recurring_bill", "Archive/remove a recurring bill or cancelled subscription by id or name.", obj({"id": I, "name": S})),
]


async def _handle_log_transaction(a: dict[str, Any], ctx: ToolContext) -> str:
    kind = a["kind"]
    amount = round(float(a["amount"]), 2)
    category = a["category"].strip().title()
    merchant = a.get("merchant", "").strip()
    note = a.get("note", "").strip()
    day = a.get("day") or ctx.db.today().isoformat()

    cur = ctx.db.execute(
        "INSERT INTO transactions(day, kind, amount, category, merchant, note, created_at) VALUES(?,?,?,?,?,?,?)",
        (day, kind, amount, category, merchant, note, ctx.db.now_iso()),
    )
    ctx.db.commit()

    xp_amt = 15 if kind == "income" else 5
    xp_info = award_xp(ctx.db, "Finance", xp_amt, f"Logged {kind}: {category} (${amount:.2f})")

    res: dict[str, Any] = {
        "id": cur.lastrowid,
        "day": day,
        "kind": kind,
        "amount": amount,
        "category": category,
        "merchant": merchant,
        "xp": xp_info,
    }
    if kind == "expense":
        m = day[:7]
        spent = _category_spent_month(ctx.db, category, m)
        lim = _budget_for_category(ctx.db, category)
        res["category_spent_month"] = spent
        if lim is not None:
            res["category_budget_limit"] = lim
            res["category_remaining"] = round(lim - spent, 2)
            res["over_budget"] = spent > lim
    return json.dumps(res)


async def _handle_delete_transaction(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.execute("DELETE FROM transactions WHERE id=?", (a["id"],))
    ctx.db.commit()
    return f"Deleted transaction #{a['id']}"


async def _handle_recent_transactions(a: dict[str, Any], ctx: ToolContext) -> str:
    lim = min(40, max(1, int(a.get("limit", 15))))
    cat = a.get("category")
    if cat:
        rows = ctx.db.execute(
            "SELECT id, day, kind, amount, category, merchant, note FROM transactions "
            "WHERE lower(category)=lower(?) ORDER BY day DESC, id DESC LIMIT ?",
            (cat, lim),
        ).fetchall()
    else:
        rows = ctx.db.execute(
            "SELECT id, day, kind, amount, category, merchant, note FROM transactions "
            "ORDER BY day DESC, id DESC LIMIT ?",
            (lim,),
        ).fetchall()
    return json.dumps(
        [
            {"id": r[0], "day": r[1], "kind": r[2], "amount": r[3], "category": r[4], "merchant": r[5], "note": r[6]}
            for r in rows
        ]
    )


async def _handle_set_budget(a: dict[str, Any], ctx: ToolContext) -> str:
    cat = a["category"].strip().title()
    lim = round(float(a["monthly_limit"]), 2)
    ctx.db.execute(
        "INSERT OR REPLACE INTO budgets(category, monthly_limit, updated_at) VALUES(?,?,?)",
        (cat, lim, ctx.db.now_iso()),
    )
    ctx.db.commit()
    spent = _category_spent_month(ctx.db, cat, _month_str(ctx.db))
    return json.dumps({"category": cat, "monthly_limit": lim, "spent_this_month": spent, "remaining": round(lim - spent, 2)})


async def _handle_finance_summary(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(finance_summary_data(ctx.db, a.get("month")))


async def _handle_can_i_afford(a: dict[str, Any], ctx: ToolContext) -> str:
    amount = round(float(a["amount"]), 2)
    item = a["item"].strip()
    category = (a.get("category") or "Shopping").strip().title()
    m = _month_str(ctx.db)
    summary = finance_summary_data(ctx.db, m)
    cat_spent = _category_spent_month(ctx.db, category, m)
    cat_lim = _budget_for_category(ctx.db, category)

    cat_after = round(cat_spent + amount, 2)
    fits_cat = (cat_after <= cat_lim) if cat_lim is not None else None
    safe_rem = summary["safe_to_spend_remaining"]
    fits_overall = (amount <= safe_rem) if safe_rem is not None else None

    goal_tradeoff = None
    if summary["savings_goals"]:
        g = summary["savings_goals"][0]
        if g["remaining"] > 0:
            pct_of_rem = round(amount / g["remaining"] * 100.0, 1)
            goal_tradeoff = {
                "goal": g["name"],
                "remaining_before": g["remaining"],
                "purchase_is_pct_of_remaining_goal": pct_of_rem,
                "equivalent_6_dollar_coffees": round(amount / 6.0, 1),
            }

    return json.dumps(
        {
            "item": item,
            "amount": amount,
            "category": category,
            "category_spent": cat_spent,
            "category_limit": cat_lim,
            "category_after_purchase": cat_after,
            "fits_category_budget": fits_cat,
            "safe_to_spend_remaining_before": safe_rem,
            "safe_to_spend_after": round(safe_rem - amount, 2) if safe_rem is not None else None,
            "fits_overall_budget": fits_overall,
            "goal_tradeoff": goal_tradeoff,
        }
    )


async def _handle_add_recurring_bill(a: dict[str, Any], ctx: ToolContext) -> str:
    due_day = max(1, min(31, int(a["due_day"])))
    cur = ctx.db.execute(
        "INSERT INTO recurring_bills(name, amount, category, due_day, created_at) VALUES(?,?,?,?,?)",
        (a["name"].strip(), round(float(a["amount"]), 2), a.get("category", "Bills").strip().title(), due_day, ctx.db.now_iso()),
    )
    ctx.db.commit()
    return json.dumps({"added_id": cur.lastrowid, **recurring_bills_data(ctx.db)})


async def _handle_list_recurring_bills(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(recurring_bills_data(ctx.db))


async def _handle_remove_recurring_bill(a: dict[str, Any], ctx: ToolContext) -> str:
    if a.get("id"):
        ctx.db.execute("UPDATE recurring_bills SET active=0 WHERE id=?", (a["id"],))
    elif a.get("name"):
        ctx.db.execute("UPDATE recurring_bills SET active=0 WHERE lower(name) LIKE ?", (f"%{a['name'].lower()}%",))
    else:
        return "Provide id or name."
    ctx.db.commit()
    xp_info = award_xp(ctx.db, "Finance", 20, f"Cleaned up recurring bill/sub: {a.get('name') or a.get('id')}")
    return json.dumps({"removed": True, "xp": xp_info, **recurring_bills_data(ctx.db)})


HANDLERS = {
    "log_transaction": _handle_log_transaction,
    "delete_transaction": _handle_delete_transaction,
    "recent_transactions": _handle_recent_transactions,
    "set_budget": _handle_set_budget,
    "finance_summary": _handle_finance_summary,
    "can_i_afford": _handle_can_i_afford,
    "add_recurring_bill": _handle_add_recurring_bill,
    "list_recurring_bills": _handle_list_recurring_bills,
    "remove_recurring_bill": _handle_remove_recurring_bill,
}
