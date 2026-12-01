from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from db import Database
from modules.common import B, I, N, S, STRS, ToolContext, obj, tool_def
from modules.rewards import award_xp

STAGES = ["idea", "outline", "script", "film", "edit", "publish", "published", "archived"]
STAGE_XP = {
    "idea": 5,
    "outline": 15,
    "script": 30,
    "film": 45,
    "edit": 45,
    "publish": 20,
    "published": 100,
}
SCRIPT_SECTION_ORDER = [
    ("angle", "Core Angle & Viewer Promise"),
    ("hook", "Hook (0:00-0:15)"),
    ("setup", "Setup & Stakes"),
    ("body", "Main Body"),
    ("body_1", "Beat 1"),
    ("body_2", "Beat 2"),
    ("body_3", "Beat 3"),
    ("body_4", "Beat 4"),
    ("outro", "Outro & CTA"),
    ("broll", "B-Roll & Visual Cues"),
]


def extract_gdoc_id(url_or_id: str) -> str:
    s = url_or_id.strip()
    m = re.search(r"/document/d/([a-zA-Z0-9_-]+)", s)
    if m:
        return m.group(1)
    return s


def _load_script_sections(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def compile_script_markdown(db: Database, video_id: int) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT id, title, platform, stage, hook, outline, script_notes, shot_list, "
        "COALESCE(script_json, '{}'), COALESCE(google_doc_id, '') FROM videos WHERE id=?",
        (video_id,),
    ).fetchone()
    if not row:
        return None
    vid, title, platform, stage, hook, outline, notes, shot_list, script_json, gdoc_id = row
    sections = _load_script_sections(script_json)

    # Include legacy hook/notes/shot_list cleanly if structured sections haven't set them yet
    if hook and "hook" not in sections:
        sections["hook"] = hook
    if notes and "body" not in sections and not any(k.startswith("body_") for k in sections):
        sections["body"] = notes
    if shot_list and "broll" not in sections:
        sections["broll"] = shot_list

    spoken_text_parts: list[str] = []
    md_lines: list[str] = [f"# {title}", f"*Platform: {platform} | Stage: {stage}*", ""]
    if outline:
        md_lines += ["## Outline", outline, ""]

    seen: set[str] = set()
    for key, label in SCRIPT_SECTION_ORDER:
        val = sections.get(key, "").strip()
        if val:
            seen.add(key)
            md_lines += [f"## {label}", val, ""]
            if key not in ("angle", "broll"):
                spoken_text_parts.append(val)

    for key, val in sections.items():
        if key not in seen and str(val).strip():
            md_lines += [f"## {key.replace('_', ' ').title()}", str(val).strip(), ""]
            spoken_text_parts.append(str(val).strip())

    spoken_words = len(" ".join(spoken_text_parts).split())
    est_seconds = int(round(spoken_words / 145.0 * 60)) if spoken_words else 0
    mins, secs = divmod(est_seconds, 60)
    duration_str = f"~{mins}m {secs:02d}s" if est_seconds else "0m 00s"

    md_lines.insert(2, f"*Spoken words: {spoken_words} ({duration_str} at 145 wpm)*")
    slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")[:40] or f"video_{vid}"
    return {
        "video_id": vid,
        "title": title,
        "filename": f"script_{vid}_{slug}.md",
        "spoken_words": spoken_words,
        "est_duration": duration_str,
        "sections_present": list(sections.keys()),
        "google_doc_id": gdoc_id,
        "markdown": "\n".join(md_lines).strip() + "\n",
    }


def _gdoc_service(sa_file: str):
    if not sa_file:
        raise RuntimeError(
            "Google Docs sync is not configured yet. Set GOOGLE_SERVICE_ACCOUNT_FILE in .env, "
            "install google-api-python-client + google-auth, and share ONLY the specific Google Doc with your service account email."
        )
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
    except ImportError as ex:
        raise RuntimeError(
            "Install Google Docs packages first: pip install google-api-python-client google-auth"
        ) from ex
    creds = service_account.Credentials.from_service_account_file(
        sa_file, scopes=["https://www.googleapis.com/auth/documents"]
    )
    return build("docs", "v1", credentials=creds, cache_discovery=False)


def _read_gdoc_sync(sa_file: str, doc_id: str) -> str:
    svc = _gdoc_service(sa_file)
    doc = svc.documents().get(documentId=doc_id).execute()
    out: list[str] = []
    for elem in doc.get("body", {}).get("content", []):
        para = elem.get("paragraph")
        if not para:
            continue
        line = "".join(r.get("textRun", {}).get("content", "") for r in para.get("elements", []))
        if line:
            out.append(line)
    return "".join(out).strip()


