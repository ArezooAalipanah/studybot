from __future__ import annotations

import datetime as dt
import json
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import httpx

from db import Database
from modules.common import B, I, S, ToolContext, obj, tool_def
from modules.rewards import award_xp


def find_habit(db: Database, name: str) -> tuple[int, str] | None:
    return db.execute(
        "SELECT id, name FROM habits WHERE active=1 AND lower(name) LIKE ?",
        (f"%{name.lower()}%",),
    ).fetchone()


def streak(db: Database, hid: int) -> int:
    """Count consecutive days done, treating frozen days as protected bridges."""
    done_days = {r[0] for r in db.execute("SELECT day FROM habit_log WHERE habit_id=?", (hid,))}
    frozen_days = {r[0] for r in db.execute("SELECT day FROM habit_freezes WHERE habit_id=?", (hid,))}
    d = db.today()
    if d.isoformat() not in done_days and d.isoformat() not in frozen_days:
        d -= dt.timedelta(days=1)
    n = 0
    while True:
        iso = d.isoformat()
        if iso in done_days:
            n += 1
        elif iso in frozen_days:
            # Frozen day bridges the streak without breaking it (doesn't add an extra done day)
            pass
        else:
            break
        d -= dt.timedelta(days=1)
    return n


def habits_state(db: Database) -> list[dict[str, Any]]:
    t = db.today().isoformat()
    out = []
    for hid, name in db.execute("SELECT id, name FROM habits WHERE active=1"):
        done_today = bool(
            db.execute("SELECT 1 FROM habit_log WHERE habit_id=? AND day=?", (hid, t)).fetchone()
        )
        frozen_today = bool(
            db.execute("SELECT 1 FROM habit_freezes WHERE habit_id=? AND day=?", (hid, t)).fetchone()
        )
        out.append(
            {
                "id": hid,
                "name": name,
                "streak": streak(db, hid),
                "done_today": done_today,
                "frozen_today": frozen_today,
            }
        )
    return out


def study_totals(db: Database, days: int = 7) -> dict[str, int]:
    since = (db.today() - dt.timedelta(days=days - 1)).isoformat()
    return dict(
        db.execute(
            "SELECT topic, SUM(minutes) FROM study_log WHERE day>=? GROUP BY topic", (since,)
        ).fetchall()
    )


def projects_rows(db: Database) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT name, area, status, updated FROM projects WHERE active=1 ORDER BY area, name"
    ).fetchall()


async def fetch_arxiv(query: str, n: int = 5) -> str:
    url = "http://export.arxiv.org/api/query?" + urllib.parse.urlencode(
        {"search_query": f"all:{query}", "max_results": n, "sortBy": "submittedDate", "sortOrder": "descending"}
    )
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(url)
        resp.raise_for_status()
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(resp.content)
    res = []
    for e in root.findall("a:entry", ns):
        g = lambda t: " ".join((e.findtext(f"a:{t}", "", ns)).split())
        res.append(
            {
                "title": g("title"),
                "published": g("published")[:10],
                "link": g("id"),
                "authors": [a.findtext("a:name", "", ns) for a in e.findall("a:author", ns)][:4],
                "abstract": g("summary")[:500],
            }
        )
    return json.dumps(res) if res else "No results."


TOOLS: list[dict[str, Any]] = [
    tool_def(
        "set_project",
        "Create/update a project: its area and 'where I left off' status. active=false archives it.",
        obj({"name": S, "area": S, "status": S, "active": B}, ["name"]),
    ),
    tool_def("list_projects", "Active projects with area, last status and when updated.", obj({})),
    tool_def("add_habit", "Start tracking a daily habit.", obj({"name": S}, ["name"])),
    tool_def("remove_habit", "Stop tracking a habit.", obj({"name": S}, ["name"])),
    tool_def(
        "log_habit",
        "Mark a habit done today (or on day YYYY-MM-DD). Returns streak and XP earned.",
        obj({"name": S, "day": S}, ["name"]),
    ),
    tool_def("habit_status", "All habits with current streak and whether done today.", obj({})),
    tool_def(
        "log_study",
        "Log a study/deep-work session: topic, minutes, optional focus_score (1-5). Awards Research/Learning XP.",
        obj({"topic": S, "minutes": I, "focus_score": I}, ["topic", "minutes"]),
    ),
    tool_def("study_summary", "Minutes studied per topic over the last N days (default 7).", obj({"days": I})),
    tool_def(
        "search_arxiv",
        "Search arXiv papers. Returns titles, authors, dates, links, abstracts.",
        obj({"query": S, "max_results": I}, ["query"]),
    ),
]


