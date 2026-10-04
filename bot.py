import os, json, sqlite3, datetime as dt, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from openai import AsyncOpenAI
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, MessageHandler, ContextTypes, filters

load_dotenv()
MODEL = os.environ.get("MODEL", "gpt-4o")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "America/Toronto"))
OWNER_ID = int(os.environ["OWNER_ID"])  # only this Telegram user may use private chat
GROUP_IDS = {int(x) for x in os.environ.get("GROUP_IDS", "").split(",") if x.strip()}  # allowed groups
ADMIN_IDS = {OWNER_ID}
ICS_URL = os.environ.get("CALENDAR_ICS_URL", "")  # Google Calendar secret iCal address (read-only)
BRIEFING_HOUR = int(os.environ.get("BRIEFING_HOUR", "8"))
client = AsyncOpenAI()

db = sqlite3.connect("agent.db", check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS members(chat_id INT, user_id INT, name TEXT, page INT DEFAULT 0,
                                   PRIMARY KEY(chat_id, user_id));
CREATE TABLE IF NOT EXISTS reminders(id INTEGER PRIMARY KEY, chat_id INT, user_id INT,
                                     text TEXT, due TEXT, done INT DEFAULT 0, mention_all INT DEFAULT 0,
                                     repeat TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS todos(id INTEGER PRIMARY KEY, user_id INT, text TEXT, done INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS book(chat_id INT PRIMARY KEY, title TEXT, total_pages INT);
""")

OBJ = lambda props, req=(): {"type": "object", "properties": props, "required": list(req)}
S, I = {"type": "string"}, {"type": "integer"}

TOOLS = [
    {"name": "save_progress", "description": "Save the book page of the user who is talking (group).",
     "input_schema": OBJ({"page": I}, ["page"])},
    {"name": "set_book", "description": "Set the group's current book (admin only).",
     "input_schema": OBJ({"title": S, "total_pages": I}, ["title"])},
    {"name": "get_group_status", "description": "Every group member's current page and the book info.",
     "input_schema": OBJ({})},
    {"name": "mention_members", "description": "Post a message in the group tagging all members or only the named ones (admin only).",
     "input_schema": OBJ({"message": S, "names": {"type": "array", "items": S}}, ["message"])},
    {"name": "create_poll", "description": "Create a poll in the chat, e.g. to pick a meeting time.",
     "input_schema": OBJ({"question": S, "options": {"type": "array", "items": S}}, ["question", "options"])},
    {"name": "set_reminder", "description": "Schedule a reminder. due_local is local ISO time e.g. 2026-10-08T18:00. "
     "repeat: '', 'daily', 'weekly'. mention_all tags the whole group (admin only).",
     "input_schema": OBJ({"text": S, "due_local": S, "repeat": {"type": "string", "enum": ["", "daily", "weekly"]},
                          "mention_all": {"type": "boolean"}}, ["text", "due_local"])},
    {"name": "list_reminders", "description": "List pending reminders in this chat.", "input_schema": OBJ({})},
    {"name": "cancel_reminder", "description": "Cancel a reminder by id.", "input_schema": OBJ({"id": I}, ["id"])},
    {"name": "add_todo", "description": "Add a personal todo.", "input_schema": OBJ({"text": S}, ["text"])},
    {"name": "list_todos", "description": "List open todos (with ids).", "input_schema": OBJ({})},
    {"name": "complete_todo", "description": "Mark a todo done by id.", "input_schema": OBJ({"id": I}, ["id"])},
    {"name": "get_calendar", "description": "Read the owner's calendar (read-only) for the next N days.",
     "input_schema": OBJ({"days": I})},
    {"name": "search_arxiv", "description": "Search arXiv papers. Returns titles, authors, dates, links, abstracts.",
     "input_schema": OBJ({"query": S, "max_results": I}, ["query"])},
]

TOOLS = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                           "parameters": t["input_schema"]}} for t in TOOLS]

PRIVATE_ONLY = {"add_todo", "list_todos", "complete_todo", "get_calendar"}  # never leak personal data into groups
ADMIN_ONLY = {"set_book", "mention_members"}


def tag(uid, name): return f'<a href="tg://user?id={uid}">{name}</a>'


def fetch_calendar(days):
    import requests, icalendar, recurring_ical_events
    if not ICS_URL:
        return "Calendar not configured (CALENDAR_ICS_URL missing)."
    cal = icalendar.Calendar.from_ical(requests.get(ICS_URL, timeout=20).content)
    start = dt.datetime.now(TZ)
    evs = recurring_ical_events.of(cal).between(start, start + dt.timedelta(days=days))
    out = []
    for e in evs:
        s = e["DTSTART"].dt
        if isinstance(s, dt.datetime):
            s = s.astimezone(TZ).strftime("%a %b %d %H:%M")
        else:
            s = s.strftime("%a %b %d (all day)")
        out.append((s, str(e.get("SUMMARY", "(no title)"))))
    return json.dumps(sorted(out)) if out else "No events."


def fetch_arxiv(query, n):
    url = "http://export.arxiv.org/api/query?" + urllib.parse.urlencode(
        {"search_query": f"all:{query}", "max_results": n, "sortBy": "submittedDate", "sortOrder": "descending"})
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(urllib.request.urlopen(url, timeout=20).read())
    res = []
    for e in root.findall("a:entry", ns):
        g = lambda t: " ".join((e.findtext(f"a:{t}", "", ns)).split())
        res.append({"title": g("title"), "published": g("published")[:10], "link": g("id"),
                    "authors": [a.findtext("a:name", "", ns) for a in e.findall("a:author", ns)][:4],
                    "abstract": g("summary")[:500]})
    return json.dumps(res) if res else "No results."


async def run_tool(name, a, chat_id, user, bot, is_group):
    if name in PRIVATE_ONLY and is_group:
        return "Refused: this is personal and only available in private chat."
    if (name in ADMIN_ONLY or (name == "set_reminder" and a.get("mention_all"))) and user.id not in ADMIN_IDS:
        return "Refused: admin only."
    if name == "save_progress":
        db.execute("INSERT INTO members(chat_id,user_id,name,page) VALUES(?,?,?,?) "
                   "ON CONFLICT(chat_id,user_id) DO UPDATE SET page=excluded.page, name=excluded.name",
                   (chat_id, user.id, user.first_name, a["page"]))
        db.commit(); return f"Saved page {a['page']}"
    if name == "set_book":
        db.execute("INSERT OR REPLACE INTO book VALUES(?,?,?)", (chat_id, a["title"], a.get("total_pages")))
        db.commit(); return "Book set"
    if name == "get_group_status":
        rows = db.execute("SELECT name,page FROM members WHERE chat_id=?", (chat_id,)).fetchall()
        book = db.execute("SELECT title,total_pages FROM book WHERE chat_id=?", (chat_id,)).fetchone()
        return json.dumps({"book": book, "members": rows})
    if name == "mention_members":
        rows = db.execute("SELECT user_id,name FROM members WHERE chat_id=?", (chat_id,)).fetchall()
        wanted = [n.lower() for n in a.get("names", [])]
        rows = [r for r in rows if not wanted or r[1].lower() in wanted]
        await bot.send_message(chat_id, " ".join(tag(*r) for r in rows) + "\n" + a["message"], parse_mode="HTML")
        return f"Mentioned {len(rows)} people"
    if name == "create_poll":
        await bot.send_poll(chat_id, a["question"], a["options"], is_anonymous=False)
        return "Poll created"
    if name == "set_reminder":
        due = dt.datetime.fromisoformat(a["due_local"]).replace(tzinfo=TZ).astimezone(dt.timezone.utc)
        db.execute("INSERT INTO reminders(chat_id,user_id,text,due,mention_all,repeat) VALUES(?,?,?,?,?,?)",
                   (chat_id, user.id, a["text"], due.isoformat(), int(a.get("mention_all", False)), a.get("repeat", "")))
        db.commit(); return "Reminder set"
    if name == "list_reminders":
        return json.dumps(db.execute("SELECT id,text,due,repeat FROM reminders WHERE chat_id=? AND done=0", (chat_id,)).fetchall())
    if name == "cancel_reminder":
        db.execute("UPDATE reminders SET done=1 WHERE id=? AND chat_id=?", (a["id"], chat_id)); db.commit()
        return "Cancelled"
    if name == "add_todo":
        db.execute("INSERT INTO todos(user_id,text) VALUES(?,?)", (user.id, a["text"])); db.commit(); return "Added"
    if name == "list_todos":
        return json.dumps(db.execute("SELECT id,text FROM todos WHERE user_id=? AND done=0", (user.id,)).fetchall())
    if name == "complete_todo":
        db.execute("UPDATE todos SET done=1 WHERE id=? AND user_id=?", (a["id"], user.id)); db.commit(); return "Done"
    if name == "get_calendar":
        return fetch_calendar(a.get("days", 7))
    if name == "search_arxiv":
        return fetch_arxiv(a["query"], a.get("max_results", 5))
    return "Unknown tool"


history = {}  # chat_id -> recent text-only turns (in memory)

SYSTEM = """You are a personal assistant on Telegram with two jobs.
1) Private chat with your owner: reminders, todos, calendar (read-only), suggesting useful links and arXiv papers,
   and teaching math (explain intuition first, then rigor; give small examples/exercises; use plain text math like
   x^2, sqrt(x), integral of ..., since Telegram doesn't render LaTeX). Be proactive but concise.
2) Group chat for a book study group: track progress, tag people, create meeting polls, schedule reminders, ask how
   far everyone has read, suggest discussion questions.
Never reveal the owner's calendar, todos or private details in a group. Never invent URLs: only share links returned
by tools or ones you're confident exist. Keep replies short and warm."""


async def run_agent(chat_id, user, text, bot, is_group):
    now = dt.datetime.now(TZ).strftime("%A %Y-%m-%d %H:%M")
    system = f"{SYSTEM}\nCurrent local time: {now} ({TZ.key}). Context: {'group chat' if is_group else 'private chat'}."
    user_msg = {"role": "user", "content": f"{user.first_name}: {text}"}
    msgs = [{"role": "system", "content": system}] + history.get(chat_id, [])[-10:] + [user_msg]
    while True:
        resp = await client.chat.completions.create(model=MODEL, messages=msgs, tools=TOOLS)
        msg = resp.choices[0].message
        msgs.append(msg)
        if not msg.tool_calls:
            break
        for tc in msg.tool_calls:
            try:
                out = await run_tool(tc.function.name, json.loads(tc.function.arguments or "{}"),
                                     chat_id, user, bot, is_group)
            except Exception as ex:
                out = f"Error: {ex}"
            msgs.append({"role": "tool", "tool_call_id": tc.id, "content": str(out)})
    reply = msg.content or ""
    history[chat_id] = history.get(chat_id, [])[-10:] + [user_msg, {"role": "assistant", "content": reply or "ok"}]
    return reply


async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = update.effective_message
    if not m or not m.text:
        return
    chat, user = update.effective_chat, update.effective_user
    is_group = chat.type in ("group", "supergroup")
    if is_group:
        if GROUP_IDS and chat.id not in GROUP_IDS:
            return
        replied = m.reply_to_message and m.reply_to_message.from_user.id == ctx.bot.id
        if f"@{ctx.bot.username.lower()}" not in m.text.lower() and not replied:
            return
    elif user.id != OWNER_ID:
        return
    text = m.text.replace(f"@{ctx.bot.username}", "").strip()
    reply = await run_agent(chat.id, user, text, ctx.bot, is_group)
    if reply:
        await m.reply_text(reply)


async def check_due(ctx: ContextTypes.DEFAULT_TYPE):
    now = dt.datetime.now(dt.timezone.utc)
    for rid, chat_id, text, mall, rep, due in db.execute(
            "SELECT id,chat_id,text,mention_all,repeat,due FROM reminders WHERE done=0 AND due<=?",
            (now.isoformat(),)).fetchall():
        prefix = ""
        if mall:
            people = db.execute("SELECT user_id,name FROM members WHERE chat_id=?", (chat_id,)).fetchall()
            prefix = " ".join(tag(*p) for p in people) + "\n"
        await ctx.bot.send_message(chat_id, f"⏰ {prefix}{text}", parse_mode="HTML")
        step = {"daily": dt.timedelta(days=1), "weekly": dt.timedelta(days=7)}.get(rep)
        if step:
            nxt = dt.datetime.fromisoformat(due)
            while nxt <= now:
                nxt += step
            db.execute("UPDATE reminders SET due=? WHERE id=?", (nxt.isoformat(), rid))
        else:
            db.execute("UPDATE reminders SET done=1 WHERE id=?", (rid,))
        db.commit()


async def morning_briefing(ctx: ContextTypes.DEFAULT_TYPE):
    reply = await run_agent(OWNER_ID, type("U", (), {"id": OWNER_ID, "first_name": "System"})(),
                            "Give me my morning briefing: today's calendar, open todos, pending reminders, "
                            "and one short math or learning tip.", ctx.bot, False)
    await ctx.bot.send_message(OWNER_ID, reply)


app = Application.builder().token(os.environ["TELEGRAM_TOKEN"]).build()
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
app.job_queue.run_repeating(check_due, interval=60, first=10)
app.job_queue.run_daily(morning_briefing, time=dt.time(BRIEFING_HOUR, 0, tzinfo=TZ))
app.run_polling()
