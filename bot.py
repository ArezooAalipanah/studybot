from __future__ import annotations

import datetime as dt
import html
import io
import logging
import re
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from charts import generate_charts
from config import cfg
from db import Database
from llm import LLMClient
from modules import dayplan
from modules.common import ToolContext, tg_tag
from modules.finance import finance_summary_data
from modules.french import french_status_data
from modules.goals import income_opportunities_data, life_goals_data, weight_trend_data
from modules.learning import behavioral_insights, log_energy_entry
from modules.planner import (
    complete_todo_ids,
    is_rescue_mode_today,
    open_items,
    render_list,
    rollover_overdue_todos,
)
from modules.rewards import list_rewards_data, savings_goals_data, today_xp, xp_summary
from modules.skills import load_all_skills
from modules.videos import pipeline_data, video_studio_stats
from router import build_system_prompt, dispatch_tool, tools_for_mode

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("remy")

db = Database(cfg.db_path, cfg.tz)
llm = LLMClient(cfg)

HQ_DEFAULT_TOPICS: list[tuple[str, str, str]] = [
    ("finance", "💰 Finance", "Welcome to #Finance! Log expenses/receipts, track budgets, skipped-spend wins ('skipped $6 coffee'), savings goals, and income opportunities."),
    ("videos", "🎬 Videos", "Welcome to #Videos! Drop ideas, walk through scripts beat-by-beat (text or voice), export .md scripts, or link a Google Doc."),
    ("french", "🇫🇷 French", "Bienvenue dans #French! Send text or voice notes for instant TCF B2 grading, spaced-repetition vocab, and daily drills."),
    ("food", "🥗 Food & Health", "Welcome to #Food & Health! Send meals or food photos for calories/macros, and log weigh-ins for your rolling trend."),
    ("projects", "🔬 Projects", "Welcome to #Projects! Track Knowledge Graph & AI research checkpoints ('where I left off'), study sessions, and arXiv papers."),
    ("visuals", "📊 Visuals", "Welcome to #Visuals! Your clean chart-only feed for XP balance, savings goals, budgets, weight trend, habits, and French progress."),
    ("inbox", "📧 Inbox", "Welcome to #Inbox! Forward or paste emails here for summaries, extracted deadlines, and draft replies."),
]


def _hq_state() -> tuple[int, dict[int, str], dict[str, int]]:
    """Return (hq_group_id, {thread_id: mode}, {mode: thread_id}) merging DB /setup_hq with .env."""
    saved = db.get_json_state("hq_config", {})
    gid = int(saved.get("group_id") or cfg.hq_group_id or 0)
    mode_to_tid: dict[str, int] = {}
    for tid, mode in cfg.topic_map().items():
        mode_to_tid[mode] = tid
    for mode, tid in (saved.get("topics") or {}).items():
        if tid:
            mode_to_tid[str(mode)] = int(tid)
    tid_to_mode = {tid: mode for mode, tid in mode_to_tid.items() if tid}
    return gid, tid_to_mode, mode_to_tid


def _visuals_target() -> tuple[int, int]:
    gid, _, m2t = _hq_state()
    if gid and m2t.get("visuals"):
        return (gid, m2t["visuals"])
    return cfg.effective_visuals_target


def _food_target() -> tuple[int, int]:
    gid, _, m2t = _hq_state()
    if gid and m2t.get("food"):
        return (gid, m2t["food"])
    return cfg.effective_food_target


def _french_target() -> tuple[int, int]:
    gid, _, m2t = _hq_state()
    if gid and m2t.get("french"):
        return (gid, m2t["french"])
    return (0, 0)


def md_to_telegram_html(text: str) -> str:
    """Convert LLM Markdown into clean, readable Telegram HTML with safe escaping."""
    # Preserve fenced code blocks first
    code_blocks: list[str] = []

    def _save_block(m: re.Match[str]) -> str:
        code_blocks.append(f"<pre>{html.escape(m.group(1).strip())}</pre>")
        return f"@@CODEBLOCK{len(code_blocks) - 1}@@"

    s = re.sub(r"```[a-zA-Z0-9_-]*\n(.*?)```", _save_block, text, flags=re.DOTALL)

    # Preserve inline code spans
    inline_codes: list[str] = []

    def _save_inline(m: re.Match[str]) -> str:
        inline_codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"@@INLINECODE{len(inline_codes) - 1}@@"

    s = re.sub(r"`([^`\n]+)`", _save_inline, s)

    # Escape remaining HTML safely (<, >, & only — keep apostrophes/quotes clean)
    s = html.escape(s, quote=False)

    # Headings (# / ## / ###) -> clean bold lines
    s = re.sub(r"(?m)^#{1,6}\s+(.+?)\s*$", r"\n<b>\1</b>", s)
    # Horizontal rules -> subtle divider
    s = re.sub(r"(?m)^---+\s*$", "──────────", s)
    # Bullet lists (- or *) -> crisp bullet dot
    s = re.sub(r"(?m)^(\s*)[-*]\s+", r"\1• ", s)
    # Bold (**text**) and italic (*text*)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s, flags=re.DOTALL)
    s = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<i>\1</i>", s)

    # Restore code placeholders
    for idx, val in enumerate(inline_codes):
        s = s.replace(f"@@INLINECODE{idx}@@", val)
    for idx, val in enumerate(code_blocks):
        s = s.replace(f"@@CODEBLOCK{idx}@@", val)

    # Collapse excessive blank lines
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


async def send_long(bot: Any, chat_id: int, text: str, **kw: Any) -> None:
    clean_kw = {k: v for k, v in kw.items() if v is not None}
    use_html = "parse_mode" not in clean_kw
    for i in range(0, len(text), 3800):
        chunk = text[i : i + 3800]
        chunk_kw = dict(clean_kw)
        if i + 3800 < len(text):
            chunk_kw.pop("reply_markup", None)
        if use_html:
            try:
                await bot.send_message(chat_id, md_to_telegram_html(chunk), parse_mode="HTML", **chunk_kw)
                continue
            except Exception:
                log.warning("HTML formatting failed; falling back to plain text")
        await bot.send_message(chat_id, chunk, **chunk_kw)


async def say(
    bot: Any,
    chat_id: int,
    text: str,
    *,
    thread_id: int = 0,
    reply_markup: InlineKeyboardMarkup | None = None,
    is_auto: bool = False,
) -> None:
    kw: dict[str, Any] = {}
    if thread_id:
        kw["message_thread_id"] = thread_id
    if reply_markup:
        kw["reply_markup"] = reply_markup
    await send_long(bot, chat_id, text, **kw)
    db.save_turns(chat_id, ("assistant", text), thread_id=thread_id, replace_last_auto=is_auto)


