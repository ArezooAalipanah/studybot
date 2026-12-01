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
from modules.common import ToolContext, tg_tag
from modules.finance import finance_summary_data
from modules.french import french_status_data
from modules.goals import income_opportunities_data, life_goals_data, weight_trend_data
from modules.learning import behavioral_insights, log_energy_entry
from modules.planner import (
    complete_todo_ids,
    fetch_calendar,
    is_rescue_mode_today,
    open_items,
    render_list,
    rollover_overdue_todos,
)
from modules.projects import projects_rows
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
    kb: list[list[InlineKeyboardButton]] = []
    # Quick Done buttons for top 3 open items
    done_row: list[InlineKeyboardButton] = []
    for r in rows[:3]:
        tid, text = r[0], r[1]
        short = (text[:18] + "…") if len(text) > 19 else text
        done_row.append(InlineKeyboardButton(f"✅ #{tid} {short}", callback_data=f"done:{tid}"))
    if done_row:
        kb.append(done_row)
    # If any task has rolled over 2+ times, offer a 1-tap micro-step split button
    stuck = [r for r in rows if r[6] >= 2]
    if stuck:
        sid = stuck[0][0]
        kb.append([InlineKeyboardButton(f"✂️ Break #{sid} into 10m step", callback_data=f"split:{sid}")])
    kb.append(
        [
            InlineKeyboardButton("⚡1", callback_data="energy:1"),
            InlineKeyboardButton("⚡2", callback_data="energy:2"),
            InlineKeyboardButton("⚡3", callback_data="energy:3"),
            InlineKeyboardButton("⚡4", callback_data="energy:4"),
            InlineKeyboardButton("⚡5", callback_data="energy:5"),
        ]
    )
    kb.append(
        [
            InlineKeyboardButton("🆘 Rescue Mode", callback_data="rescue:on"),
            InlineKeyboardButton("📊 Visuals", callback_data="charts:all"),
        ]
    )
    return InlineKeyboardMarkup(kb)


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

    try:
        reply = await run_agent(
            chat.id, tid, user.id, user.first_name or "Owner", text, ctx.bot, mode, image_bytes=image_bytes, tier=tier
        )
    except Exception as ex:
        log.exception("agent failed")
        reply = f"Sorry, something went wrong ({type(ex).__name__}). Check the log."

    if reply:
        await send_long(ctx.bot, chat.id, reply, reply_to_message_id=m.id)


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

    if data.startswith("done:"):
        todo_id = int(data.split(":")[1])
        res = complete_todo_ids(db, [todo_id])
        if res["completed"]:
            item = res["completed"][0]
            note = f"✅ Done: {item['text']} (+{item['xp']} {item['area']} XP!)"
            if res["leveled_up_areas"]:
                note += f" 🎉 LEVEL UP in {', '.join(res['leveled_up_areas'])}!"
            await q.answer(f"+{item['xp']} XP!", show_alert=False)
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

Quick commands:
/today — Your priorities & open list with 1-tap buttons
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


