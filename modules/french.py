from __future__ import annotations

import datetime as dt
import json
from typing import Any

from db import Database
from modules.common import I, N, S, ToolContext, obj, tool_def
from modules.rewards import award_xp

TCF_PILLARS = ["CO", "CE", "EE", "EO", "vocab", "grammar"]


def french_status_data(db: Database) -> dict[str, Any]:
    today_iso = db.today().isoformat()
    since_7 = (db.today() - dt.timedelta(days=6)).isoformat()
    since_30 = (db.today() - dt.timedelta(days=29)).isoformat()

    mins_7 = dict(
        db.execute(
            "SELECT pillar, SUM(minutes) FROM french_practice WHERE day >= ? GROUP BY pillar",
            (since_7,),
        ).fetchall()
    )
    mins_30 = dict(
        db.execute(
            "SELECT pillar, SUM(minutes) FROM french_practice WHERE day >= ? GROUP BY pillar",
            (since_30,),
        ).fetchall()
    )
    total_7 = sum(mins_7.values())
    total_30 = sum(mins_30.values())

    # Identify most neglected core TCF pillar (CO/CE/EE/EO) over last 7 days
    core_counts = {p: int(mins_7.get(p, 0)) for p in ("CO", "CE", "EE", "EO")}
    recommended_pillar = min(core_counts, key=lambda k: core_counts[k])

    due_vocab = int(
        db.execute(
            "SELECT COUNT(*) FROM french_vocab WHERE next_review <= ?", (today_iso,)
        ).fetchone()[0]
        or 0
    )
    total_vocab = int(db.execute("SELECT COUNT(*) FROM french_vocab").fetchone()[0] or 0)

    latest_mock = db.execute(
        "SELECT day, co_score, ce_score, ee_score, eo_score, overall_cefr, weakest_area, notes "
        "FROM tcf_mocks ORDER BY id DESC LIMIT 1"
    ).fetchone()
    mock_dict = None
    if latest_mock:
        mock_dict = {
            "day": latest_mock[0],
            "CO": latest_mock[1],
            "CE": latest_mock[2],
            "EE": latest_mock[3],
            "EO": latest_mock[4],
            "overall_cefr": latest_mock[5],
            "weakest_area": latest_mock[6],
            "notes": latest_mock[7],
        }

    # Practice streak (consecutive days with any French practice)
    days_done = {r[0] for r in db.execute("SELECT DISTINCT day FROM french_practice")}
    d = db.today()
    if d.isoformat() not in days_done:
        d -= dt.timedelta(days=1)
    st = 0
    while d.isoformat() in days_done:
        st += 1
        d -= dt.timedelta(days=1)

    current_level = db.get_state("french_level", "Mid-A2")
    target_date = db.get_state("tcf_target_date", "")

    return {
        "current_level": current_level,
        "target_level": "B2 (TCF NCLC 7+)",
        "tcf_target_date": target_date,
        "practice_streak_days": st,
        "minutes_last_7d": total_7,
        "minutes_last_30d": total_30,
        "by_pillar_7d": {p: int(mins_7.get(p, 0)) for p in TCF_PILLARS if mins_7.get(p)},
        "core_tcf_7d": core_counts,
        "recommended_pillar_today": recommended_pillar,
        "vocab_total": total_vocab,
        "vocab_due_today": due_vocab,
        "latest_tcf_mock": mock_dict,
    }