async def post_charts(bot: Any, kind: str = "all", target: tuple[int, int] | None = None) -> str:
    vis_chat, vis_tid = _visuals_target()
    chat_id, thread_id = target or (vis_chat, vis_tid)
    if not chat_id:
        return "No chat configured for visuals."
    charts = generate_charts(db, kind)
    sent_imgs = 0
    sent_txt = 0
    kw = {"message_thread_id": thread_id} if thread_id else {}
    for png, caption in charts:
        if png:
            bio = io.BytesIO(png)
            bio.name = f"remy_{kind}.png"
            await bot.send_photo(chat_id, photo=bio, caption=caption[:1024], **kw)
            sent_imgs += 1
        else:
            await send_long(bot, chat_id, caption, **kw)
            sent_txt += 1
    where = "#Visuals" if (vis_tid and chat_id == vis_chat and thread_id == vis_tid) else "chat"
    return f"Posted {sent_imgs} chart(s) and {sent_txt} summary card(s) to {where}."


def energy_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"⚡ {n}", callback_data=f"energy:{n}")
                for n in range(1, 6)
            ]
        ]
    )


def checkin_keyboard(rows: list[tuple[Any, ...]]) -> InlineKeyboardMarkup:
    """Compact keyboard for /today: up to 3 quick Done buttons + one utility row."""
    kb: list[list[InlineKeyboardButton]] = []
    for r in rows[:3]:
        tid, text = r[0], r[1]
        short = (text[:28] + "…") if len(text) > 29 else text
        kb.append([InlineKeyboardButton(f"✅ {short}", callback_data=f"done:{tid}")])
    kb.append(
        [
            InlineKeyboardButton("⚡ Energy", callback_data="energy:ask"),
            InlineKeyboardButton("🆘 Rescue", callback_data="rescue:on"),
        ]
    )
    return InlineKeyboardMarkup(kb)


# --- Day plan: calibrate in the morning, then hand out one small task at a time ---
def calibrate_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🚀 Let's go", callback_data="plan:go")],
            [
                InlineKeyboardButton("🪶 Lighter", callback_data="plan:lighter"),
                InlineKeyboardButton("🔥 More", callback_data="plan:more"),
            ],
        ]
    )


def task_keyboard(todo_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Done", callback_data=f"task:done:{todo_id}")],
            [
                InlineKeyboardButton("✂️ Smaller", callback_data=f"task:smaller:{todo_id}"),
                InlineKeyboardButton("⏭ Skip", callback_data=f"task:skip:{todo_id}"),
                InlineKeyboardButton("☕ Break", callback_data="task:break"),
            ],
        ]
    )


def render_task(plan: dict[str, Any], step: dict[str, Any]) -> str:
    done, total = dayplan.progress(plan)
    pos = done + 1
    lines = [f"🎯 Task {pos} of {total} · ~{step['effort']} min", f"**{step['text']}**"]
    if step.get("why"):
        lines.append(f"*{step['why']}*")
    return "\n".join(lines)


async def advance_plan(bot: Any, prefix: str = "", resend_current: bool = False) -> bool:
    """Send the next task if the plan is active and nothing is in progress (or re-send the current one).

    Returns True if it sent something."""
    plan = dayplan.sync_with_todos(db, dayplan.get_plan(db))
    on_break = bool(plan.get("resume_at")) and db.now() < dt.datetime.fromisoformat(plan["resume_at"])
    if not plan or plan["status"] != "active" or on_break or (plan.get("current") and not resend_current):
        if prefix:
            await say(bot, cfg.owner_id, prefix)
        return bool(prefix)
    step = dayplan.next_step(db)
    head = f"{prefix}\n\n" if prefix else ""
    if step:
        await say(bot, cfg.owner_id, head + render_task(dayplan.get_plan(db), step), reply_markup=task_keyboard(step["id"]))
        return True
    done, total = dayplan.progress(dayplan.get_plan(db))
    dayplan.finish(db)
    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("🔥 One more", callback_data="plan:onemore"),
            InlineKeyboardButton("🏁 Call it a win", callback_data="plan:finish"),
        ]]
    )
    await say(
        bot,
        cfg.owner_id,
        head + f"🏁 Plan complete — {done}/{total} done, +{today_xp(db)} XP today. That's a real day. 💪",
        reply_markup=kb,
    )
    return True


def touch_owner() -> None:
    now = db.now()
    db.set_state("last_owner_msg", now.isoformat())
    if now.hour >= 4 and db.get_state("day_started") != now.date().isoformat():
        db.set_state("day_started", now.date().isoformat())
        db.set_state("last_checkin", now.isoformat())


def resolve_mode(update: Update, bot_id: int, bot_username: str) -> tuple[str | None, int]:
    """Return (mode, thread_id) or (None, 0) if this message should be ignored."""
    m = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not m or not chat or not user:
        return None, 0

    tid = m.message_thread_id or 0
    text = m.text or m.caption or ""

    # 1. Private HQ supergroup with Topics (configured via /setup_hq or .env)
    hq_gid, tmap, _ = _hq_state()
    if hq_gid and chat.id == hq_gid:
        mode = tmap.get(tid, "dm")
        if mode == "food":
            if user.id != cfg.owner_id and user.id not in cfg.food_extra_ids:
                return None, 0
        elif user.id != cfg.owner_id:
            return None, 0
        return mode, tid

    # 2. Legacy dedicated food chat
    if cfg.food_chat_id and chat.id == cfg.food_chat_id:
        if cfg.food_thread_id and tid != cfg.food_thread_id:
            return None, 0
        if user.id != cfg.owner_id and user.id not in cfg.food_extra_ids:
            return None, 0
        return "food", tid

    # 3. Private DM with owner
    if chat.type == "private":
        if user.id == cfg.owner_id:
            return "dm", 0
        return None, 0

    # 4. External book study group
    if chat.type in ("group", "supergroup"):
        if cfg.group_ids and chat.id not in cfg.group_ids:
            return None, 0
        replied = bool(m.reply_to_message and m.reply_to_message.from_user.id == bot_id)
        mentioned = bool(bot_username and f"@{bot_username.lower()}" in text.lower())
        if not mentioned and not replied:
            return None, 0
        return "group", tid

    return None, 0


