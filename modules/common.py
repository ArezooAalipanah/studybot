from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from config import Config
from db import Database


@dataclass
class ToolContext:
    db: Database
    cfg: Config
    chat_id: int
    thread_id: int
    user_id: int
    user_name: str
    bot: Any
    mode: str
    send_charts_cb: Callable[[str], Awaitable[str]] | None = None
    send_doc_cb: Callable[[bytes, str, str], Awaitable[str]] | None = None


S: dict[str, Any] = {"type": "string"}
I: dict[str, Any] = {"type": "integer"}
N: dict[str, Any] = {"type": "number"}
B: dict[str, Any] = {"type": "boolean"}
STRS: dict[str, Any] = {"type": "array", "items": S}
INTS: dict[str, Any] = {"type": "array", "items": I}


def obj(props: dict[str, Any], req: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(req)}


def tool_def(name: str, description: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": schema,
        },
    }


def tg_tag(uid: int, name: str) -> str:
    return f'<a href="tg://user?id={uid}">{html.escape(name)}</a>'
