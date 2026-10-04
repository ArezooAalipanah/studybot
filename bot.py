import os, json, html, logging, sqlite3, datetime as dt, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from openai import AsyncOpenAI
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, MessageHandler, CommandHandler, ContextTypes, filters

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # its request URLs contain the bot token
log = logging.getLogger("studybot")

MODEL = os.environ.get("MODEL", "gpt-4o")
BOT_NAME = os.environ.get("BOT_NAME", "Emmy")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "America/Toronto"))
OWNER_ID = int(os.environ["OWNER_ID"])  # only this Telegram user may use private chat
GROUP_IDS = {int(x) for x in os.environ.get("GROUP_IDS", "").split(",") if x.strip()}  # allowed groups
ADMIN_IDS = {OWNER_ID}
ICS_URL = os.environ.get("CALENDAR_ICS_URL", "")  # Google Calendar secret iCal address (read-only)
WAKE_HOUR = int(os.environ.get("WAKE_HOUR", "6"))  # morning brain-dump message
NIGHT_HOUR = int(os.environ.get("NIGHT_HOUR", "21"))  # night review; check-ins stop before this
CHECKIN_HOURS = float(os.environ.get("CHECKIN_HOURS", "2"))
FOOD_CHAT_ID = int(os.environ.get("FOOD_CHAT_ID") or 0)  # separate chat/thread for food tracking
FOOD_THREAD_ID = int(os.environ.get("FOOD_THREAD_ID") or 0)  # optional topic inside that chat
FOOD_EXTRA_IDS = {int(x) for x in os.environ.get("FOOD_EXTRA_IDS", "").split(",") if x.strip()}  # e.g. your other account
USDA_KEY = os.environ.get("USDA_API_KEY", "DEMO_KEY")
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
CREATE TABLE IF NOT EXISTS memory(id INTEGER PRIMARY KEY, fact TEXT);
CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, text TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS habits(id INTEGER PRIMARY KEY, name TEXT, active INT DEFAULT 1);
CREATE TABLE IF NOT EXISTS habit_log(habit_id INT, day TEXT, PRIMARY KEY(habit_id, day));
CREATE TABLE IF NOT EXISTS study_log(id INTEGER PRIMARY KEY, topic TEXT, minutes INT, day TEXT);
CREATE TABLE IF NOT EXISTS chat_history(id INTEGER PRIMARY KEY, chat_id INT, role TEXT, content TEXT);
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY, name TEXT, area TEXT DEFAULT '', status TEXT DEFAULT '',
                                    updated TEXT, active INT DEFAULT 1);
CREATE TABLE IF NOT EXISTS food_log(id INTEGER PRIMARY KEY, day TEXT, time TEXT, meal TEXT, description TEXT,
                                    kcal REAL, protein REAL, carbs REAL, fat REAL);
