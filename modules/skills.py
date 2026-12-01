from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from modules.common import S, STRS, ToolContext, obj, tool_def

MAX_SKILL_CHARS = 2000
MAX_INJECT_CHARS = 3000


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug[:48] or "custom_skill"


def _skills_root(skills_dir: str) -> Path:
    p = Path(skills_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _parse_skill_file(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    meta = {
        "slug": path.stem,
        "name": path.stem.replace("_", " ").title(),
        "rooms": ["dm"],
        "description": "",
        "updated": "",
        "body": raw.strip(),
    }
    if raw.startswith("---\n"):
        parts = raw.split("\n---\n", 1)
        if len(parts) == 2:
            header, body = parts[0][4:], parts[1]
            meta["body"] = body.strip()
            for line in header.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k, v = k.strip().lower(), v.strip()
                if k == "name" and v:
                    meta["name"] = v
                elif k == "description":
                    meta["description"] = v
                elif k == "updated":
                    meta["updated"] = v
                elif k == "rooms":
                    rooms = [r.strip().lower() for r in v.split(",") if r.strip()]
                    if rooms:
                        meta["rooms"] = rooms
    return meta


def load_all_skills(skills_dir: str) -> list[dict[str, Any]]:
    root = _skills_root(skills_dir)
    out = []
    for p in sorted(root.glob("*.md")):
        try:
            out.append(_parse_skill_file(p))
        except Exception:
            continue
    return out


def skills_prompt_block(skills_dir: str, mode: str) -> str:
    """Build a compact prompt block of skills relevant to the current room."""
    if mode == "group":
        return ""  # Never inject private playbooks into external book groups
    all_skills = load_all_skills(skills_dir)
    if not all_skills:
        return ""

    matched = [s for s in all_skills if mode in s["rooms"] or "all" in s["rooms"]]
    # Keep DM crisp & uncluttered: auto-inject only skills primarily aimed at DM (<= 1-2 short skills)
    if mode == "dm":
        matched = [s for s in matched if s["rooms"] == ["dm"] or s["slug"] == "daily_planning"]
    others = [s for s in all_skills if s not in matched]

    lines: list[str] = []
    budget = MAX_INJECT_CHARS
    if matched:
        lines.append("ACTIVE LIVING SKILLS (follow these learned playbooks; refine them when the owner teaches a better rule):")
        for s in matched:
            snippet = s["body"][:MAX_SKILL_CHARS]
            entry = f"### {s['name']} [{s['slug']}]\n{snippet}"
            if len(entry) <= budget:
                lines.append(entry)
                budget -= len(entry)
            else:
                lines.append(f"- [{s['slug']}] {s['name']}: {s['description']} (call read_skill to view)")

    if others:
        lines.append(
            "Other available skills (call read_skill if needed): "
            + ", ".join(f"{s['slug']} ({s['description'] or s['name']})" for s in others[:8])
        )
    return "\n\n".join(lines)


TOOLS: list[dict[str, Any]] = [
    tool_def(
        "list_skills",
        "List all of Remy's living markdown playbooks/skills (name, slug, rooms, description, last updated).",
        obj({}),
    ),
    tool_def(
        "read_skill",
        "Read the full markdown instructions of a living skill by slug or name.",
        obj({"name": S}, ["name"]),
    ),
    tool_def(
        "save_skill",
        "Create or refine a living skill playbook (skills/<slug>.md) when the owner teaches a reusable rule, "
        "style preference, or routine — or during the weekly review. Keep content concise and actionable (<= 2000 chars). "
        "rooms: list of rooms where it auto-loads, e.g. ['dm'], ['videos'], ['finance'], ['projects'], ['food'], or ['all'].",
        obj(
            {
                "name": S,
                "rooms": STRS,
                "description": S,
                "content": S,
            },
            ["name", "content"],
        ),
    ),
    tool_def(
        "delete_skill",
        "Delete an obsolete or unwanted living skill by slug or name.",
        obj({"name": S}, ["name"]),
    ),
]


async def _handle_list_skills(a: dict[str, Any], ctx: ToolContext) -> str:
    items = [
        {
            "slug": s["slug"],
            "name": s["name"],
            "rooms": s["rooms"],
            "description": s["description"],
            "updated": s["updated"],
        }
        for s in load_all_skills(ctx.cfg.skills_dir)
    ]
    return json.dumps(items)


async def _handle_read_skill(a: dict[str, Any], ctx: ToolContext) -> str:
    target = _slugify(a["name"])
    for s in load_all_skills(ctx.cfg.skills_dir):
        if s["slug"] == target or s["name"].lower() == a["name"].strip().lower():
            return json.dumps(s)
    return f"Skill '{a['name']}' not found."


async def _handle_save_skill(a: dict[str, Any], ctx: ToolContext) -> str:
    slug = _slugify(a["name"])
    root = _skills_root(ctx.cfg.skills_dir)
    path = root / f"{slug}.md"

    valid_rooms = {"dm", "finance", "videos", "food", "projects", "french", "visuals", "inbox", "all"}
    rooms = [r.strip().lower() for r in (a.get("rooms") or ["dm"]) if r.strip().lower() in valid_rooms]
    rooms = rooms or ["dm"]
    desc = (a.get("description") or "").strip()
    body = a["content"].strip()[:MAX_SKILL_CHARS]
    updated = ctx.db.today().isoformat()

    text = (
        "---\n"
        f"name: {a['name'].strip()}\n"
        f"rooms: {', '.join(rooms)}\n"
        f"description: {desc}\n"
        f"updated: {updated}\n"
        "---\n"
        f"{body}\n"
    )
    path.write_text(text, encoding="utf-8")
    return json.dumps({"saved": slug, "name": a["name"].strip(), "rooms": rooms, "updated": updated})


async def _handle_delete_skill(a: dict[str, Any], ctx: ToolContext) -> str:
    slug = _slugify(a["name"])
    path = _skills_root(ctx.cfg.skills_dir) / f"{slug}.md"
    if not path.exists():
        return f"Skill '{slug}' not found."
    path.unlink()
    return f"Deleted skill '{slug}'."


HANDLERS = {
    "list_skills": _handle_list_skills,
    "read_skill": _handle_read_skill,
    "save_skill": _handle_save_skill,
    "delete_skill": _handle_delete_skill,
}