TOOLS: list[dict[str, Any]] = [
    tool_def(
        "french_status",
        "Get the owner's French TCF B2 dashboard: current level, practice streak, minutes per TCF pillar "
        "(CO listening, CE reading, EE writing, EO speaking), weakest pillar to train today, vocab due, and latest mock scores.",
        obj({}),
    ),
    tool_def(
        "log_french_practice",
        "Log a French study or practice session (including voice-note EO speaking or EE writing drills done right in chat!). "
        "pillar: CO (listening), CE (reading), EE (writing), EO (speaking), vocab, grammar. Awards French XP.",
        obj(
            {
                "pillar": {"type": "string", "enum": TCF_PILLARS},
                "minutes": I,
                "cefr_est": S,
                "score_pct": N,
                "notes": S,
            },
            ["pillar", "minutes"],
        ),
    ),
    tool_def(
        "set_french_profile",
        "Update the owner's current French CEFR level (e.g. 'Mid-A2', 'High-A2', 'B1', 'B1+', 'B2') and optional TCF exam target date (YYYY-MM-DD).",
        obj({"current_level": S, "tcf_target_date": S}),
    ),
    tool_def(
        "add_french_vocab",
        "Save a French word, B2 connector (e.g. 'en revanche', 'bien que + subjonctif'), or TCF expression into spaced repetition flashcards.",
        obj({"term": S, "meaning": S, "example": S, "category": S}, ["term", "meaning"]),
    ),
    tool_def(
        "get_due_french_vocab",
        "Fetch up to N French flashcards due for spaced-repetition review today (default 8).",
        obj({"limit": I}),
    ),
    tool_def(
        "grade_french_vocab",
        "Grade a reviewed French flashcard using SM-2 spaced repetition: rating = 'again', 'hard', 'good', or 'easy'. Awards French XP.",
        obj({"id": I, "rating": {"type": "string", "enum": ["again", "hard", "good", "easy"]}}, ["id", "rating"]),
    ),
    tool_def(
        "log_tcf_mock",
        "Log a TCF mock/diagnostic result across CO, CE, EE, EO (e.g. 'A2', 'B1', 'B2' or numeric scores like '420/699' / '11/20'). Awards +40 French XP.",
        obj(
            {
                "co_score": S,
                "ce_score": S,
                "ee_score": S,
                "eo_score": S,
                "overall_cefr": S,
                "weakest_area": S,
                "notes": S,
            }
        ),
    ),
]


