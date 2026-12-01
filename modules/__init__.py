from __future__ import annotations

from typing import Any, Awaitable, Callable

from modules import bookgroup, dayplan, finance, food, french, goals, learning, planner, projects, rewards, skills, videos
from modules.common import ToolContext

HandlerFn = Callable[[dict[str, Any], ToolContext], Awaitable[str]]

ALL_MODULES = (bookgroup, planner, dayplan, projects, rewards, learning, food, finance, videos, skills, goals, french)

TOOL_DEFS: dict[str, dict[str, Any]] = {}
TOOL_ORDER: list[str] = []
HANDLERS: dict[str, HandlerFn] = {}

for _mod in ALL_MODULES:
    for _t in _mod.TOOLS:
        _name = _t["function"]["name"]
        TOOL_DEFS[_name] = _t
        TOOL_ORDER.append(_name)
    HANDLERS.update(_mod.HANDLERS)