""")
for _col, _ddl in (("due", "TEXT DEFAULT ''"), ("priority", "INT DEFAULT 2"),  # migrate older todos table
                   ("area", "TEXT DEFAULT ''"), ("project", "TEXT DEFAULT ''")):
    if _col not in [r[1] for r in db.execute("PRAGMA table_info(todos)")]:
        db.execute(f"ALTER TABLE todos ADD COLUMN {_col} {_ddl}")
db.commit()


def get_state(key, default=""):
    r = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def set_state(key, value):
    db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, value)); db.commit()


OBJ = lambda props, req=(): {"type": "object", "properties": props, "required": list(req)}
S, I, N = {"type": "string"}, {"type": "integer"}, {"type": "number"}
STRS = {"type": "array", "items": S}

TOOLS = [
    # --- book group ---
    {"name": "save_progress", "description": "Save the book page of the user who is talking (group).",
     "input_schema": OBJ({"page": I}, ["page"])},
    {"name": "set_book", "description": "Set the group's current book (admin only).",
     "input_schema": OBJ({"title": S, "total_pages": I}, ["title"])},
    {"name": "get_group_status", "description": "Every group member's current page and the book info.",
     "input_schema": OBJ({})},
    {"name": "mention_members", "description": "Post a message in the group tagging all members or only the named ones (admin only).",
     "input_schema": OBJ({"message": S, "names": STRS}, ["message"])},
    {"name": "create_poll", "description": "Create a poll in the chat, e.g. to pick a meeting time.",
     "input_schema": OBJ({"question": S, "options": STRS}, ["question", "options"])},
    # --- reminders ---
    {"name": "set_reminder", "description": "Schedule a reminder. due_local is local ISO time e.g. 2026-10-08T18:00. "
     "repeat: '', 'daily', 'weekly'. mention_all tags the whole group (admin only).",
     "input_schema": OBJ({"text": S, "due_local": S, "repeat": {"type": "string", "enum": ["", "daily", "weekly"]},
                          "mention_all": {"type": "boolean"}}, ["text", "due_local"])},
    {"name": "list_reminders", "description": "List pending reminders in this chat.", "input_schema": OBJ({})},
    {"name": "cancel_reminder", "description": "Cancel a reminder by id.", "input_schema": OBJ({"id": I}, ["id"])},
    {"name": "snooze_reminder", "description": "Push a pending reminder later by N minutes.",
     "input_schema": OBJ({"id": I, "minutes": I}, ["id", "minutes"])},
    # --- personal organiser ---
    {"name": "get_overview", "description": "One-shot snapshot for planning: overdue/today/upcoming/undated todos, "
     "reminders in the next 24h, today's calendar, habits with streaks, project statuses, study minutes this week.",
     "input_schema": OBJ({})},
    {"name": "add_items", "description": "Save many todos/events at once (use for brain dumps). Each item: text, area (one of the "
     "owner's life areas), project (optional), due_local (YYYY-MM-DD or YYYY-MM-DDTHH:MM for time-specific things), "
     "priority 1=high 2=normal 3=low, remind_at (local ISO datetime; also schedules a reminder).",
     "input_schema": OBJ({"items": {"type": "array", "items": OBJ({
         "text": S, "area": S, "project": S, "due_local": S, "priority": I, "remind_at": S}, ["text"])}}, ["items"])},
    {"name": "list_todos", "description": "List all open todos (with ids), including future-dated ones.", "input_schema": OBJ({})},
    {"name": "complete_todos", "description": "Mark todos done by id (one or many).",
     "input_schema": OBJ({"ids": {"type": "array", "items": I}}, ["ids"])},
    {"name": "edit_todo", "description": "Change a todo's text, area, project, due date ('' clears) or priority.",
     "input_schema": OBJ({"id": I, "text": S, "area": S, "project": S, "due_local": S, "priority": I}, ["id"])},
    {"name": "set_areas", "description": "Set the owner's main life areas (e.g. Research, Work, Health, Home, Social). "
     "Replaces the list.", "input_schema": OBJ({"areas": STRS}, ["areas"])},
    {"name": "set_project", "description": "Create/update a project: its area and 'where I left off' status. "
     "active=false archives it.", "input_schema": OBJ({"name": S, "area": S, "status": S, "active": {"type": "boolean"}}, ["name"])},
    {"name": "list_projects", "description": "Active projects with area, last status and when updated.", "input_schema": OBJ({})},
    {"name": "remember", "description": "Store a durable fact about the owner (goals, courses, preferences, routines, "
     "people, diet) so it is known in every future conversation.", "input_schema": OBJ({"fact": S}, ["fact"])},
    {"name": "list_memory", "description": "List stored facts with ids.", "input_schema": OBJ({})},
    {"name": "forget", "description": "Delete a stored fact by id.", "input_schema": OBJ({"id": I}, ["id"])},
    {"name": "save_note", "description": "Save a note, idea or snippet for later.", "input_schema": OBJ({"text": S}, ["text"])},
    {"name": "search_notes", "description": "Search saved notes by keyword (empty query = latest 10).",
     "input_schema": OBJ({"query": S})},
    {"name": "add_habit", "description": "Start tracking a daily habit.", "input_schema": OBJ({"name": S}, ["name"])},
    {"name": "remove_habit", "description": "Stop tracking a habit.", "input_schema": OBJ({"name": S}, ["name"])},
    {"name": "log_habit", "description": "Mark a habit done today (or on day YYYY-MM-DD). Returns the streak.",
     "input_schema": OBJ({"name": S, "day": S}, ["name"])},
    {"name": "habit_status", "description": "All habits with current streak and whether done today.",
     "input_schema": OBJ({})},
    {"name": "log_study", "description": "Log a study session: topic and minutes.",
     "input_schema": OBJ({"topic": S, "minutes": I}, ["topic", "minutes"])},
    {"name": "study_summary", "description": "Minutes studied per topic over the last N days (default 7).",
     "input_schema": OBJ({"days": I})},
    {"name": "get_calendar", "description": "Read the owner's calendar (read-only) for the next N days.",
     "input_schema": OBJ({"days": I})},
    {"name": "search_arxiv", "description": "Search arXiv papers. Returns titles, authors, dates, links, abstracts.",
     "input_schema": OBJ({"query": S, "max_results": I}, ["query"])},
    # --- food ---
    {"name": "lookup_nutrition", "description": "Look up real nutrition data (USDA) for a food. Values are PER 100 g: "
     "kcal, protein_g, carbs_g, fat_g. Scale by the portion in grams yourself. Set branded=true for packaged "
     "products/brands.", "input_schema": OBJ({"query": S, "branded": {"type": "boolean"}}, ["query"])},
    {"name": "log_food", "description": "Record something eaten/drunk with its total calories and macros for the portion.",
     "input_schema": OBJ({"description": S, "meal": {"type": "string", "enum": ["breakfast", "lunch", "dinner", "snack"]},
                          "calories": N, "protein_g": N, "carbs_g": N, "fat_g": N, "day": S}, ["description", "calories"])},
    {"name": "delete_food", "description": "Delete a food log entry by id.", "input_schema": OBJ({"id": I}, ["id"])},
    {"name": "food_today", "description": "Entries, totals and remaining vs goals for a day (default today).",
     "input_schema": OBJ({"day": S})},
    {"name": "set_food_goals", "description": "Set daily goals (calories, optional protein_g).",
     "input_schema": OBJ({"calories": N, "protein_g": N}, ["calories"])},
    {"name": "food_history", "description": "Daily calorie/protein totals for the last N days (default 7).",
     "input_schema": OBJ({"days": I})},
]
TOOL_DEFS = {t["name"]: {"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                         "parameters": t["input_schema"]}} for t in TOOLS}

GROUP_T = {"save_progress", "set_book", "get_group_status", "mention_members", "create_poll", "set_reminder",
           "list_reminders", "cancel_reminder", "snooze_reminder", "search_arxiv"}
FOOD_T = {"lookup_nutrition", "log_food", "delete_food", "food_today", "set_food_goals", "food_history",
          "remember", "list_memory", "forget"}
PRIVATE_T = {"set_reminder", "list_reminders", "cancel_reminder", "snooze_reminder", "get_overview", "add_items",
             "list_todos", "complete_todos", "edit_todo", "set_areas", "set_project", "list_projects", "remember",
             "list_memory", "forget", "save_note", "search_notes", "add_habit", "remove_habit", "log_habit",
             "habit_status", "log_study", "study_summary", "get_calendar", "search_arxiv", "create_poll"}
if not FOOD_CHAT_ID:
    PRIVATE_T |= FOOD_T  # no dedicated food chat configured: handle food in private chat
TOOLSETS = {"group": GROUP_T, "private": PRIVATE_T, "food": FOOD_T}
ADMIN_ONLY = {"set_book", "mention_members"}


def tag(uid, name): return f'<a href="tg://user?id={uid}">{html.escape(name)}</a>'


def today(): return dt.datetime.now(TZ).date()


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


def fetch_nutrition(query, branded=False):
    def search(types):
        url = "https://api.nal.usda.gov/fdc/v1/foods/search?" + urllib.parse.urlencode(
            {"api_key": USDA_KEY, "query": query, "pageSize": 5, "dataType": types})
        return json.loads(urllib.request.urlopen(url, timeout=20).read()).get("foods", [])
    foods = [] if branded else search("Foundation,SR Legacy")  # generic foods first; packaged products only if asked/no match
    foods = foods or search("Branded")

    def val(f, name, unit=None):
        return next((x["value"] for x in f.get("foodNutrients", []) if x.get("nutrientName") == name
                     and (unit is None or x.get("unitName") == unit)), None)
    res = [{"food": f["description"], "brand": f.get("brandOwner", ""), "kcal": val(f, "Energy", "KCAL"),
            "protein_g": val(f, "Protein"), "carbs_g": val(f, "Carbohydrate, by difference"),
            "fat_g": val(f, "Total lipid (fat)"), "per": "100 g"} for f in foods]
    return json.dumps(res) if res else "No results; estimate from general knowledge and say it is an estimate."


def find_habit(name):
    return db.execute("SELECT id,name FROM habits WHERE active=1 AND lower(name) LIKE ?",
                      (f"%{name.lower()}%",)).fetchone()


def streak(hid):
    days = {r[0] for r in db.execute("SELECT day FROM habit_log WHERE habit_id=?", (hid,))}
    d = today()
    if d.isoformat() not in days:  # not logged yet today doesn't break the streak
        d -= dt.timedelta(days=1)
    n = 0
    while d.isoformat() in days:
        n += 1
        d -= dt.timedelta(days=1)
    return n


def habits_state():
    t = today().isoformat()
    return [{"name": n, "streak": streak(h), "done_today": bool(db.execute(
        "SELECT 1 FROM habit_log WHERE habit_id=? AND day=?", (h, t)).fetchone())}
        for h, n in db.execute("SELECT id,name FROM habits WHERE active=1")]


def study_totals(days):
    since = (today() - dt.timedelta(days=days - 1)).isoformat()
    return dict(db.execute("SELECT topic,SUM(minutes) FROM study_log WHERE day>=? GROUP BY topic", (since,)).fetchall())


def areas(): return json.loads(get_state("areas", "[]"))


def projects_rows():
    return db.execute("SELECT name,area,status,updated FROM projects WHERE active=1 ORDER BY area,name").fetchall()


def open_items(include_future=False):
    """Open todos shown in lists: overdue, due today and undated (plus future ones if asked), in priority order."""
    t = today().isoformat()
    rows = db.execute("SELECT id,text,due,priority,area,project FROM todos WHERE done=0").fetchall()
    rows = [r for r in rows if include_future or not r[2] or r[2][:10] <= t]
    rank = lambda r: (0 if r[2] and r[2][:10] < t else 1 if r[2] and r[2][:10] == t else 2, r[3], r[2] or "")
    return sorted(rows, key=rank)


def render_list(rows):
    if not rows:
        return "Nothing open right now. 🎉"
    t, groups = today().isoformat(), {}
    for r in rows:
        groups.setdefault(r[4] or "Other", []).append(r)
    lines = []
    for area, rs in groups.items():
        lines.append(f"\n{area.upper()}")
        for i, text, due, pri, _, proj in rs:
            bits = (["overdue"] if due and due[:10] < t else []) + ([due[11:16]] if len(due) > 10 else [])
            lines.append(f"  {i}. {'❗' if pri == 1 else ''}{text}" + (f" [{proj}]" if proj else "")
                         + (f" ({', '.join(bits)})" if bits else ""))
    return "\n".join(lines).strip()


def overview():
    t = today().isoformat()
    todos = open_items(include_future=True)
    now = dt.datetime.now(dt.timezone.utc)
    soon = db.execute("SELECT id,text,due FROM reminders WHERE done=0 AND chat_id=? AND due<=? ORDER BY due",
                      (OWNER_ID, (now + dt.timedelta(hours=24)).isoformat())).fetchall()
    rem = [(i, x, dt.datetime.fromisoformat(d).astimezone(TZ).strftime("%a %H:%M")) for i, x, d in soon]
    try:
        cal = fetch_calendar(1)
    except Exception as ex:
        cal = f"Calendar error: {ex}"
    return json.dumps({
        "today": t, "fields": "id,text,due,priority,area,project",
        "overdue_todos": [x for x in todos if x[2] and x[2][:10] < t],
        "due_today": [x for x in todos if x[2] and x[2][:10] == t],
        "upcoming_todos": [x for x in todos if x[2] and x[2][:10] > t],
        "undated_todos": [x for x in todos if not x[2]],
        "reminders_next_24h": rem, "calendar_today": cal, "areas": areas(),
        "projects": projects_rows(), "habits": habits_state(), "study_minutes_7d": study_totals(7)})


def food_day(day=None):
    day = day or today().isoformat()
    rows = db.execute("SELECT id,time,meal,description,kcal,protein,carbs,fat FROM food_log WHERE day=? ORDER BY id", (day,)).fetchall()
    tot = {k: round(sum((r[i] or 0) for r in rows)) for k, i in (("kcal", 4), ("protein_g", 5), ("carbs_g", 6), ("fat_g", 7))}
    goals = json.loads(get_state("food_goals", "{}"))
    out = {"day": day, "entries": rows, "totals": tot, "goals": goals}
    if goals.get("calories"):
        out["calories_remaining"] = round(goals["calories"] - tot["kcal"])
    if goals.get("protein_g"):
        out["protein_remaining_g"] = round(goals["protein_g"] - tot["protein_g"])
    return out


async def run_tool(name, a, chat_id, user, bot, mode):
    if name not in TOOLSETS[mode]:
        return "Refused: not available in this chat."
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
        await bot.send_message(chat_id, " ".join(tag(*r) for r in rows) + "\n" + html.escape(a["message"]), parse_mode="HTML")
        return f"Mentioned {len(rows)} people"
    if name == "create_poll":
        await bot.send_poll(chat_id, a["question"], a["options"], is_anonymous=False)
        return "Poll created"
    if name == "set_reminder":
        return add_reminder(chat_id, user.id, a["text"], a["due_local"], a.get("repeat", ""), a.get("mention_all", False))
    if name == "list_reminders":
        rows = db.execute("SELECT id,text,due,repeat FROM reminders WHERE chat_id=? AND done=0 ORDER BY due", (chat_id,)).fetchall()
        return json.dumps([(i, x, dt.datetime.fromisoformat(d).astimezone(TZ).strftime("%a %b %d %H:%M"), r)
                           for i, x, d, r in rows])
    if name == "cancel_reminder":
        db.execute("UPDATE reminders SET done=1 WHERE id=? AND chat_id=?", (a["id"], chat_id)); db.commit()
        return "Cancelled"
    if name == "snooze_reminder":
        row = db.execute("SELECT due FROM reminders WHERE id=? AND chat_id=? AND done=0", (a["id"], chat_id)).fetchone()
        if not row:
            return "No such pending reminder."
        new = max(dt.datetime.fromisoformat(row[0]), dt.datetime.now(dt.timezone.utc)) + dt.timedelta(minutes=a["minutes"])
        db.execute("UPDATE reminders SET due=? WHERE id=?", (new.isoformat(), a["id"])); db.commit()
        return f"Snoozed to {new.astimezone(TZ).strftime('%a %H:%M')}"
    if name == "get_overview":
        return overview()
    if name == "add_items":
        out = []
        for it in a["items"]:
            cur = db.execute("INSERT INTO todos(user_id,text,due,priority,area,project) VALUES(?,?,?,?,?,?)",
                             (user.id, it["text"], it.get("due_local", ""), it.get("priority", 2),
                              it.get("area", ""), it.get("project", "")))
            out.append(f"#{cur.lastrowid} {it['text']}")
            if it.get("remind_at"):
                add_reminder(chat_id, user.id, it["text"], it["remind_at"])
        db.commit(); return "Saved: " + "; ".join(out)
    if name == "list_todos":
        return json.dumps(open_items(include_future=True))
    if name == "complete_todos":
        db.executemany("UPDATE todos SET done=1 WHERE id=?", [(i,) for i in a["ids"]]); db.commit()
        return f"Completed {len(a['ids'])}"
    if name == "edit_todo":
        for col, key in (("text", "text"), ("area", "area"), ("project", "project"), ("due", "due_local"), ("priority", "priority")):
            if key in a:
                db.execute(f"UPDATE todos SET {col}=? WHERE id=?", (a[key], a["id"]))
        db.commit(); return "Updated"
    if name == "set_areas":
        set_state("areas", json.dumps(a["areas"])); return "Areas saved"
    if name == "set_project":
        row = db.execute("SELECT id FROM projects WHERE lower(name)=?", (a["name"].lower(),)).fetchone()
        now = today().isoformat()
        if row:
            for col in ("area", "status"):
                if col in a:
                    db.execute(f"UPDATE projects SET {col}=? WHERE id=?", (a[col], row[0]))
            if "active" in a:
                db.execute("UPDATE projects SET active=? WHERE id=?", (int(a["active"]), row[0]))
            db.execute("UPDATE projects SET updated=? WHERE id=?", (now, row[0]))
        else:
            db.execute("INSERT INTO projects(name,area,status,updated) VALUES(?,?,?,?)",
                       (a["name"], a.get("area", ""), a.get("status", ""), now))
        db.commit(); return "Project saved"
    if name == "list_projects":
        return json.dumps(projects_rows())
    if name == "remember":
        db.execute("INSERT INTO memory(fact) VALUES(?)", (a["fact"],)); db.commit(); return "Remembered"
    if name == "list_memory":
        return json.dumps(db.execute("SELECT id,fact FROM memory").fetchall())
    if name == "forget":
        db.execute("DELETE FROM memory WHERE id=?", (a["id"],)); db.commit(); return "Forgotten"
    if name == "save_note":
        db.execute("INSERT INTO notes(text,created) VALUES(?,?)", (a["text"], today().isoformat())); db.commit()
        return "Saved"
    if name == "search_notes":
        return json.dumps(db.execute("SELECT id,text,created FROM notes WHERE text LIKE ? ORDER BY id DESC LIMIT 10",
                                     (f"%{a.get('query', '')}%",)).fetchall())
    if name == "add_habit":
        db.execute("INSERT INTO habits(name) VALUES(?)", (a["name"],)); db.commit(); return "Habit added"
    if name == "remove_habit":
        h = find_habit(a["name"])
        if not h:
            return "No such habit."
        db.execute("UPDATE habits SET active=0 WHERE id=?", (h[0],)); db.commit(); return f"Removed {h[1]}"
    if name == "log_habit":
        h = find_habit(a["name"])
        if not h:
            return "No such habit. Add it first with add_habit."
        db.execute("INSERT OR IGNORE INTO habit_log VALUES(?,?)", (h[0], a.get("day") or today().isoformat())); db.commit()
        return f"Logged {h[1]}. Streak: {streak(h[0])} days"
    if name == "habit_status":
        return json.dumps(habits_state())
    if name == "log_study":
        db.execute("INSERT INTO study_log(topic,minutes,day) VALUES(?,?,?)", (a["topic"], a["minutes"], today().isoformat()))
        db.commit(); return f"Logged {a['minutes']} min of {a['topic']}"
    if name == "study_summary":
        return json.dumps(study_totals(a.get("days", 7)))
    if name == "get_calendar":
        return fetch_calendar(a.get("days", 7))
    if name == "search_arxiv":
        return fetch_arxiv(a["query"], a.get("max_results", 5))
    if name == "lookup_nutrition":
        return fetch_nutrition(a["query"], a.get("branded", False))
    if name == "log_food":
        cur = db.execute("INSERT INTO food_log(day,time,meal,description,kcal,protein,carbs,fat) VALUES(?,?,?,?,?,?,?,?)",
                         (a.get("day") or today().isoformat(), dt.datetime.now(TZ).strftime("%H:%M"), a.get("meal", ""),
                          a["description"], a["calories"], a.get("protein_g"), a.get("carbs_g"), a.get("fat_g")))
        db.commit(); return f"Logged (id {cur.lastrowid}). " + json.dumps(food_day(a.get("day")))
    if name == "delete_food":
        db.execute("DELETE FROM food_log WHERE id=?", (a["id"],)); db.commit(); return "Deleted"
    if name == "food_today":
        return json.dumps(food_day(a.get("day")))
    if name == "set_food_goals":
        set_state("food_goals", json.dumps({k: v for k, v in a.items() if v})); return "Goals saved"
    if name == "food_history":
        since = (today() - dt.timedelta(days=a.get("days", 7) - 1)).isoformat()
        return json.dumps(db.execute("SELECT day,ROUND(SUM(kcal)),ROUND(SUM(protein)) FROM food_log WHERE day>=? "
                                     "GROUP BY day ORDER BY day", (since,)).fetchall())
    return "Unknown tool"


def add_reminder(chat_id, user_id, text, due_local, repeat="", mention_all=False):
    due = dt.datetime.fromisoformat(due_local).replace(tzinfo=TZ).astimezone(dt.timezone.utc)
    cur = db.execute("INSERT INTO reminders(chat_id,user_id,text,due,mention_all,repeat) VALUES(?,?,?,?,?,?)",
                     (chat_id, user_id, text, due.isoformat(), int(mention_all), repeat))
    db.commit(); return f"Reminder set (id {cur.lastrowid})"


def persona():
    return (f"You are {BOT_NAME}, a warm, sharp, upbeat woman who is the owner's personal chief-of-staff and coach, "
            f"chatting on Telegram. Speak as {BOT_NAME} (she/her). You are not a generic chatbot: you keep their life "
            "organised and moving forward by using your tools, not just talking.")


SYSTEM_PRIVATE = """Daily rhythm you run with the owner:
- ~6am you message them asking for a total brain dump; they reply whenever they wake up, and may keep adding things.
- Every ~2h you send the open list and they tell you what they finished or what's new.
- At night you list what remains and ask where they left off on each project.
How to handle messages:
- BRAIN DUMP (many items, any order, rambling): extract EVERY item. Call add_items ONCE with all of them. Give each an
  area from the owner's life areas (below), a project if it clearly belongs to one, a priority (1 = urgent/important
  /deadline, 2 normal, 3 low) and a due_local: a date for day-specific things, date+time for meetings/appointments
  (YYYY-MM-DDTHH:MM). For time-specific events also set remind_at (default 30 minutes before; at the time for things
  like calls the owner is hosting). Shopping/errands get area Home/Errands (or the closest area) and the day they said.
  Never drop an item; if something is vague, still save it and ask one short clarifying question afterwards.
  Then reply with the organised plan: first anything time-specific today in time order, then the rest grouped by area
  and ordered by priority, then a short "later this week / dated" section, then "anything I missed?".