def _write_gdoc_sync(sa_file: str, doc_id: str, text: str, mode: str = "replace") -> str:
    svc = _gdoc_service(sa_file)
    doc = svc.documents().get(documentId=doc_id).execute()
    body_elems = doc.get("body", {}).get("content", [])
    end_idx = body_elems[-1].get("endIndex", 1) if body_elems else 1

    requests: list[dict[str, Any]] = []
    if mode == "replace" and end_idx > 2:
        requests.append({"deleteContentRange": {"range": {"startIndex": 1, "endIndex": end_idx - 1}}})
        requests.append({"insertText": {"location": {"index": 1}, "text": text}})
    else:
        insert_at = max(1, end_idx - 1)
        prefix = "\n\n" if end_idx > 2 else ""
        requests.append({"insertText": {"location": {"index": insert_at}, "text": prefix + text}})

    svc.documents().batchUpdate(documentId=doc_id, body={"requests": requests}).execute()
    return f"Synced script to Google Doc ({mode}) — https://docs.google.com/document/d/{doc_id}/edit"


def pipeline_data(db: Database, include_published: bool = False) -> dict[str, Any]:
    if include_published:
        rows = db.execute(
            "SELECT id, title, platform, stage, hook, target_publish, published_day, views, likes, retention_pct, updated_at "
            "FROM videos WHERE stage != 'archived' ORDER BY id DESC"
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id, title, platform, stage, hook, target_publish, published_day, views, likes, retention_pct, updated_at "
            "FROM videos WHERE stage NOT IN ('published', 'archived') ORDER BY id DESC"
        ).fetchall()

    by_stage: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        item = {
            "id": r[0],
            "title": r[1],
            "platform": r[2],
            "stage": r[3],
            "hook": r[4],
            "target_publish": r[5],
            "published_day": r[6],
            "views": r[7],
            "likes": r[8],
            "retention_pct": r[9],
            "updated_at": r[10],
        }
        by_stage.setdefault(r[3], []).append(item)

    counts = {s: len(by_stage.get(s, [])) for s in STAGES if s in by_stage}
    return {"counts": counts, "pipeline": by_stage}


def video_studio_stats(db: Database) -> dict[str, Any]:
    active = pipeline_data(db, include_published=False)
    pub_rows = db.execute(
        "SELECT id, title, platform, published_day, views, likes, retention_pct, retro_notes "
        "FROM videos WHERE stage='published' ORDER BY published_day DESC, id DESC LIMIT 10"
    ).fetchall()
    published = [
        {
            "id": r[0],
            "title": r[1],
            "platform": r[2],
            "published_day": r[3],
            "views": r[4],
            "likes": r[5],
            "retention_pct": r[6],
            "retro_notes": r[7],
        }
        for r in pub_rows
    ]
    avg_views = round(sum(v["views"] for v in published) / len(published), 1) if published else 0.0
    ret_vals = [v["retention_pct"] for v in published if v["retention_pct"]]
    avg_ret = round(sum(ret_vals) / len(ret_vals), 1) if ret_vals else None
    return {
        "active_counts": active["counts"],
        "total_in_progress": sum(active["counts"].values()),
        "published_count": len(published),
        "avg_views": avg_views,
        "avg_retention_pct": avg_ret,
        "recent_published": published[:5],
    }