async def morning_prompt(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not cfg.owner_id:
        return
    rollover_overdue_todos(db)
    parts = [f"Good morning! ☀️ Happy {db.now().strftime('%A')} — it's {cfg.bot_name}."]
    rows = open_items(db)
    if rows:
        parts.append("Still open:\n" + render_list(db, rows))
    stuck = [r for r in rows if r[6] >= 2]
    if stuck:
        parts.append(
            "🔁 Gently flagging rolled-over items — tap a Split button or tell me to turn one into a 10-min starter:\n"
            + "\n".join(f"• #{r[0]} {r[1]} (x{r[6]})" for r in stuck[:3])
        )
    pr = [p for p in projects_rows(db) if p[2]]
    if pr:
        parts.append("Where you left off:\n" + "\n".join(f"• {p[0]}: {p[2]}" for p in pr))
    goals = savings_goals_data(db)
    if goals:
        g = goals[0]
        parts.append(
            f"💰 Goal check — {g['name']}: {g['currency']} {g['current']:,.2f}/{g['target']:,.2f} "
            f"({g['pct']}%, {g['currency']} {g['remaining']:,.2f} left)"
        )
    if cfg.ics_url:
        try:
            parts.append("Calendar today:\n" + await fetch_calendar(cfg, 1))
        except Exception:
            log.exception("calendar failed")
    parts.append(
        "Send a text OR 🎙 voice note brain-dump whenever you're up. I'll sort everything and cap your Top 3 Must-Dos "
        "so today stays realistic!"
    )
    await say(ctx.bot, cfg.owner_id, "\n\n".join(parts), reply_markup=checkin_keyboard(rows), is_auto=True)


async def tick(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Every 5 min: 2-hourly check-in once the day started and owner isn't mid-chat."""
    if not cfg.owner_id:
        return
    now = db.now()
    if db.get_state("day_started") != now.date().isoformat() or now.hour >= cfg.night_hour:
        return
    if is_rescue_mode_today(db):
        return  # Don't nag during Rescue Mode
    last_raw = db.get_state("last_checkin")
    msg_raw = db.get_state("last_owner_msg")
    if not last_raw or not msg_raw:
        return
    last = dt.datetime.fromisoformat(last_raw)
    idle = now - dt.datetime.fromisoformat(msg_raw)
    if now - last < dt.timedelta(hours=cfg.checkin_hours) or idle < dt.timedelta(minutes=20):
        return
    db.set_state("last_checkin", now.isoformat())
    rows = open_items(db)
    if rows:
        await say(
            ctx.bot,
            cfg.owner_id,
            f"⏱ Check-in ({now:%H:%M}) • Today's XP: +{today_xp(db)}\n\n"
            f"{render_list(db, rows)}\n\nTap a win below, log your energy, or tell me what's next:",
            reply_markup=checkin_keyboard(rows),
            is_auto=True,
        )


async def night_review(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not cfg.owner_id:
        return
    xp_t = today_xp(db)
    xp_all = xp_summary(db)
    parts = [
        f"🌙 Night review • You earned +{xp_t} XP today! (Spendable: {xp_all['spendable_xp']} XP)",
        f"Still open:\n{render_list(db, open_items(db))}",
    ]
    pr = projects_rows(db)
    if pr:
        parts.append(
            "Where did you leave off on each project?\n"
            + "\n".join(f"• {p[0]}" + (f" (last: {p[2]})" if p[2] else "") for p in pr)
        )
    parts.append("Reply (text or voice) with what got done, where you stopped, and tap how your energy felt today:")
    await say(ctx.bot, cfg.owner_id, "\n\n".join(parts), reply_markup=energy_keyboard(), is_auto=True)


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
    jq.run_daily(morning_prompt, time=dt.time(cfg.wake_hour, 0, tzinfo=cfg.tz))
    jq.run_daily(night_review, time=dt.time(cfg.night_hour, 0, tzinfo=cfg.tz))
    jq.run_daily(weekly_review, time=dt.time(max(cfg.night_hour - 3, 0), 0, tzinfo=cfg.tz))

    jq.run_daily(
        food_prompt(
            "Morning food check: warmly ask what they plan to eat today (call food_today first; mention goals and anything already logged)."
        ),
        time=dt.time(9, 30, tzinfo=cfg.tz),
    )
    jq.run_daily(
        food_prompt(
            "Midday food check: call food_today. Ask what they've eaten so far if little is logged, otherwise show the total and ask what's planned for lunch/dinner."
        ),
        time=dt.time(14, 0, tzinfo=cfg.tz),
    )
    jq.run_daily(
        food_prompt(
            "Evening food check: call food_today, ask what dinner/snacks were or will be, and show calories and protein remaining."
        ),
        time=dt.time(20, 0, tzinfo=cfg.tz),
    )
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
