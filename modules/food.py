from __future__ import annotations

import datetime as dt
import json
import urllib.parse
from typing import Any

import httpx

from config import Config
from db import Database
from modules.common import B, I, N, S, ToolContext, obj, tool_def
from modules.rewards import award_xp


def food_day(db: Database, day: str | None = None) -> dict[str, Any]:
    day = day or db.today().isoformat()
    rows = db.execute(
        "SELECT id, time, meal, description, kcal, protein, carbs, fat FROM food_log WHERE day=? ORDER BY id",
        (day,),
    ).fetchall()
    tot = {
        k: round(sum((r[i] or 0) for r in rows))
        for k, i in (("kcal", 4), ("protein_g", 5), ("carbs_g", 6), ("fat_g", 7))
    }
    goals = db.get_json_state("food_goals", {})
    out: dict[str, Any] = {"day": day, "entries": rows, "totals": tot, "goals": goals}
    if goals.get("calories"):
        out["calories_remaining"] = round(goals["calories"] - tot["kcal"])
    if goals.get("protein_g"):
        out["protein_remaining_g"] = round(goals["protein_g"] - tot["protein_g"])
    return out


async def fetch_nutrition(cfg: Config, query: str, branded: bool = False) -> str:
    async with httpx.AsyncClient(timeout=20.0) as client:
        async def search(types: str) -> list[dict[str, Any]]:
            url = "https://api.nal.usda.gov/fdc/v1/foods/search?" + urllib.parse.urlencode(
                {"api_key": cfg.usda_key, "query": query, "pageSize": 5, "dataType": types}
            )
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.json().get("foods", [])

        foods = [] if branded else await search("Foundation,SR Legacy")
        foods = foods or await search("Branded")

    def val(f: dict[str, Any], name: str, unit: str | None = None) -> Any:
        return next(
            (
                x["value"]
                for x in f.get("foodNutrients", [])
                if x.get("nutrientName") == name and (unit is None or x.get("unitName") == unit)
            ),
            None,
        )

    res = [
        {
            "food": f["description"],
            "brand": f.get("brandOwner", ""),
            "kcal": val(f, "Energy", "KCAL"),
            "protein_g": val(f, "Protein"),
            "carbs_g": val(f, "Carbohydrate, by difference"),
            "fat_g": val(f, "Total lipid (fat)"),
            "per": "100 g",
        }
        for f in foods
    ]
    return json.dumps(res) if res else "No results; estimate from general knowledge and say it is an estimate."


TOOLS: list[dict[str, Any]] = [
    tool_def(
        "lookup_nutrition",
        "Look up real nutrition data (USDA) for a food. Values are PER 100 g: kcal, protein_g, carbs_g, fat_g. "
        "Scale by the portion in grams yourself. Set branded=true for packaged products/brands.",
        obj({"query": S, "branded": B}, ["query"]),
    ),
    tool_def(
        "log_food",
        "Record something eaten/drunk with its total calories and macros for the portion.",
        obj(
            {
                "description": S,
                "meal": {"type": "string", "enum": ["breakfast", "lunch", "dinner", "snack"]},
                "calories": N,
                "protein_g": N,
                "carbs_g": N,
                "fat_g": N,
                "day": S,
            },
            ["description", "calories"],
        ),
    ),
    tool_def("delete_food", "Delete a food log entry by id.", obj({"id": I}, ["id"])),
    tool_def("food_today", "Entries, totals and remaining vs goals for a day (default today).", obj({"day": S})),
    tool_def(
        "set_food_goals",
        "Set daily goals (calories, optional protein_g).",
        obj({"calories": N, "protein_g": N}, ["calories"]),
    ),
    tool_def("food_history", "Daily calorie/protein totals for the last N days (default 7).", obj({"days": I})),
]


async def _handle_lookup_nutrition(a: dict[str, Any], ctx: ToolContext) -> str:
    return await fetch_nutrition(ctx.cfg, a["query"], bool(a.get("branded", False)))


async def _handle_log_food(a: dict[str, Any], ctx: ToolContext) -> str:
    day = a.get("day") or ctx.db.today().isoformat()
    cur = ctx.db.execute(
        "INSERT INTO food_log(day, time, meal, description, kcal, protein, carbs, fat) VALUES(?,?,?,?,?,?,?,?)",
        (
            day,
            ctx.db.now().strftime("%H:%M"),
            a.get("meal", ""),
            a["description"],
            a["calories"],
            a.get("protein_g"),
            a.get("carbs_g"),
            a.get("fat_g"),
        ),
    )
    ctx.db.commit()
    xp_info = award_xp(ctx.db, "Health", 5, f"Logged meal: {a['description'][:30]}")
    res = food_day(ctx.db, day)
    res["logged_id"] = cur.lastrowid
    res["xp"] = xp_info
    return json.dumps(res)


async def _handle_delete_food(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.execute("DELETE FROM food_log WHERE id=?", (a["id"],))
    ctx.db.commit()
    return "Deleted"


async def _handle_food_today(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(food_day(ctx.db, a.get("day")))


async def _handle_set_food_goals(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.set_json_state("food_goals", {k: v for k, v in a.items() if v})
    return "Goals saved"


async def _handle_food_history(a: dict[str, Any], ctx: ToolContext) -> str:
    since = (ctx.db.today() - dt.timedelta(days=a.get("days", 7) - 1)).isoformat()
    return json.dumps(
        ctx.db.execute(
            "SELECT day, ROUND(SUM(kcal)), ROUND(SUM(protein)) FROM food_log WHERE day>=? "
            "GROUP BY day ORDER BY day",
            (since,),
        ).fetchall()
    )


HANDLERS = {
    "lookup_nutrition": _handle_lookup_nutrition,
    "log_food": _handle_log_food,
    "delete_food": _handle_delete_food,
    "food_today": _handle_food_today,
    "set_food_goals": _handle_set_food_goals,
    "food_history": _handle_food_history,
}