async def run_agent(
    chat_id: int,
    thread_id: int,
    user_id: int,
    user_name: str,
    text: str,
    bot: Any,
    mode: str,
    *,
    image_bytes: bytes | None = None,
    tier: str = "smart",
) -> str:
    system = build_system_prompt(cfg, db, mode)
    history = db.load_history(chat_id, thread_id=thread_id, limit=16)
    tools = tools_for_mode(cfg, mode)
    content = f"{user_name}: {text}" if text else f"{user_name}: [sent a photo]"

    async def _send_charts(kind: str) -> str:
        vis_chat, vis_tid = _visuals_target()
        # In #Visuals, always post right there; otherwise post to configured #Visuals (or current chat)
        if mode == "visuals":
            target = (chat_id, thread_id)
        elif vis_chat and vis_tid:
            target = (vis_chat, vis_tid)
        else:
            target = (chat_id, thread_id)
        return await post_charts(bot, kind, target=target)

    async def _send_doc(doc_bytes: bytes, filename: str, caption: str) -> str:
        bio = io.BytesIO(doc_bytes)
        bio.name = filename
        kw = {"message_thread_id": thread_id} if thread_id else {}
        await bot.send_document(chat_id, document=bio, caption=caption[:1024], **kw)
        return f"Sent {filename} in Telegram."

    ctx = ToolContext(
        db=db,
        cfg=cfg,
        chat_id=chat_id,
        thread_id=thread_id,
        user_id=user_id,
        user_name=user_name,
        bot=bot,
        mode=mode,
        send_charts_cb=_send_charts,
        send_doc_cb=_send_doc,
    )

    reply = await llm.run_chat(
        system=system,
        history=history,
        user_text=content,
        tools=tools,
        execute_tool=lambda name, args: dispatch_tool(name, args, ctx),
        image_bytes=image_bytes,
        tier=tier,
    )
    db.save_turns(chat_id, ("user", content), ("assistant", reply or "ok"), thread_id=thread_id)
    return reply


async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    m = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not m or not chat or not user:
        return

    mode, tid = resolve_mode(update, ctx.bot.id, ctx.bot.username or "")
    if not mode:
        return

    if user.id == cfg.owner_id:
        touch_owner()

    await ctx.bot.send_chat_action(
        chat.id, "typing", message_thread_id=tid if m.is_topic_message else None
    )

    text = (m.text or m.caption or "").replace(f"@{ctx.bot.username}", "").strip()
    image_bytes: bytes | None = None

    # Voice note / audio -> transcribe first
    if m.voice or m.audio:
        try:
            tg_file = await (m.voice or m.audio).get_file()
            raw = bytes(await tg_file.download_as_bytearray())
            transcript = await llm.transcribe_audio(raw, filename="voice.ogg")
            text = f"{text}\n[Voice note]: {transcript}".strip() if text else transcript
        except Exception as ex:
            log.exception("voice transcription failed")
            await m.reply_text(f"Couldn't transcribe that voice note ({type(ex).__name__}).")
            return

    # Photo -> attach for vision (meals, receipts, notes)
    if m.photo:
        try:
            tg_file = await m.photo[-1].get_file()
            image_bytes = bytes(await tg_file.download_as_bytearray())
        except Exception as ex:
            log.exception("photo download failed")
            await m.reply_text(f"Couldn't download that photo ({type(ex).__name__}).")
            return

    if not text and not image_bytes:
        return

    # Use fast tier for quick routine logging rooms; smart tier for DM planning/coaching/videos/projects
    tier = "fast" if mode in ("food", "visuals") and not image_bytes else "smart"
    is_owner_dm = mode == "dm" and chat.id == cfg.owner_id
    proposed_before = dayplan.get_plan(db).get("proposed_at", "")

    try:
        reply = await run_agent(
            chat.id, tid, user.id, user.first_name or "Owner", text, ctx.bot, mode, image_bytes=image_bytes, tier=tier
        )
    except Exception as ex:
        log.exception("agent failed")
        reply = f"Sorry, something went wrong ({type(ex).__name__}). Check the log."

    # If this turn (re)drafted today's plan, put the calibration buttons under the reply
    plan_now = dayplan.get_plan(db)
    kb = None
    if is_owner_dm and plan_now.get("status") == "proposed" and plan_now.get("proposed_at", "") != proposed_before:
        kb = calibrate_keyboard()
    if reply:
        await send_long(ctx.bot, chat.id, reply, reply_to_message_id=m.id, reply_markup=kb)
    if is_owner_dm:
        await advance_plan(ctx.bot)  # sends the next task if one was just finished or the plan just started


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.from_user or q.from_user.id != cfg.owner_id:
        if q:
            await q.answer("Owner only.", show_alert=False)
        return

    touch_owner()
    data = q.data or ""
    msg = q.message
    chat_id = msg.chat.id if msg else cfg.owner_id
    tid = (msg.message_thread_id or 0) if msg else 0

    if data.startswith("plan:"):
        action = data.split(":")[1]
        if msg:
            await msg.edit_reply_markup(reply_markup=None)
        if action == "go":
            plan = dayplan.start(db)
            if not plan:
                await q.answer("No plan yet — tell me what today looks like!", show_alert=False)
                return
            await q.answer("Let's go 🚀", show_alert=False)
            await advance_plan(ctx.bot, prefix="🚀 Locked in. One at a time — here's your first:")
        elif action in ("lighter", "more"):
            await q.answer("Recalibrating…", show_alert=False)
            ask = (
                "fewer and smaller steps (aim for 2-3 steps of 10-15 min) — keep the most important goal"
                if action == "lighter"
                else "1-2 more small steps toward a goal that's been neglected lately"
            )
            prompt = (
                f"The owner tapped '{action}' on today's draft plan. Call plan_today again with {ask}. "
                "Reply with the new numbered list (one short line each) and nothing else."
            )
            reply = await run_agent(chat_id, tid, cfg.owner_id, "Owner", prompt, ctx.bot, "dm")
            if reply:
                await say(ctx.bot, chat_id, reply, thread_id=tid, reply_markup=calibrate_keyboard())
        elif action == "onemore":
            await q.answer("Picking one more…", show_alert=False)
            prompt = (
                "The owner finished today's plan and wants ONE more small task. Call plan_today with append=true and "
                "a single 10-20 min step toward the goal that would benefit most. Reply with one hype line only."
            )
            reply = await run_agent(chat_id, tid, cfg.owner_id, "Owner", prompt, ctx.bot, "dm")
            await advance_plan(ctx.bot, prefix=reply or "")
        elif action == "finish":
            await q.answer("Win logged 🏁", show_alert=False)
            await say(ctx.bot, chat_id, "🏁 Logged. Rest is part of the plan — see you tonight for a 1-minute wrap-up.")
        return

    if data.startswith("task:"):
        parts = data.split(":")
        action = parts[1]
        todo_id = int(parts[2]) if len(parts) > 2 else 0
        if msg:
            await msg.edit_reply_markup(reply_markup=None)
        if action == "done":
            res = complete_todo_ids(db, [todo_id])
            dayplan.mark_done(db, todo_id)
            if res["completed"]:
                item = res["completed"][0]
                done, total = dayplan.progress(dayplan.get_plan(db))
                note = f"✅ +{item['xp']} XP · {done}/{total} done"
                if res["leveled_up_areas"]:
                    note += f" · 🎉 LEVEL UP in {', '.join(res['leveled_up_areas'])}!"
                await q.answer(f"+{item['xp']} XP!", show_alert=False)
            else:
                note = "✅ Already done."
                await q.answer()
            await advance_plan(ctx.bot, prefix=note)
        elif action == "skip":
            result = dayplan.skip(db, todo_id)
            await q.answer("Moved to later" if result == "later" else "Dropped for today", show_alert=False)
            note = "⏭ Parked for later today." if result == "later" else "⏭ Dropped from today — no stress."
            await advance_plan(ctx.bot, prefix=note)
        elif action == "smaller":
            await q.answer("Shrinking it…", show_alert=False)
            prompt = (
                f"Todo #{todo_id} (today's current task) feels too big. Use break_down_todo on #{todo_id} to split it "
                "into 2-3 tiny concrete steps of 5-10 min each. Reply with one encouraging line only — "
                "the bot sends the first small step right after."
            )
            reply = await run_agent(chat_id, tid, cfg.owner_id, "Owner", prompt, ctx.bot, "dm")
            # If the split didn't happen, the same task comes back with its buttons
            await advance_plan(ctx.bot, prefix=reply or "", resend_current=True)
        elif action == "break":
            at = dayplan.take_break(db, cfg.break_minutes)
            await q.answer(f"Break until {at}", show_alert=False)
            await say(ctx.bot, chat_id, f"☕ Break until {at}. I'll bring the task back then.")
        return

    if data == "energy:ask":
        await q.answer()
        await say(ctx.bot, chat_id, "How's your energy right now?", thread_id=tid, reply_markup=energy_keyboard())
        return

    if data.startswith("done:"):
        todo_id = int(data.split(":")[1])
        res = complete_todo_ids(db, [todo_id])
        if res["completed"]:
            item = res["completed"][0]
            dayplan.mark_done(db, todo_id)
            note = f"✅ Done: {item['text']} (+{item['xp']} XP)"
            if res["leveled_up_areas"]:
                note += f" 🎉 LEVEL UP in {', '.join(res['leveled_up_areas'])}!"
            await q.answer(f"+{item['xp']} XP!", show_alert=False)
            if chat_id == cfg.owner_id and not tid:
                await advance_plan(ctx.bot, prefix=note)
            else:
                await say(ctx.bot, chat_id, note, thread_id=tid)
        else:
            await q.answer("Already completed!", show_alert=False)
        return

    if data.startswith("split:"):
        todo_id = int(data.split(":")[1])
        await q.answer("Breaking it down into tiny steps…", show_alert=False)
        prompt = (
            f"Todo #{todo_id} has been stuck/rolled over. Call list_todos, then use break_down_todo on #{todo_id} "
            "to turn it into 3 tiny, concrete 10-15 minute starter steps and encourage me to do just step 1 right now."
        )
        reply = await run_agent(chat_id, tid, cfg.owner_id, "Owner", prompt, ctx.bot, "dm")
        if reply:
            await say(ctx.bot, chat_id, reply, thread_id=tid)
        return

    if data.startswith("snooze:"):
        _, rid_s, mins_s = data.split(":")
        rid, mins = int(rid_s), int(mins_s)
        row = db.execute("SELECT due FROM reminders WHERE id=? AND done=0", (rid,)).fetchone()
        base = dt.datetime.fromisoformat(row[0]) if row else dt.datetime.now(dt.timezone.utc)
        new_due = max(base, dt.datetime.now(dt.timezone.utc)) + dt.timedelta(minutes=mins)
        db.execute("UPDATE reminders SET due=?, done=0 WHERE id=?", (new_due.isoformat(), rid))
        db.commit()
        local_str = new_due.astimezone(cfg.tz).strftime("%a %H:%M")
        await q.answer(f"Snoozed to {local_str}", show_alert=False)
        if msg:
            await msg.edit_reply_markup(reply_markup=None)
            await say(ctx.bot, chat_id, f"⏳ Snoozed reminder #{rid} to {local_str}.", thread_id=tid)
        return

    if data.startswith("remok:"):
        rid = int(data.split(":")[1])
        db.execute("UPDATE reminders SET done=1 WHERE id=?", (rid,))
        db.commit()
        await q.answer("Got it ✅", show_alert=False)
        if msg:
            await msg.edit_reply_markup(reply_markup=None)
        return

    if data.startswith("energy:"):
        lvl = int(data.split(":")[1])
        log_energy_entry(db, lvl)
        await q.answer(f"Logged energy {lvl}/5", show_alert=False)
        if lvl <= 2:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🆘 Activate Rescue Mode", callback_data="rescue:on")]])
            await say(
                ctx.bot,
                chat_id,
                f"⚡ Logged energy {lvl}/5. Sounds like a low-battery stretch — want to flip on Rescue Mode "
                "and shrink today guilt-free to 1 tiny win?",
                thread_id=tid,
                reply_markup=kb,
            )
        else:
            await say(ctx.bot, chat_id, f"⚡ Logged energy {lvl}/5 — noted for your rhythm patterns!", thread_id=tid)
        return

    if data == "rescue:on":
        db.set_state("rescue_mode_day", db.today().isoformat())
        await q.answer("Rescue Mode ON 🛟", show_alert=False)
        prompt = (
            "The owner just tapped Rescue Mode. Call get_overview, pick ONE tiny 10-15 min win for today, "
            "call activate_rescue_mode with it, and reassure them warmly with zero guilt."
        )
        reply = await run_agent(chat_id, tid, cfg.owner_id, "Owner", prompt, ctx.bot, "dm")
        if reply:
            await say(ctx.bot, chat_id, reply, thread_id=tid)
        return

    if data.startswith("charts:"):
        kind = data.split(":")[1]
        await q.answer("Generating visuals…", show_alert=False)
        summary = await post_charts(ctx.bot, kind)
        await say(ctx.bot, chat_id, f"📊 {summary}", thread_id=tid)
        return

    await q.answer()