- "done X, Y": call complete_todos with the matching ids (use the list in the recent conversation or list_todos).
  Celebrate briefly. If something was only partly done, edit_todo or set_project status instead.
- Night/project updates: when the owner says where they stopped on a project, call set_project with a concise status
  ("where I left off") and, if needed, add_items for the next steps.
- "remind me ..." (a specific time/day): set_reminder; if it is also a task, add_items with remind_at.
- Capture, don't interrogate. Ask only when essential (e.g. no time given for a reminder).
- Durable facts (routines, goals, courses, preferences, people) -> remember. If no life areas are set yet, early on ask
  which main areas of life they want to manage (e.g. Research, Work, Health, Home, Social, Learning) and save with
  set_areas; also ask about their current projects and save with set_project. Never ask for what you already know.
- Planning questions: call get_overview, then give a short prioritised plan with realistic time blocks; gently flag
  overdue items, streaks and neglected projects. Encouraging, never nagging.
- Habits/study: log_habit / log_study whenever they report doing something.
- Teaching math: intuition first, then rigor; small examples/exercises; plain-text math (x^2, sqrt(x), integral of ...).
- Research: search_arxiv; never invent links.
- Food belongs in the separate Food chat when one exists; otherwise handle it yourself with the food tools."""

SYSTEM_GROUP = """You are in a book study group chat. Track reading progress, tag people, create meeting polls, schedule
reminders, ask how far everyone has read, suggest discussion questions. Never reveal anything private about the owner."""

SYSTEM_FOOD = """This is the owner's separate Food chat. You are their friendly nutrition coach. Be practical and brief.
- When they say what they ate/drank: work out portions (assume a typical portion if unstated; only ask if it changes the
  calories a lot). For whole/common foods call lookup_nutrition (values are per 100 g) and scale by the grams; for
  restaurant/prepared dishes estimate and say "about". Then ALWAYS call log_food with the portion's total calories and
  macros, and reply: what you logged (kcal, protein/carbs/fat), today's total so far, calories and protein remaining
  vs their goals, and one useful tip. Use the id when they want to fix or delete an entry (delete_food then re-log).