async def _handle_set_project(a: dict[str, Any], ctx: ToolContext) -> str:
    row = ctx.db.execute("SELECT id FROM projects WHERE lower(name)=?", (a["name"].lower(),)).fetchone()
    now = ctx.db.today().isoformat()
    if row:
        for col in ("area", "status"):
            if col in a:
                ctx.db.execute(f"UPDATE projects SET {col}=? WHERE id=?", (a[col], row[0]))
        if "active" in a:
            ctx.db.execute("UPDATE projects SET active=? WHERE id=?", (int(a["active"]), row[0]))
        ctx.db.execute("UPDATE projects SET updated=? WHERE id=?", (now, row[0]))
    else:
        ctx.db.execute(
            "INSERT INTO projects(name, area, status, updated) VALUES(?,?,?,?)",
            (a["name"], a.get("area", ""), a.get("status", ""), now),
        )
    ctx.db.commit()
    return "Project saved"


async def _handle_list_projects(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(projects_rows(ctx.db))


async def _handle_add_habit(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.execute("INSERT INTO habits(name) VALUES(?)", (a["name"],))
    ctx.db.commit()
    return "Habit added"


async def _handle_remove_habit(a: dict[str, Any], ctx: ToolContext) -> str:
    h = find_habit(ctx.db, a["name"])
    if not h:
        return "No such habit."
    ctx.db.execute("UPDATE habits SET active=0 WHERE id=?", (h[0],))
    ctx.db.commit()
    return f"Removed {h[1]}"


async def _handle_log_habit(a: dict[str, Any], ctx: ToolContext) -> str:
    h = find_habit(ctx.db, a["name"])
    if not h:
        return "No such habit. Add it first with add_habit."
    day = a.get("day") or ctx.db.today().isoformat()
    already = ctx.db.execute(
        "SELECT 1 FROM habit_log WHERE habit_id=? AND day=?", (h[0], day)
    ).fetchone()
    ctx.db.execute("INSERT OR IGNORE INTO habit_log VALUES(?,?)", (h[0], day))
    ctx.db.commit()
    st = streak(ctx.db, h[0])
    xp_info = None
    if not already:
        bonus = 15 if st in (7, 14, 30, 60, 100) else 0
        xp_info = award_xp(ctx.db, "Health", 15 + bonus, f"Habit: {h[1]} (streak {st}d)")
    return json.dumps({"habit": h[1], "day": day, "streak": st, "xp": xp_info})


async def _handle_habit_status(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(habits_state(ctx.db))


async def _handle_log_study(a: dict[str, Any], ctx: ToolContext) -> str:
    mins = max(1, int(a["minutes"]))
    focus = max(0, min(5, int(a.get("focus_score", 0))))
    ctx.db.execute(
        "INSERT INTO study_log(topic, minutes, day, created_at, focus_score) VALUES(?,?,?,?,?)",
        (a["topic"], mins, ctx.db.today().isoformat(), ctx.db.now_iso(), focus),
    )
    ctx.db.commit()
    xp_amt = max(10, min(80, int(round(mins / 3))))
    xp_info = award_xp(ctx.db, "Research", xp_amt, f"Deep work: {a['topic']} ({mins}m)")
    return json.dumps({"logged": a["topic"], "minutes": mins, "focus_score": focus, "xp": xp_info})


async def _handle_study_summary(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(study_totals(ctx.db, a.get("days", 7)))


async def _handle_search_arxiv(a: dict[str, Any], ctx: ToolContext) -> str:
    return await fetch_arxiv(a["query"], a.get("max_results", 5))


HANDLERS = {
    "set_project": _handle_set_project,
    "list_projects": _handle_list_projects,
    "add_habit": _handle_add_habit,
    "remove_habit": _handle_remove_habit,
    "log_habit": _handle_log_habit,
    "habit_status": _handle_habit_status,
    "log_study": _handle_log_study,
    "study_summary": _handle_study_summary,
    "search_arxiv": _handle_search_arxiv,
}