async def _handle_french_status(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(french_status_data(ctx.db))


async def _handle_log_practice(a: dict[str, Any], ctx: ToolContext) -> str:
    mins = max(1, int(a["minutes"]))
    pillar = a["pillar"]
    cefr = a.get("cefr_est", "")
    ctx.db.execute(
        "INSERT INTO french_practice(day, pillar, minutes, cefr_est, score_pct, notes, created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (ctx.db.today().isoformat(), pillar, mins, cefr, float(a.get("score_pct", 0.0)), a.get("notes", ""), ctx.db.now_iso()),
    )
    ctx.db.commit()
    xp_amt = max(10, min(60, int(round(mins / 2)) + 5))
    xp = award_xp(ctx.db, "French", xp_amt, f"French {pillar} ({mins}m)")
    st = french_status_data(ctx.db)
    return json.dumps({"logged": pillar, "minutes": mins, "cefr_est": cefr, "xp": xp, "streak_days": st["practice_streak_days"]})


async def _handle_set_profile(a: dict[str, Any], ctx: ToolContext) -> str:
    if a.get("current_level"):
        ctx.db.set_state("french_level", a["current_level"].strip())
    if a.get("tcf_target_date") is not None:
        ctx.db.set_state("tcf_target_date", a["tcf_target_date"].strip())
    return json.dumps(french_status_data(ctx.db))


async def _handle_add_vocab(a: dict[str, Any], ctx: ToolContext) -> str:
    existing = ctx.db.execute(
        "SELECT id FROM french_vocab WHERE lower(term)=lower(?)", (a["term"].strip(),)
    ).fetchone()
    if existing:
        return f"'{a['term']}' is already in your vocab deck (#{existing[0]})."
    cur = ctx.db.execute(
        "INSERT INTO french_vocab(term, meaning, example, category, next_review, created_at) VALUES(?,?,?,?,?,?)",
        (
            a["term"].strip(),
            a["meaning"].strip(),
            a.get("example", "").strip(),
            a.get("category", "general").strip(),
            ctx.db.today().isoformat(),
            ctx.db.now_iso(),
        ),
    )
    ctx.db.commit()
    return json.dumps({"vocab_id": cur.lastrowid, "term": a["term"], "meaning": a["meaning"]})


async def _handle_due_vocab(a: dict[str, Any], ctx: ToolContext) -> str:
    lim = min(20, max(1, int(a.get("limit", 8))))
    rows = ctx.db.execute(
        "SELECT id, term, meaning, example, category, interval_days, reps FROM french_vocab "
        "WHERE next_review <= ? ORDER BY next_review ASC, id ASC LIMIT ?",
        (ctx.db.today().isoformat(), lim),
    ).fetchall()
    if not rows:
        return "No flashcards due today! Great job staying on top of reviews."
    return json.dumps(
        [
            {"id": r[0], "term": r[1], "meaning": r[2], "example": r[3], "category": r[4], "interval_days": r[5], "reps": r[6]}
            for r in rows
        ]
    )


async def _handle_grade_vocab(a: dict[str, Any], ctx: ToolContext) -> str:
    row = ctx.db.execute(
        "SELECT id, term, interval_days, ease, reps FROM french_vocab WHERE id=?", (a["id"],)
    ).fetchone()
    if not row:
        return "Vocab card not found."
    vid, term, interval, ease, reps = row
    rating = a["rating"]
    if rating == "again":
        reps = 0
        interval = 1
        ease = max(1.3, ease - 0.2)
    elif rating == "hard":
        reps += 1
        interval = max(1, int(round(interval * 1.2)))
        ease = max(1.3, ease - 0.15)
    elif rating == "good":
        reps += 1
        interval = 1 if reps == 1 else (3 if reps == 2 else int(round(interval * ease)))
    else:  # easy
        reps += 1
        interval = 4 if reps == 1 else int(round(interval * ease * 1.3))
        ease = min(3.0, ease + 0.15)
    nxt = (ctx.db.today() + dt.timedelta(days=interval)).isoformat()
    ctx.db.execute(
        "UPDATE french_vocab SET interval_days=?, ease=?, reps=?, next_review=? WHERE id=?",
        (interval, round(ease, 2), reps, nxt, vid),
    )
    ctx.db.commit()
    xp = award_xp(ctx.db, "French", 5, f"Vocab review: {term}")
    return json.dumps({"id": vid, "term": term, "next_review": nxt, "interval_days": interval, "xp": xp})


async def _handle_log_tcf_mock(a: dict[str, Any], ctx: ToolContext) -> str:
    cur = ctx.db.execute(
        "INSERT INTO tcf_mocks(day, co_score, ce_score, ee_score, eo_score, overall_cefr, weakest_area, notes, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (
            ctx.db.today().isoformat(),
            a.get("co_score", ""),
            a.get("ce_score", ""),
            a.get("ee_score", ""),
            a.get("eo_score", ""),
            a.get("overall_cefr", ""),
            a.get("weakest_area", ""),
            a.get("notes", ""),
            ctx.db.now_iso(),
        ),
    )
    if a.get("overall_cefr"):
        ctx.db.set_state("french_level", a["overall_cefr"].strip())
    ctx.db.commit()
    xp = award_xp(ctx.db, "French", 40, f"TCF mock completed ({a.get('overall_cefr') or 'check'})")
    return json.dumps({"mock_id": cur.lastrowid, "xp": xp, "status": french_status_data(ctx.db)})


HANDLERS = {
    "french_status": _handle_french_status,
    "log_french_practice": _handle_log_practice,
    "set_french_profile": _handle_set_profile,
    "add_french_vocab": _handle_add_vocab,
    "get_due_french_vocab": _handle_due_vocab,
    "grade_french_vocab": _handle_grade_vocab,
    "log_tcf_mock": _handle_log_tcf_mock,
}