TOOLS: list[dict[str, Any]] = [
    tool_def(
        "add_video_idea",
        "Capture a new video idea into the #Videos studio pipeline. Awards +5 Videos XP.",
        obj(
            {
                "title": S,
                "platform": {"type": "string", "enum": ["YouTube", "Shorts", "TikTok", "Reels", "Other"]},
                "hook": S,
                "outline": S,
                "target_publish": S,
            },
            ["title"],
        ),
    ),
    tool_def(
        "update_video",
        "Update a video's title, platform, stage (idea/outline/script/film/edit/publish/published/archived), "
        "hook, outline, script_notes, shot_list, or target_publish (YYYY-MM-DD). Automatically awards milestone Videos XP when advancing stages!",
        obj(
            {
                "id": I,
                "title": S,
                "platform": S,
                "stage": {"type": "string", "enum": STAGES},
                "hook": S,
                "outline": S,
                "script_notes": S,
                "shot_list": S,
                "target_publish": S,
            },
            ["id"],
        ),
    ),
    tool_def(
        "list_videos",
        "Show the video production pipeline grouped by stage (idea -> outline -> script -> film -> edit -> publish).",
        obj({"include_published": B}),
    ),
    tool_def(
        "get_video_details",
        "Get the full creative brief for a video by id: hook, outline, script notes, shot list, target date, and retro.",
        obj({"id": I}, ["id"]),
    ),
    tool_def(
        "schedule_video_steps",
        "Turn a video's next production steps (e.g. 'Write 3 hooks', 'Film A-roll', 'Rough cut') into concrete tasks "
        "in the owner's Daily HQ todos (area='Videos', project=video title) so filming & editing actually happen.",
        obj({"video_id": I, "steps": STRS, "due_local": S, "effort_min_each": I}, ["video_id", "steps"]),
    ),
    tool_def(
        "log_video_retro",
        "Log post-publish performance (views, likes, retention_pct) and lessons learned for a video. Marks it published if needed and awards Videos XP.",
        obj(
            {
                "video_id": I,
                "views": I,
                "likes": I,
                "retention_pct": N,
                "retro_notes": S,
            },
            ["video_id"],
        ),
    ),
    tool_def(
        "video_studio_summary",
        "Overview of your Video Studio: counts per stage, published count, avg views/retention, and recent published videos.",
        obj({}),
    ),
    tool_def(
        "save_script_section",
        "Save or refine ONE section of a video's script during guided co-writing without erasing other sections. "
        "Recommended section names: angle, hook, setup, body_1, body_2, body_3, outro, broll (or any custom beat name). "
        "Returns word count & estimated spoken duration.",
        obj({"video_id": I, "section": S, "content": S}, ["video_id", "section", "content"]),
    ),
    tool_def(
        "export_video_script",
        "Compile a video's complete script (with word count & spoken duration estimate) and send it right in Telegram as a downloadable .md file.",
        obj({"video_id": I}, ["video_id"]),
    ),
    tool_def(
        "link_video_gdoc",
        "Link a specific Google Doc URL or document ID to a video so Remy can read/write that doc (owner shares ONLY that doc with Remy's service account).",
        obj({"video_id": I, "doc_url_or_id": S}, ["video_id", "doc_url_or_id"]),
    ),
    tool_def(
        "read_video_gdoc",
        "Read the current contents of the Google Doc linked to a video so you and the owner can co-write back and forth.",
        obj({"video_id": I}, ["video_id"]),
    ),
    tool_def(
        "sync_script_to_gdoc",
        "Write the video's compiled script straight into its linked Google Doc. mode: 'replace' (clean overwrite) or 'append' (add to end).",
        obj({"video_id": I, "mode": {"type": "string", "enum": ["replace", "append"]}}, ["video_id"]),
    ),
]


async def _handle_add_video_idea(a: dict[str, Any], ctx: ToolContext) -> str:
    now = ctx.db.now_iso()
    cur = ctx.db.execute(
        "INSERT INTO videos(title, platform, stage, hook, outline, target_publish, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            a["title"].strip(),
            a.get("platform", "YouTube"),
            "idea",
            a.get("hook", ""),
            a.get("outline", ""),
            a.get("target_publish", ""),
            now,
            now,
        ),
    )
    ctx.db.commit()
    xp_info = award_xp(ctx.db, "Videos", STAGE_XP["idea"], f"Video idea: {a['title'][:40]}")
    return json.dumps({"video_id": cur.lastrowid, "title": a["title"], "stage": "idea", "xp": xp_info})


async def _handle_update_video(a: dict[str, Any], ctx: ToolContext) -> str:
    row = ctx.db.execute("SELECT id, title, stage FROM videos WHERE id=?", (a["id"],)).fetchone()
    if not row:
        return "Video not found."
    vid, old_title, old_stage = row

    for col in ("title", "platform", "stage", "hook", "outline", "script_notes", "shot_list", "target_publish"):
        if col in a:
            ctx.db.execute(f"UPDATE videos SET {col}=? WHERE id=?", (a[col], vid))
    ctx.db.execute("UPDATE videos SET updated_at=? WHERE id=?", (ctx.db.now_iso(), vid))

    xp_info = None
    new_stage = a.get("stage")
    if new_stage and new_stage != old_stage:
        if new_stage == "published":
            ctx.db.execute("UPDATE videos SET published_day=? WHERE id=?", (ctx.db.today().isoformat(), vid))
        if new_stage in STAGE_XP and STAGES.index(new_stage) > STAGES.index(old_stage):
            xp_info = award_xp(
                ctx.db,
                "Videos",
                STAGE_XP[new_stage],
                f"Video '{a.get('title', old_title)[:35]}' -> {new_stage}",
            )
    ctx.db.commit()
    return json.dumps(
        {
            "video_id": vid,
            "title": a.get("title", old_title),
            "stage": new_stage or old_stage,
            "xp": xp_info,
        }
    )