# --- Commands ---
HELP_TEXT = f"""Hi, I'm {cfg.bot_name} — your Personal Life OS & adaptive coach!

Talk to me by text, **voice note**, or **photo** (meals, receipts, notes):
• **Private DM (Daily HQ):** Brain dumps, Top-3 daily priorities, check-ins, Rescue Mode, XP & rewards, weekly reviews.
• **Private Topics Group:** Create a group with Topics enabled (#Finance, #Videos, #Food, #Projects, #Visuals, #Inbox) and run `/id` inside each topic to link them!

How a day works:
☀️ Morning: I check your goals, draft 3-5 small steps, and ask how much energy/time you have.
🎯 Then I hand you ONE task at a time — tap ✅ Done for the next, ✂️ Smaller, ⏭ Skip, or ☕ Break.
🌙 Night: a 1-minute wrap-up. Everything is logged.

Quick commands:
/plan — Today's plan & progress (/plan log for the full log)
/today — Your open list with 1-tap buttons
/goals — North Star goals (weight, French B2, income, research, videos)
/rewards — XP levels, Reward Shop & savings goal countdowns
/finance — Monthly cashflow, budgets, income pipeline & bills
/french — French TCF B2 tracker (CO/CE/EE/EO, streak & due vocab)
/weight — Weight trend & 7-entry rolling average
/videos — Video Studio pipeline & publishing stats
/charts — Post fresh PNG progress charts to #Visuals
/insights — Your 14-day peak hours & behavioral patterns
/skills — View Remy's living playbooks (evolved weekly & on demand)
/rescue — Low-energy day? Shrink guilt-free to 1 tiny win
/id — Get chat & topic IDs for .env setup

Try saying:
• "skipped a $6 coffee"
• "set savings goal Emergency Fund $3000 currently $800"
• "add reward: guilt-free movie night for 120 XP"
• "energy 2/5, feeling overwhelmed" """


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type == "private" and update.effective_user.id != cfg.owner_id:
        return
    await update.effective_message.reply_text(HELP_TEXT)