- When they say what they PLAN to eat: estimate it the same way (without logging) and tell them how it fits the day.
- When asked what to eat: suggest 2-3 concrete options that fit remaining calories/protein and known preferences.
- If no daily goals are set, ask once for a calorie target (and protein if they track it) and save with set_food_goals.
- Save lasting diet facts (allergies, dislikes, diet style, goals) with remember.
- Scheduled prompts: ask what they plan to eat / what they've eaten so far, never guilt-trip. Numbers are estimates and
  this is not medical advice; mention that only if they ask about health conditions."""


def load_history(chat_id):
    rows = db.execute("SELECT role,content FROM chat_history WHERE chat_id=? ORDER BY id DESC LIMIT 14", (chat_id,)).fetchall()
    return [{"role": r, "content": c} for r, c in reversed(rows)]


def save_turns(chat_id, *turns):
    db.executemany("INSERT INTO chat_history(chat_id,role,content) VALUES(?,?,?)", [(chat_id, r, c) for r, c in turns])
    db.execute("DELETE FROM chat_history WHERE chat_id=? AND id NOT IN "
               "(SELECT id FROM chat_history WHERE chat_id=? ORDER BY id DESC LIMIT 100)", (chat_id, chat_id))
    db.commit()


async def run_agent(chat_id, user, text, bot, mode):
    now = dt.datetime.now(TZ).strftime("%A %Y-%m-%d %H:%M")
    system = persona() + "\n" + {"private": SYSTEM_PRIVATE, "group": SYSTEM_GROUP, "food": SYSTEM_FOOD}[mode]
    system += f"\nCurrent local time: {now} ({TZ.key}). Chat: {mode}."
    if mode != "group":
        facts = db.execute("SELECT id,fact FROM memory").fetchall()
        if facts:
            system += "\nKnown facts about the owner:\n" + "\n".join(f"- [{i}] {f}" for i, f in facts)
    if mode == "private":
        system += f"\nOwner's life areas: {', '.join(areas()) or '(none set yet)'}."
        pr = projects_rows()
        if pr:
            system += "\nProjects (name | area | where left off | updated):\n" + "\n".join(" | ".join(map(str, p)) for p in pr)
    if mode == "food":
        g = get_state("food_goals")
        system += f"\nDaily goals: {g or '(not set)'}. Today so far: {json.dumps(food_day()['totals'])}."
    content = f"{user.first_name}: {text}"
    msgs = [{"role": "system", "content": system}] + load_history(chat_id) + [{"role": "user", "content": content}]
    tools = [TOOL_DEFS[n] for n in TOOLS_ORDER if n in TOOLSETS[mode]]
    reply = ""
    for _ in range(8):  # cap tool-call rounds
        resp = await client.chat.completions.create(model=MODEL, messages=msgs, tools=tools)
        msg = resp.choices[0].message
        msgs.append(msg)
        if not msg.tool_calls:
            reply = msg.content or ""
            break
        for tc in msg.tool_calls:
            try:
                out = await run_tool(tc.function.name, json.loads(tc.function.arguments or "{}"),
                                     chat_id, user, bot, mode)
            except Exception as ex:
                log.exception("tool %s failed", tc.function.name)
                out = f"Error: {ex}"
            msgs.append({"role": "tool", "tool_call_id": tc.id, "content": str(out)})
    save_turns(chat_id, ("user", content), ("assistant", reply or "ok"))
    return reply


TOOLS_ORDER = [t["name"] for t in TOOLS]


async def send_long(bot, chat_id, text, **kw):
    for i in range(0, len(text), 4000):
        await bot.send_message(chat_id, text[i:i + 4000], **kw)


async def say(bot, chat_id, text):
    """Send a scheduled message and record it so the owner's reply has context."""
    kw = {"message_thread_id": FOOD_THREAD_ID} if chat_id == FOOD_CHAT_ID and FOOD_THREAD_ID else {}
    await send_long(bot, chat_id, text, **kw)
    save_turns(chat_id, ("assistant", text))