async def _handle_list_videos(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(pipeline_data(ctx.db, bool(a.get("include_published", False))))


async def _handle_get_video_details(a: dict[str, Any], ctx: ToolContext) -> str:
    r = ctx.db.execute(
        "SELECT id, title, platform, stage, hook, outline, script_notes, shot_list, target_publish, "
        "published_day, views, likes, retention_pct, retro_notes, created_at, updated_at "
        "FROM videos WHERE id=?",
        (a["id"],),
    ).fetchone()
    if not r:
        return "Video not found."
    keys = (
        "id", "title", "platform", "stage", "hook", "outline", "script_notes", "shot_list",
        "target_publish", "published_day", "views", "likes", "retention_pct", "retro_notes",
        "created_at", "updated_at",
    )
    return json.dumps(dict(zip(keys, r)))


async def _handle_schedule_video_steps(a: dict[str, Any], ctx: ToolContext) -> str:
    row = ctx.db.execute("SELECT title FROM videos WHERE id=?", (a["video_id"],)).fetchone()
    if not row:
        return "Video not found."
    title = row[0]
    due = a.get("due_local", "")
    eff = int(a.get("effort_min_each", 25))
    now_iso = ctx.db.now_iso()
    created = []
    for idx, step in enumerate(a["steps"]):
        cur = ctx.db.execute(
            "INSERT INTO todos(user_id, text, due, priority, area, project, created_at, effort_min, is_mit) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (ctx.user_id, step, due if idx == 0 else "", 2, "Videos", title, now_iso, eff, 0),
        )
        created.append(f"#{cur.lastrowid} {step}")
    ctx.db.commit()
    return f"Scheduled {len(created)} Daily HQ tasks for '{title}': " + "; ".join(created)


async def _handle_log_video_retro(a: dict[str, Any], ctx: ToolContext) -> str:
    row = ctx.db.execute("SELECT id, title, stage FROM videos WHERE id=?", (a["video_id"],)).fetchone()
    if not row:
        return "Video not found."
    vid, title, stage = row
    for col in ("views", "likes", "retention_pct", "retro_notes"):
        if col in a:
            ctx.db.execute(f"UPDATE videos SET {col}=? WHERE id=?", (a[col], vid))
    if stage != "published":
        ctx.db.execute(
            "UPDATE videos SET stage='published', published_day=? WHERE id=?",
            (ctx.db.today().isoformat(), vid),
        )
    ctx.db.execute("UPDATE videos SET updated_at=? WHERE id=?", (ctx.db.now_iso(), vid))
    ctx.db.commit()
    xp_info = award_xp(ctx.db, "Videos", 25, f"Video retro logged: {title[:35]}")
    return json.dumps({"video_id": vid, "title": title, "stage": "published", "xp": xp_info})


async def _handle_video_studio_summary(a: dict[str, Any], ctx: ToolContext) -> str:
    return json.dumps(video_studio_stats(ctx.db))


async def _handle_save_script_section(a: dict[str, Any], ctx: ToolContext) -> str:
    row = ctx.db.execute(
        "SELECT id, title, stage, COALESCE(script_json, '{}') FROM videos WHERE id=?",
        (a["video_id"],),
    ).fetchone()
    if not row:
        return "Video not found."
    vid, title, stage, raw_json = row
    sections = _load_script_sections(raw_json)
    sec_key = re.sub(r"[^a-z0-9_]+", "_", a["section"].strip().lower()).strip("_") or "body"
    sections[sec_key] = a["content"].strip()

    ctx.db.execute(
        "UPDATE videos SET script_json=?, updated_at=? WHERE id=?",
        (json.dumps(sections), ctx.db.now_iso(), vid),
    )
    if sec_key == "hook":
        ctx.db.execute("UPDATE videos SET hook=? WHERE id=?", (a["content"].strip()[:240], vid))
    if sec_key == "broll":
        ctx.db.execute("UPDATE videos SET shot_list=? WHERE id=?", (a["content"].strip(), vid))

    xp_info = None
    if stage in ("idea", "outline"):
        ctx.db.execute("UPDATE videos SET stage='script' WHERE id=?", (vid,))
        xp_info = award_xp(ctx.db, "Videos", STAGE_XP["script"], f"Started scripting '{title[:35]}'")
    else:
        xp_info = award_xp(ctx.db, "Videos", 10, f"Script section '{sec_key}' on '{title[:30]}'")
    ctx.db.commit()

    compiled = compile_script_markdown(ctx.db, vid)
    return json.dumps(
        {
            "video_id": vid,
            "section_saved": sec_key,
            "sections_present": compiled["sections_present"] if compiled else list(sections.keys()),
            "spoken_words": compiled["spoken_words"] if compiled else 0,
            "est_duration": compiled["est_duration"] if compiled else "0m 00s",
            "xp": xp_info,
        }
    )


async def _handle_export_video_script(a: dict[str, Any], ctx: ToolContext) -> str:
    compiled = compile_script_markdown(ctx.db, a["video_id"])
    if not compiled:
        return "Video not found."
    sent_note = "Compiled script ready."
    if ctx.send_doc_cb:
        caption = (
            f"🎬 {compiled['title']} — {compiled['spoken_words']} words ({compiled['est_duration']})"
        )
        sent_note = await ctx.send_doc_cb(compiled["markdown"].encode("utf-8"), compiled["filename"], caption)
    return json.dumps(
        {
            "video_id": compiled["video_id"],
            "filename": compiled["filename"],
            "spoken_words": compiled["spoken_words"],
            "est_duration": compiled["est_duration"],
            "delivery": sent_note,
            "preview": compiled["markdown"][:1200],
        }
    )


async def _handle_link_video_gdoc(a: dict[str, Any], ctx: ToolContext) -> str:
    row = ctx.db.execute("SELECT id, title FROM videos WHERE id=?", (a["video_id"],)).fetchone()
    if not row:
        return "Video not found."
    doc_id = extract_gdoc_id(a["doc_url_or_id"])
    ctx.db.execute(
        "UPDATE videos SET google_doc_id=?, updated_at=? WHERE id=?",
        (doc_id, ctx.db.now_iso(), a["video_id"]),
    )
    ctx.db.commit()
    return json.dumps(
        {
            "video_id": a["video_id"],
            "title": row[1],
            "google_doc_id": doc_id,
            "url": f"https://docs.google.com/document/d/{doc_id}/edit",
            "gdoc_sync_configured": bool(ctx.cfg.google_sa_file),
        }
    )


async def _handle_read_video_gdoc(a: dict[str, Any], ctx: ToolContext) -> str:
    row = ctx.db.execute(
        "SELECT COALESCE(google_doc_id, '') FROM videos WHERE id=?", (a["video_id"],)
    ).fetchone()
    if not row:
        return "Video not found."
    doc_id = row[0]
    if not doc_id:
        return "No Google Doc linked to this video yet. Use link_video_gdoc first."
    text = await asyncio.to_thread(_read_gdoc_sync, ctx.cfg.google_sa_file, doc_id)
    return text or "(Document is currently empty.)"


async def _handle_sync_script_to_gdoc(a: dict[str, Any], ctx: ToolContext) -> str:
    compiled = compile_script_markdown(ctx.db, a["video_id"])
    if not compiled:
        return "Video not found."
    doc_id = compiled["google_doc_id"]
    if not doc_id:
        return "No Google Doc linked to this video yet. Share a doc with Remy's service account and call link_video_gdoc first."
    mode = a.get("mode", "replace")
    msg = await asyncio.to_thread(_write_gdoc_sync, ctx.cfg.google_sa_file, doc_id, compiled["markdown"], mode)
    return json.dumps({"ok": True, "message": msg, "spoken_words": compiled["spoken_words"], "est_duration": compiled["est_duration"]})


HANDLERS = {
    "add_video_idea": _handle_add_video_idea,
    "update_video": _handle_update_video,
    "list_videos": _handle_list_videos,
    "get_video_details": _handle_get_video_details,
    "schedule_video_steps": _handle_schedule_video_steps,
    "log_video_retro": _handle_log_video_retro,
    "video_studio_summary": _handle_video_studio_summary,
    "save_script_section": _handle_save_script_section,
    "export_video_script": _handle_export_video_script,
    "link_video_gdoc": _handle_link_video_gdoc,
    "read_video_gdoc": _handle_read_video_gdoc,
    "sync_script_to_gdoc": _handle_sync_script_to_gdoc,
}