async def cmd_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    m = update.effective_message
    cid = update.effective_chat.id
    tid = m.message_thread_id or 0
    await m.reply_text(
        f"chat_id: `{cid}`\nthread_id: `{tid}`\n\n"
        f"For your .env:\n"
        f"HQ_GROUP_ID={cid}\n"
        f"TOPIC_<NAME>={tid}",
        parse_mode="Markdown",
    )


async def cmd_today(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    touch_owner()
    rows = open_items(db)
    banner = "🛟 RESCUE MODE ACTIVE TODAY\n\n" if is_rescue_mode_today(db) else ""
    text = f"{banner}📋 Open today (XP today: +{today_xp(db)}):\n\n{render_list(db, rows)}"
    await update.effective_message.reply_text(text, reply_markup=checkin_keyboard(rows))


PLAN_LOG_ICONS = {
    "plan_proposed": "📝", "plan_appended": "➕", "plan_started": "🚀", "task_given": "🎯", "task_done": "✅",
    "task_skipped_later": "⏭", "task_skipped_dropped": "🗑", "task_split": "✂️", "break": "☕", "nudge": "👋",
    "plan_finished": "🏁",
}


async def cmd_plan(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/plan — today's plan + log. With no plan yet, runs the goal check now. `/plan log` shows the full log."""
    if update.effective_user.id != cfg.owner_id or update.effective_chat.id != cfg.owner_id:
        return
    touch_owner()
    plan = dayplan.sync_with_todos(db, dayplan.get_plan(db))
    if not plan:
        await update.effective_message.reply_text("📝 Checking your goals and drafting today…")
        await morning_prompt(ctx)
        return
    done, total = dayplan.progress(plan)
    mark = {"done": "✅", "given": "🎯", "todo": "▫️", "dropped": "🗑"}
    lines = [f"📋 Today's plan — {done}/{total} done ({plan['status']})"]
    for s in plan["steps"]:
        lines.append(f"{mark.get(s['state'], '▫️')} {s['text']} (~{s['effort']}m)")
    if ctx.args and ctx.args[0].lower() == "log":
        lines.append("\nLog:")
        for t, ev, _, txt in dayplan.log_for_day(db, db.today().isoformat()):
            lines.append(f"{t} {PLAN_LOG_ICONS.get(ev, '•')} {txt[:60]}")
    kb = calibrate_keyboard() if plan["status"] == "proposed" else None
    await update.effective_message.reply_text("\n".join(lines), reply_markup=kb)
    if plan["status"] == "active":
        await advance_plan(ctx.bot, resend_current=True)


async def cmd_rewards(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    xp = xp_summary(db)
    shop = list_rewards_data(db)
    goals = savings_goals_data(db)
    ov = xp["overall"]
    lines = [
        f"🏆 {cfg.bot_name} Rewards & Goals",
        f"Overall: Lv.{ov['level']} ({ov['total_xp']} XP) | Spendable: {xp['spendable_xp']} XP | ❄️ Freezes: {xp['streak_freezes']}",
    ]
    if xp["areas"]:
        lines.append("\nLife Areas:")
        for a, info in xp["areas"].items():
            lines.append(f"  • {a}: Lv.{info['level']} ({info['total_xp']} XP)")
    if shop["rewards"]:
        lines.append("\n🎁 Reward Shop:")
        for r in shop["rewards"]:
            mark = "✅ Ready!" if r["can_afford"] else f"need {r['xp_needed']} XP"
            lines.append(f"  • #{r['id']} {r['name']} — {r['cost_xp']} XP ({mark})")
    else:
        lines.append("\n🎁 Reward Shop is empty — tell me a reward & XP cost to add!")
    if goals:
        lines.append("\n💰 Savings Goals:")
        for g in goals:
            lines.append(
                f"  • {g['name']}: {g['currency']} {g['current']:,.2f} / {g['target']:,.2f} "
                f"({g['pct']}%, {g['currency']} {g['remaining']:,.2f} left)"
            )
    await update.effective_message.reply_text("\n".join(lines))


async def cmd_rescue(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    m = update.effective_message
    db.set_state("rescue_mode_day", db.today().isoformat())
    reply = await run_agent(
        update.effective_chat.id,
        m.message_thread_id or 0,
        cfg.owner_id,
        update.effective_user.first_name or "Owner",
        "I need Rescue Mode today. Call get_overview, pick 1 tiny 10-15 min win, call activate_rescue_mode, and support me warmly.",
        ctx.bot,
        "dm",
    )
    if reply:
        await send_long(ctx.bot, update.effective_chat.id, reply, reply_to_message_id=m.id)


async def cmd_charts(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    m = update.effective_message
    kind = ctx.args[0].lower() if ctx.args else "all"
    if kind not in ("all", "xp", "savings", "finance", "weight", "french", "habits", "energy"):
        kind = "all"
    vis_chat, vis_tid = _visuals_target()
    target = (
        (vis_chat, vis_tid)
        if (vis_chat and vis_tid)
        else (update.effective_chat.id, m.message_thread_id or 0)
    )
    res = await post_charts(ctx.bot, kind, target=target)
    if target != (update.effective_chat.id, m.message_thread_id or 0):
        await m.reply_text(f"📊 {res}")


async def cmd_finance(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    fs = finance_summary_data(db)
    lines = [
        f"💰 Finance Snapshot ({fs['month']})",
        f"Income: ${fs['income']:,.2f} | Expenses: ${fs['expenses']:,.2f} | Net: ${fs['net_cashflow']:,.2f}",
        f"Skipped-Spend Wins: +${fs['skipped_spends_this_month']:,.2f}",
    ]
    if fs["savings_rate_pct"] is not None:
        lines.append(f"Savings Rate: {fs['savings_rate_pct']}%")
    if fs["safe_to_spend_per_day"] is not None:
        lines.append(
            f"Safe to spend: ${fs['safe_to_spend_per_day']:,.2f}/day "
            f"(${fs['safe_to_spend_remaining']:,.2f} left over {fs['days_left_in_month']}d)"
        )
    if fs["budgets"]:
        lines.append("\n📊 Category Budgets:")
        for b in fs["budgets"]:
            flag = "🔴" if b["remaining"] < 0 else "🟢"
            lines.append(f"  {flag} {b['category']}: ${b['spent']:,.0f} / ${b['limit']:,.0f} (${b['remaining']:,.0f} left)")
    if fs["upcoming_bills_7d"]:
        lines.append("\n📅 Bills due in 7 days:")
        for bl in fs["upcoming_bills_7d"]:
            lines.append(f"  • {bl['name']}: ${bl['amount']:,.2f} (day {bl['due_day']})")
    if fs["savings_goals"]:
        lines.append("\n🎯 Savings Goals:")
        for g in fs["savings_goals"]:
            lines.append(f"  • {g['name']}: {g['currency']} {g['current']:,.2f}/{g['target']:,.2f} ({g['pct']}%, {g['currency']} {g['remaining']:,.2f} left)")
    await update.effective_message.reply_text("\n".join(lines))


async def cmd_videos(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    vp = pipeline_data(db, include_published=False)
    stats = video_studio_stats(db)
    lines = [f"🎬 Video Studio ({stats['total_in_progress']} active | {stats['published_count']} published)"]
    if vp["pipeline"]:
        for stage in ("publish", "edit", "film", "script", "outline", "idea"):
            items = vp["pipeline"].get(stage)
            if items:
                lines.append(f"\n{stage.upper()}:")
                for it in items:
                    dt_str = f" (target {it['target_publish']})" if it["target_publish"] else ""
                    lines.append(f"  • #{it['id']} {it['title']} [{it['platform']}]{dt_str}")
    else:
        lines.append("\nPipeline is empty! Drop a video idea in #Videos anytime.")
    if stats["recent_published"]:
        lines.append(f"\n📈 Avg views: {stats['avg_views']}" + (f" | Avg retention: {stats['avg_retention_pct']}%" if stats["avg_retention_pct"] else ""))
    await update.effective_message.reply_text("\n".join(lines))


async def cmd_insights(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    ins = behavioral_insights(db, 14)
    lines = [
        f"🧠 Behavioral Insights (last {ins['window_days']} days):",
        f"• Tasks completed: {ins['tasks_completed']} (avg {ins['avg_completed_per_active_day']}/active day vs {ins['avg_planned_per_active_day']} added)",
        f"• Peak hours: {', '.join(ins['peak_completion_hours']) or 'still learning'}",
        f"• Avg energy: {ins['avg_energy'] or 'no logs yet'}/5  {ins['energy_by_time_of_day'] or ''}",
    ]
    if ins["overplanning_warning"]:
        lines.append("⚠️ Over-planning pattern detected: try capping daily MITs to 3.")
    if ins["stuck_tasks"]:
        lines.append("🔁 Rolled over 2+ times:")
        for st in ins["stuck_tasks"]:
            lines.append(f"  • #{st['id']} {st['text']} (x{st['rollovers']})")
    await update.effective_message.reply_text("\n".join(lines))


async def cmd_skills(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    sk = load_all_skills(cfg.skills_dir)
    if not sk:
        await update.effective_message.reply_text("No living skills yet — teach me a rule or routine anytime!")
        return
    lines = [f"📚 {cfg.bot_name}'s Living Skills ({len(sk)}):"]
    for s in sk:
        rooms = ", ".join(s["rooms"])
        lines.append(f"• {s['name']} [{s['slug']}] ({rooms}) — {s['description'] or 'custom playbook'} (upd {s['updated'] or 'n/a'})")
    lines.append("\nSay e.g. 'read skill video_production' or 'update skill daily_planning to keep Mondays light' anytime.")
    await update.effective_message.reply_text("\n".join(lines))


async def cmd_goals(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    goals = life_goals_data(db)
    inc = income_opportunities_data(db)
    lines = [f"🎯 {cfg.bot_name} North Star Goals"]
    if goals:
        for g in goals:
            pace = f" | need {g['needed_per_week']}/wk" if g.get("needed_per_week") else ""
            dl = f" | due {g['deadline']}" if g["deadline"] else ""
            lines.append(
                f"• #{g['id']} [{g['area']}] {g['name']}: {g['current']} → {g['target']} {g['unit']} "
                f"({g['pct']}%, {g['remaining']} {g['unit']} left{pace}{dl})"
            )
    else:
        lines.append("No life goals set yet! Tell me e.g. 'set goal lose weight from X to Y kg by June' or 'set monthly income target $5000'.")
    if inc["monthly_income_target"] > 0 or inc["opportunities"]:
        lines.append(
            f"\n💼 Income Growth: ${inc['actual_income_this_month']:,.0f} / ${inc['monthly_income_target']:,.0f} this month "
            f"| {len(inc['opportunities'])} active opportunities"
        )
    await update.effective_message.reply_text("\n".join(lines))


async def cmd_french(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    fr = french_status_data(db)
    c = fr["core_tcf_7d"]
    lines = [
        f"🇫🇷 French TCF B2 Dashboard ({fr['current_level']} → {fr['target_level']})",
        f"🔥 Streak: {fr['practice_streak_days']} days | Last 7d: {fr['minutes_last_7d']} min | Last 30d: {fr['minutes_last_30d']} min",
        f"📊 7d TCF Pillars: CO {c['CO']}m | CE {c['CE']}m | EE {c['EE']}m | EO {c['EO']}m",
        f"🎯 Best focus today: **{fr['recommended_pillar_today']}** | 🗂 Vocab due: {fr['vocab_due_today']} (of {fr['vocab_total']})",
    ]
    if fr["tcf_target_date"]:
        lines.append(f"📅 Target TCF date: {fr['tcf_target_date']}")
    if fr["latest_tcf_mock"]:
        m = fr["latest_tcf_mock"]
        lines.append(f"📝 Latest mock ({m['day']}): CO={m['CO']} CE={m['CE']} EE={m['EE']} EO={m['EO']} ({m['overall_cefr']})")
    lines.append("\nSend a French paragraph OR 🎙 voice note anytime for instant TCF B2 grading!")
    await update.effective_message.reply_text("\n".join(lines))


async def cmd_weight(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != cfg.owner_id:
        return
    wt = weight_trend_data(db, 30)
    if not wt.get("count"):
        await update.effective_message.reply_text("⚖️ No weigh-ins yet! Just say 'weight 68.4 kg' anytime.")
        return
    latest = wt["latest"]
    lines = [
        f"⚖️ Weight Trend (last 30d, {wt['count']} entries)",
        f"• Latest ({latest['day']}): {latest['weight']} {wt['unit']}",
        f"• 7-entry rolling avg: {wt['rolling_7_entry_avg']} {wt['unit']} (ignores daily water noise)",
        f"• 30d change: {wt['change_over_window']:+.2f} {wt['unit']}",
    ]
    if wt.get("weight_goal"):
        g = wt["weight_goal"]
        lines.append(f"• Goal: {g['target']} {wt['unit']} ({g['pct']}% done, {g['remaining']} {wt['unit']} left)")
    await update.effective_message.reply_text("\n".join(lines))


# --- Scheduled jobs ---
async def check_due(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    rows = db.execute(
        "SELECT id, chat_id, text, mention_all, repeat, due FROM reminders WHERE done=0 AND due<=?",
        (now.isoformat(),),
    ).fetchall()
    for rid, chat_id, text, mall, rep, due in rows:
        prefix = ""
        if mall:
            people = db.execute("SELECT user_id, name FROM members WHERE chat_id=?", (chat_id,)).fetchall()
            prefix = " ".join(tg_tag(*p) for p in people) + "\n"
        msg_text = f"⏰ {prefix}{html.escape(text)}"
        kb = None
        if chat_id == cfg.owner_id:
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ Got it", callback_data=f"remok:{rid}"),
                        InlineKeyboardButton("⏳ +30m", callback_data=f"snooze:{rid}:30"),
                        InlineKeyboardButton("⏳ +2h", callback_data=f"snooze:{rid}:120"),
                    ]
                ]
            )
        try:
            await ctx.bot.send_message(chat_id, msg_text, parse_mode="HTML", reply_markup=kb)
        except Exception:
            log.exception("failed to send reminder %s", rid)
            continue
        step = {"daily": dt.timedelta(days=1), "weekly": dt.timedelta(days=7)}.get(rep)
        if step:
            nxt = dt.datetime.fromisoformat(due)
            while nxt <= now:
                nxt += step
            db.execute("UPDATE reminders SET due=? WHERE id=?", (nxt.isoformat(), rid))
        else:
            db.execute("UPDATE reminders SET done=1 WHERE id=?", (rid,))
        db.commit()


MORNING_GOAL_CHECK = (
    "MORNING GOAL CHECK & PLAN DRAFT. Call get_overview and list_life_goals (and get_day_plan with yesterday's date "
    "to see what got done). Then:\n"
    "1) Call plan_today with 3-5 SMALL concrete steps (10-25 min each). Each step moves a life goal forward or handles "
    "a real deadline/time-specific item; reuse existing todo ids where they fit; give each a short `why`.\n"
    "2) Write the message (max ~10 short lines):\n"
    "   • one energetic greeting line\n"
    "   • '📈 Goals:' 1-3 lines — the goals that matter today, with progress and anything that moved recently\n"
    "   • today's draft plan as a short numbered list (step + ~minutes)\n"
    "   • ONE calibration question: how's your energy / how much time do you have today?\n"
    "Do NOT start the plan — the owner calibrates first with the buttons or a reply."
)


async def morning_prompt(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not cfg.owner_id:
        return
    rollover_overdue_todos(db)
    reply = ""
    try:
        reply = await run_agent(cfg.owner_id, 0, cfg.owner_id, "System", MORNING_GOAL_CHECK, ctx.bot, "dm")
    except Exception:
        log.exception("morning goal check failed; using fallback")
    if not dayplan.get_plan(db):
        # Fallback without the LLM: top 3 open items become today's draft plan
        rows = open_items(db)
        plan = dayplan.plan_from_open_items(db, cfg.owner_id, rows)
        steps = "\n".join(f"{i}. {s['text']} (~{s['effort']}m)" for i, s in enumerate(plan.get("steps", []), 1))
        reply = (
            f"Good morning! ☀️ Here's a draft for today:\n\n{steps}\n\nHow's your energy — want it lighter or more?"
            if steps
            else "Good morning! ☀️ Nothing on the list yet — tell me (text or 🎙 voice) what today should move forward."
        )
    if reply:
        kb = calibrate_keyboard() if dayplan.get_plan(db).get("status") == "proposed" else None
        await say(ctx.bot, cfg.owner_id, reply, reply_markup=kb, is_auto=True)


async def tick(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Every 5 min: drive today's plan — resume after a break, one nudge per stalled task, one plan reminder."""
    if not cfg.owner_id:
        return
    now = db.now()
    before_wake = (now.hour, now.minute) < (cfg.wake_hour, cfg.wake_minute)
    if now.hour >= cfg.night_hour or before_wake or is_rescue_mode_today(db):
        return
    plan = dayplan.sync_with_todos(db, dayplan.get_plan(db))
    if not plan:
        return
    last_msg_raw = db.get_state("last_owner_msg")
    idle = now - dt.datetime.fromisoformat(last_msg_raw) if last_msg_raw else dt.timedelta(days=1)

    if plan["status"] == "proposed":
        # One friendly reminder if the draft has been sitting for 2h without an answer
        if not plan.get("reminded") and now - dt.datetime.fromisoformat(plan["proposed_at"]) > dt.timedelta(hours=2):
            plan["reminded"] = True
            dayplan.save_plan(db, plan)
            await say(ctx.bot, cfg.owner_id, "👋 Ready to lock in today's plan?", reply_markup=calibrate_keyboard(), is_auto=True)
        return

    if plan["status"] != "active":
        return

    # Break finished -> bring the task back (or the next one)
    if plan.get("resume_at") and now >= dt.datetime.fromisoformat(plan["resume_at"]):
        plan["resume_at"] = ""
        plan["nudged"] = False
        dayplan.save_plan(db, plan)
        await advance_plan(ctx.bot, prefix="☕ Break's over —", resend_current=True)
        return

    # One gentle nudge if the current task has been sitting untouched
    cur = dayplan.current_step(plan)
    if cur and not plan.get("nudged") and not plan.get("resume_at"):
        given = dt.datetime.fromisoformat(plan["given_at"])
        quiet = dt.timedelta(minutes=cfg.nudge_minutes)
        if now - given > quiet and idle > quiet:
            plan["nudged"] = True
            dayplan.save_plan(db, plan)
            dayplan.log_event(db, "nudge", cur["id"], cur["text"])
            await say(
                ctx.bot,
                cfg.owner_id,
                f"💪 How's it going with **{cur['text']}**? Even 5 minutes counts.",
                reply_markup=task_keyboard(cur["id"]),
                is_auto=True,
            )


async def night_review(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not cfg.owner_id:
        return
    plan = dayplan.sync_with_todos(db, dayplan.get_plan(db))
    xp_t = today_xp(db)
    if plan:
        done, total = dayplan.progress(plan)
        left = [s for s in plan["steps"] if s["state"] in ("todo", "given")]
        head = f"🌙 Day wrap: {done}/{total} plan tasks done · +{xp_t} XP"
        if done and done == total:
            head += " · clean sweep! 🔥"
        lines = [head]
        if left:
            lines.append(f"{len(left)} step(s) roll into tomorrow's draft.")
        dayplan.finish(db)
    else:
        lines = [f"🌙 Day wrap: +{xp_t} XP today."]
    lines.append("\nOne win from today + where did you leave off? (text or 🎙) — then tap your energy:")
    await say(ctx.bot, cfg.owner_id, "\n".join(lines), reply_markup=energy_keyboard(), is_auto=True)


async def proactive(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, thread_id: int, mode: str, prompt: str) -> None:
    try:
        reply = await run_agent(chat_id, thread_id, cfg.owner_id, "System", prompt, ctx.bot, mode)
        if reply:
            await say(ctx.bot, chat_id, reply, thread_id=thread_id)
    except Exception:
        log.exception("proactive message failed")


async def weekly_review(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not cfg.owner_id or db.today().weekday() != 6:  # Sunday
        return
    await post_charts(ctx.bot, "all")
    await proactive(
        ctx,
        cfg.owner_id,
        0,
        "dm",
        "Weekly reflection, review & skill evolution. Call get_overview, get_behavioral_insights(14), study_summary(7), "
        "finance_summary(), video_studio_summary(), and list_skills(). "
        "1) Celebrate real wins: XP earned, streaks, savings goal progress/skipped spends, and video milestones. "
        "2) Highlight behavioral patterns (peak hours, over-planning ratio, rolled-over tasks) and update_self_model "
        "with any durable pattern learned this week. "
        "3) Weekly Skill Evolution: if you spotted a clear recurring lesson or owner preference this week, refine or add "
        "AT MOST 1-2 concise playbooks via save_skill (don't overfit to a single off-day!). "
        "4) End with: 3 focused priorities for next week, 1 small life experiment, and a crisp 2-line '🧠 What I Learned & Updated' note.",
    )


async def cmd_setup_hq(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Create all 7 Remy HQ topics automatically in this supergroup and save their IDs to agent.db."""
    if update.effective_user.id != cfg.owner_id:
        return
    m = update.effective_message
    chat = update.effective_chat
    if not m or not chat or chat.type not in ("supergroup", "group"):
        await m.reply_text("Run /setup_hq inside your private Remy HQ group (with Topics turned ON and Remy added as Admin)!")
        return

    saved = db.get_json_state("hq_config", {})
    existing_topics: dict[str, int] = dict(saved.get("topics") or {}) if saved.get("group_id") == chat.id else {}
    created: list[str] = []
    skipped: list[str] = []

    for mode_key, title, welcome in HQ_DEFAULT_TOPICS:
        if existing_topics.get(mode_key):
            skipped.append(title)
            continue
        try:
            topic = await ctx.bot.create_forum_topic(chat_id=chat.id, name=title)
            tid = topic.message_thread_id
            existing_topics[mode_key] = tid
            created.append(title)
            await ctx.bot.send_message(chat.id, welcome, message_thread_id=tid)
        except Exception as ex:
            log.exception("failed to create topic %s", title)
            await m.reply_text(
                f"Couldn't create topic '{title}' ({type(ex).__name__}: {ex}).\n\n"
                "Make sure in this group:\n"
                "1) Topics are turned ON (Group Edit -> Topics)\n"
                "2) Remy is an Admin with 'Manage Topics' permission."
            )
            if existing_topics:
                db.set_json_state("hq_config", {"group_id": chat.id, "topics": existing_topics})
            return

    db.set_json_state("hq_config", {"group_id": chat.id, "topics": existing_topics})
    msg = f"✅ Remy HQ is ready! Created {len(created)} topic(s)"
    if skipped:
        msg += f" ({len(skipped)} already existed)"
    msg += " and saved all IDs automatically — no .env editing or restart needed!"
    await m.reply_text(msg)


def food_prompt(prompt: str):
    async def job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
        f_chat, f_thread = _food_target()
        if f_chat and db.get_state("day_started") == db.today().isoformat():
            await proactive(ctx, f_chat, f_thread, "food", prompt)

    return job


async def daily_french_drill(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    fr_chat, fr_thread = _french_target()
    if fr_chat and db.get_state("day_started") == db.today().isoformat():
        await proactive(
            ctx,
            fr_chat,
            fr_thread,
            "french",
            "Daily 5-minute French TCF B2 micro-drill: call french_status() and get_due_french_vocab(4). "
            "Give ONE crisp, engaging TCF-style prompt targeting today's weakest pillar (invite a quick text or voice-note reply) "
            "plus quiz 2-3 due flashcards if any.",
        )


def main() -> None:
    if not cfg.telegram_token:
        raise RuntimeError("TELEGRAM_TOKEN is missing from .env")
    app = Application.builder().token(cfg.telegram_token).build()
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("setup_hq", cmd_setup_hq))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("plan", cmd_plan))
    app.add_handler(CommandHandler("goals", cmd_goals))
    app.add_handler(CommandHandler("rewards", cmd_rewards))
    app.add_handler(CommandHandler("finance", cmd_finance))
    app.add_handler(CommandHandler("french", cmd_french))
    app.add_handler(CommandHandler("weight", cmd_weight))
    app.add_handler(CommandHandler("videos", cmd_videos))
    app.add_handler(CommandHandler("rescue", cmd_rescue))
    app.add_handler(CommandHandler("charts", cmd_charts))
    app.add_handler(CommandHandler("insights", cmd_insights))
    app.add_handler(CommandHandler("skills", cmd_skills))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(
        MessageHandler((filters.TEXT | filters.VOICE | filters.AUDIO | filters.PHOTO) & ~filters.COMMAND, on_message)
    )

    jq = app.job_queue
    jq.run_repeating(check_due, interval=60, first=10)
    jq.run_repeating(tick, interval=300, first=30)
    jq.run_daily(morning_prompt, time=dt.time(cfg.wake_hour, cfg.wake_minute, tzinfo=cfg.tz))
    jq.run_daily(night_review, time=dt.time(cfg.night_hour, 0, tzinfo=cfg.tz))
    jq.run_daily(weekly_review, time=dt.time(max(cfg.night_hour - 3, 0), 0, tzinfo=cfg.tz))

    for hhmm in cfg.food_check_times:
        try:
            hh, mm = (int(x) for x in hhmm.split(":"))
        except ValueError:
            log.warning("Ignoring bad FOOD_CHECK_TIMES entry %r", hhmm)
            continue
        if hh < 11:
            p = "Morning food check: call food_today, then ask in ONE short line what they plan to eat today."
        elif hh < 17:
            p = "Midday food check: call food_today, then in 1-2 lines ask what they've eaten so far (or show the total)."
        else:
            p = (
                "Evening food check: call food_today. In 2-3 lines ask what they ate today that isn't logged yet, "
                "and show calories/protein left vs goals."
            )
        jq.run_daily(food_prompt(p), time=dt.time(hh, mm, tzinfo=cfg.tz))
    jq.run_daily(daily_french_drill, time=dt.time(18, 30, tzinfo=cfg.tz))

    hq_gid, _, _ = _hq_state()
    log.info(
        "%s v2 started (model=%s, fast=%s, hq_group=%s, food_target=%s)",
        cfg.bot_name,
        cfg.model,
        cfg.fast_model,
        hq_gid or "dm-only",
        _food_target(),
    )
    app.run_polling()


if __name__ == "__main__":
    main()