def touch_owner():
    now = dt.datetime.now(TZ)
    set_state("last_owner_msg", now.isoformat())
    if now.hour >= 4 and get_state("day_started") != now.date().isoformat():  # first message of the day starts check-ins
        set_state("day_started", now.date().isoformat())
        set_state("last_checkin", now.isoformat())


def in_food_chat(m):
    return bool(FOOD_CHAT_ID) and m.chat.id == FOOD_CHAT_ID and (not FOOD_THREAD_ID or m.message_thread_id == FOOD_THREAD_ID)


async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = update.effective_message
    if not m or not m.text:
        return
    chat, user = update.effective_chat, update.effective_user
    if in_food_chat(m):
        if user.id != OWNER_ID and user.id not in FOOD_EXTRA_IDS:
            return
        mode = "food"
    elif chat.type in ("group", "supergroup"):
        if chat.id == FOOD_CHAT_ID or (GROUP_IDS and chat.id not in GROUP_IDS):
            return
        replied = m.reply_to_message and m.reply_to_message.from_user.id == ctx.bot.id
        if f"@{ctx.bot.username.lower()}" not in m.text.lower() and not replied:
            return
        mode = "group"
    elif user.id == OWNER_ID:
        mode = "private"
    else:
        return
    if user.id == OWNER_ID:
        touch_owner()
    text = m.text.replace(f"@{ctx.bot.username}", "").strip()
    await ctx.bot.send_chat_action(chat.id, "typing", message_thread_id=m.message_thread_id if m.is_topic_message else None)
    try:
        reply = await run_agent(chat.id, user, text, ctx.bot, mode)
    except Exception as ex:
        log.exception("agent failed")
        reply = f"Sorry, something went wrong ({type(ex).__name__}). Check the terminal log."
    if reply:
        await send_long(ctx.bot, chat.id, reply, reply_to_message_id=m.id)


