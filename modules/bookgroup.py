from __future__ import annotations

import html
import json
from typing import Any

from modules.common import I, S, STRS, ToolContext, obj, tg_tag, tool_def

ADMIN_ONLY = {"set_book", "mention_members"}

TOOLS: list[dict[str, Any]] = [
    tool_def("save_progress", "Save the book page of the user who is talking (group).", obj({"page": I}, ["page"])),
    tool_def("set_book", "Set the group's current book (admin only).", obj({"title": S, "total_pages": I}, ["title"])),
    tool_def("get_group_status", "Every group member's current page and the book info.", obj({})),
    tool_def(
        "mention_members",
        "Post a message in the group tagging all members or only the named ones (admin only).",
        obj({"message": S, "names": STRS}, ["message"]),
    ),
]


async def _handle_save_progress(a: dict[str, Any], ctx: ToolContext) -> str:
    ctx.db.execute(
        "INSERT INTO members(chat_id, user_id, name, page) VALUES(?,?,?,?) "
        "ON CONFLICT(chat_id, user_id) DO UPDATE SET page=excluded.page, name=excluded.name",
        (ctx.chat_id, ctx.user_id, ctx.user_name, a["page"]),
    )
    ctx.db.commit()
    return f"Saved page {a['page']}"


async def _handle_set_book(a: dict[str, Any], ctx: ToolContext) -> str:
    if ctx.user_id not in ctx.cfg.admin_ids:
        return "Refused: admin only."
    ctx.db.execute(
        "INSERT OR REPLACE INTO book VALUES(?,?,?)", (ctx.chat_id, a["title"], a.get("total_pages"))
    )
    ctx.db.commit()
    return "Book set"


async def _handle_get_group_status(a: dict[str, Any], ctx: ToolContext) -> str:
    rows = ctx.db.execute("SELECT name, page FROM members WHERE chat_id=?", (ctx.chat_id,)).fetchall()
    book = ctx.db.execute("SELECT title, total_pages FROM book WHERE chat_id=?", (ctx.chat_id,)).fetchone()
    return json.dumps({"book": book, "members": rows})


async def _handle_mention_members(a: dict[str, Any], ctx: ToolContext) -> str:
    if ctx.user_id not in ctx.cfg.admin_ids:
        return "Refused: admin only."
    rows = ctx.db.execute("SELECT user_id, name FROM members WHERE chat_id=?", (ctx.chat_id,)).fetchall()
    wanted = [n.lower() for n in a.get("names", [])]
    rows = [r for r in rows if not wanted or r[1].lower() in wanted]
    await ctx.bot.send_message(
        ctx.chat_id,
        " ".join(tg_tag(*r) for r in rows) + "\n" + html.escape(a["message"]),
        parse_mode="HTML",
    )
    return f"Mentioned {len(rows)} people"


HANDLERS = {
    "save_progress": _handle_save_progress,
    "set_book": _handle_set_book,
    "get_group_status": _handle_get_group_status,
    "mention_members": _handle_mention_members,
}