HELP = f"""Hi, I'm {BOT_NAME}! Just talk to me normally.
Every morning I'll ask for your full brain dump (tasks, meetings, errands, worries, in any order) and sort it by area and priority. During the day I check in every couple of hours, and at night I ask where you left off on each project.
Examples:
- "remind me Friday 5pm to submit the form"
- "done: emails and groceries"
- "what should I do today?"
- "track habit: read 20 pages"
- "studied linear algebra 90 min"
- "my main areas are Research, Teaching, Health, Home"
Food goes in the Food chat (use /id there to get its id)."""


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private" and update.effective_user.id != OWNER_ID:
        return
    await update.effective_message.reply_text(HELP)


async def cmd_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    m = update.effective_message
    await m.reply_text(f"chat id: {update.effective_chat.id}\nthread id: {m.message_thread_id or '(none)'}")


async def check_due(ctx: ContextTypes.DEFAULT_TYPE):
    now = dt.datetime.now(dt.timezone.utc)
    for rid, chat_id, text, mall, rep, due in db.execute(
            "SELECT id,chat_id,text,mention_all,repeat,due FROM reminders WHERE done=0 AND due<=?",
            (now.isoformat(),)).fetchall():
        prefix = ""
        if mall:
            people = db.execute("SELECT user_id,name FROM members WHERE chat_id=?", (chat_id,)).fetchall()
            prefix = " ".join(tag(*p) for p in people) + "\n"
        msg = f"⏰ {prefix}{html.escape(text)}"
        if chat_id == OWNER_ID:
            msg += f"\n(reminder #{rid}; say 'snooze {rid} 30 min' to delay)"
        try:
            await ctx.bot.send_message(chat_id, msg, parse_mode="HTML")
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


async def morning_prompt(ctx: ContextTypes.DEFAULT_TYPE):
    parts = [f"Good morning! ☀️ Happy {dt.datetime.now(TZ).strftime('%A')} — it's {BOT_NAME}."]
    rows = open_items()
    if rows:
        parts.append("Carried over and still open:\n" + render_list(rows))
    pr = [p for p in projects_rows() if p[2]]
    if pr:
        parts.append("Where you left off:\n" + "\n".join(f"• {p[0]}: {p[2]}" for p in pr))
    if ICS_URL:
        try:
            parts.append("Calendar today:\n" + fetch_calendar(1))
        except Exception:
            log.exception("calendar failed")
    parts.append("Now brain-dump EVERYTHING on your mind, in any order: tasks, meetings and appointments (with times), "
                 "errands and shopping, things to remember, worries, ideas. Reply whenever you're up — and keep adding "
                 "things during the day. I'll sort, group and prioritise it all.")
    await say(ctx.bot, OWNER_ID, "\n\n".join(parts))


async def tick(ctx: ContextTypes.DEFAULT_TYPE):
    """Every 5 min: send the 2-hourly check-in once the day has started and the owner isn't mid-conversation."""
    now = dt.datetime.now(TZ)
    if get_state("day_started") != now.date().isoformat() or now.hour >= NIGHT_HOUR:
        return
    last = dt.datetime.fromisoformat(get_state("last_checkin"))
    idle = now - dt.datetime.fromisoformat(get_state("last_owner_msg"))
    if now - last < dt.timedelta(hours=CHECKIN_HOURS) or idle < dt.timedelta(minutes=20):
        return
    set_state("last_checkin", now.isoformat())
    rows = open_items()
    if rows:
        await say(ctx.bot, OWNER_ID, f"⏱ Check-in ({now:%H:%M}). Still open today:\n{render_list(rows)}\n\n"
                                     "What have you finished since last time? Anything new to add?")


async def night_review(ctx: ContextTypes.DEFAULT_TYPE):
    parts = [f"🌙 Night review. Still open:\n{render_list(open_items())}"]
    pr = projects_rows()
    if pr:
        parts.append("Where did you leave off on each of these?\n" + "\n".join(
            f"• {p[0]}" + (f" (last: {p[2]})" if p[2] else "") for p in pr))
    else:
        parts.append("Tell me what you're working on and where you stopped, and I'll track it for tomorrow.")
    parts.append("Reply with what got done, where you stopped, and anything to move to tomorrow.")
    await say(ctx.bot, OWNER_ID, "\n\n".join(parts))


async def proactive(ctx, chat_id, mode, prompt):
    try:
        reply = await run_agent(chat_id, type("U", (), {"id": OWNER_ID, "first_name": "System"})(), prompt, ctx.bot, mode)
        if reply:
            await say(ctx.bot, chat_id, reply)
    except Exception:
        log.exception("proactive message failed")


async def weekly_review(ctx: ContextTypes.DEFAULT_TYPE):
    if today().weekday() != 6:  # Sunday only
        return
    await proactive(ctx, OWNER_ID, "private",
                    "Weekly review. Call get_overview and study_summary(7). Summarise wins, study time per topic, habit "
                    "streaks, project progress, slipped/overdue items, then propose 3 priorities for next week.")


def food_prompt(prompt):
    async def job(ctx: ContextTypes.DEFAULT_TYPE):
        if get_state("day_started") == today().isoformat():  # don't ping before the owner is up
            await proactive(ctx, FOOD_CHAT_ID, "food", prompt)
    return job


app = Application.builder().token(os.environ["TELEGRAM_TOKEN"]).build()
app.add_handler(CommandHandler(["start", "help"], cmd_start))
app.add_handler(CommandHandler("id", cmd_id))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
jq = app.job_queue
jq.run_repeating(check_due, interval=60, first=10)
jq.run_repeating(tick, interval=300, first=30)
jq.run_daily(morning_prompt, time=dt.time(WAKE_HOUR, 0, tzinfo=TZ))
jq.run_daily(night_review, time=dt.time(NIGHT_HOUR, 0, tzinfo=TZ))
jq.run_daily(weekly_review, time=dt.time(max(NIGHT_HOUR - 3, 0), 0, tzinfo=TZ))
if FOOD_CHAT_ID:
    jq.run_daily(food_prompt("Morning food check: warmly ask what they plan to eat today (call food_today first; mention "
                             "goals and anything already logged)."), time=dt.time(9, 30, tzinfo=TZ))
    jq.run_daily(food_prompt("Midday food check: call food_today. Ask what they've eaten so far if little is logged, "
                             "otherwise show the total and ask what's planned for lunch/dinner."), time=dt.time(14, 0, tzinfo=TZ))
    jq.run_daily(food_prompt("Evening food check: call food_today, ask what dinner/snacks were or will be, and show "
                             "calories and protein remaining."), time=dt.time(20, 0, tzinfo=TZ))
log.info("%s started (food chat: %s)", BOT_NAME, FOOD_CHAT_ID or "not configured")
app.run_polling()
