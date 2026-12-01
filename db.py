from __future__ import annotations

import datetime as dt
import json
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo


SCHEMA_SQL = """
-- Legacy v1 tables (preserved identically for seamless Pi migration)
CREATE TABLE IF NOT EXISTS members(
    chat_id INT, user_id INT, name TEXT, page INT DEFAULT 0,
    PRIMARY KEY(chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS reminders(
    id INTEGER PRIMARY KEY, chat_id INT, user_id INT,
    text TEXT, due TEXT, done INT DEFAULT 0, mention_all INT DEFAULT 0,
    repeat TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS todos(
    id INTEGER PRIMARY KEY, user_id INT, text TEXT, done INT DEFAULT 0
);
CREATE TABLE IF NOT EXISTS book(
    chat_id INT PRIMARY KEY, title TEXT, total_pages INT
);
CREATE TABLE IF NOT EXISTS memory(
    id INTEGER PRIMARY KEY, fact TEXT
);
CREATE TABLE IF NOT EXISTS notes(
    id INTEGER PRIMARY KEY, text TEXT, created TEXT
);
CREATE TABLE IF NOT EXISTS habits(
    id INTEGER PRIMARY KEY, name TEXT, active INT DEFAULT 1
);
CREATE TABLE IF NOT EXISTS habit_log(
    habit_id INT, day TEXT, PRIMARY KEY(habit_id, day)
);
CREATE TABLE IF NOT EXISTS study_log(
    id INTEGER PRIMARY KEY, topic TEXT, minutes INT, day TEXT
);
CREATE TABLE IF NOT EXISTS chat_history(
    id INTEGER PRIMARY KEY, chat_id INT, role TEXT, content TEXT
);
CREATE TABLE IF NOT EXISTS state(
    key TEXT PRIMARY KEY, value TEXT
);
CREATE TABLE IF NOT EXISTS projects(
    id INTEGER PRIMARY KEY, name TEXT, area TEXT DEFAULT '', status TEXT DEFAULT '',
    updated TEXT, active INT DEFAULT 1
);
CREATE TABLE IF NOT EXISTS food_log(
    id INTEGER PRIMARY KEY, day TEXT, time TEXT, meal TEXT, description TEXT,
    kcal REAL, protein REAL, carbs REAL, fat REAL
);

-- Remy v2 Phase 1 tables: Rewards, Savings Goals, Behavioral Learning & Self-Model
CREATE TABLE IF NOT EXISTS xp_log(
    id INTEGER PRIMARY KEY,
    area TEXT NOT NULL,
    amount INT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rewards_shop(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    cost_xp INT NOT NULL,
    description TEXT DEFAULT '',
    active INT DEFAULT 1
);
CREATE TABLE IF NOT EXISTS reward_redemptions(
    id INTEGER PRIMARY KEY,
    reward_id INT,
    reward_name TEXT NOT NULL,
    cost_xp INT NOT NULL,
    redeemed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS habit_freezes(
    habit_id INT,
    day TEXT,
    PRIMARY KEY(habit_id, day)
);
CREATE TABLE IF NOT EXISTS energy_log(
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    time TEXT NOT NULL,
    energy INT NOT NULL,
    mood TEXT DEFAULT '',
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS self_model(
    section TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS savings_goals(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    target_amount REAL NOT NULL,
    current_amount REAL DEFAULT 0,
    currency TEXT DEFAULT 'USD',
    deadline TEXT DEFAULT '',
    active INT DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS skipped_spends(
    id INTEGER PRIMARY KEY,
    goal_id INT,
    item TEXT NOT NULL,
    amount REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS life_experiments(
    id INTEGER PRIMARY KEY,
    hypothesis TEXT NOT NULL,
    metric TEXT DEFAULT '',
    start_day TEXT NOT NULL,
    end_day TEXT DEFAULT '',
    status TEXT DEFAULT 'active',
    outcome TEXT DEFAULT ''
);

-- Remy v2 Phase 2 tables: Finance Ledger & Video Creation Studio
CREATE TABLE IF NOT EXISTS transactions(
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount REAL NOT NULL,
    category TEXT NOT NULL,
    merchant TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budgets(
    category TEXT PRIMARY KEY,
    monthly_limit REAL NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recurring_bills(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    amount REAL NOT NULL,
    category TEXT DEFAULT 'Bills',
    due_day INT NOT NULL,
    active INT DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS videos(
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    platform TEXT DEFAULT 'YouTube',
    stage TEXT DEFAULT 'idea',
    hook TEXT DEFAULT '',
    outline TEXT DEFAULT '',
    script_notes TEXT DEFAULT '',
    shot_list TEXT DEFAULT '',
    target_publish TEXT DEFAULT '',
    published_day TEXT DEFAULT '',
    views INT DEFAULT 0,
    likes INT DEFAULT 0,
    retention_pct REAL DEFAULT 0,
    retro_notes TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Remy v2 Goal Coach, Weight Loss, Income Growth & French TCF B2 tables
CREATE TABLE IF NOT EXISTS life_goals(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    area TEXT NOT NULL,
    start_value REAL DEFAULT 0,
    current_value REAL DEFAULT 0,
    target_value REAL NOT NULL,
    unit TEXT DEFAULT '',
    direction TEXT DEFAULT 'up',
    deadline TEXT DEFAULT '',
    why TEXT DEFAULT '',
    next_milestone TEXT DEFAULT '',
    active INT DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS weight_log(
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    weight REAL NOT NULL,
    unit TEXT DEFAULT 'kg',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS income_opportunities(
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    stream_type TEXT DEFAULT 'freelance',
    stage TEXT DEFAULT 'idea',
    est_monthly_value REAL DEFAULT 0,
    est_oneoff_value REAL DEFAULT 0,
    next_action TEXT DEFAULT '',
    deadline TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    active INT DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS french_practice(
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    pillar TEXT NOT NULL,
    minutes INT NOT NULL,
    cefr_est TEXT DEFAULT '',
    score_pct REAL DEFAULT 0,
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS french_vocab(
    id INTEGER PRIMARY KEY,
    term TEXT NOT NULL,
    meaning TEXT NOT NULL,
    example TEXT DEFAULT '',
    category TEXT DEFAULT 'general',
    interval_days INT DEFAULT 1,
    ease REAL DEFAULT 2.5,
    reps INT DEFAULT 0,
    next_review TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_log(
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    time TEXT NOT NULL,
    event TEXT NOT NULL,
    todo_id INT,
    text TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tcf_mocks(
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    co_score TEXT DEFAULT '',
    ce_score TEXT DEFAULT '',
    ee_score TEXT DEFAULT '',
    eo_score TEXT DEFAULT '',
    overall_cefr TEXT DEFAULT '',
    weakest_area TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
"""

COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    # Existing v1 todo columns (for older DBs)
    ("todos", "due", "TEXT DEFAULT ''"),
    ("todos", "priority", "INT DEFAULT 2"),
    ("todos", "area", "TEXT DEFAULT ''"),
    ("todos", "project", "TEXT DEFAULT ''"),
    # New v2 behavioral telemetry columns on todos
    ("todos", "created_at", "TEXT DEFAULT ''"),
    ("todos", "completed_at", "TEXT DEFAULT ''"),
    ("todos", "rollover_count", "INT DEFAULT 0"),
    ("todos", "last_rolled", "TEXT DEFAULT ''"),
    ("todos", "effort_min", "INT DEFAULT 0"),
    ("todos", "is_mit", "INT DEFAULT 0"),
    # New v2 telemetry columns on study_log & chat_history
    ("study_log", "created_at", "TEXT DEFAULT ''"),
    ("study_log", "focus_score", "INT DEFAULT 0"),
    ("chat_history", "thread_id", "INT DEFAULT 0"),
    ("chat_history", "created_at", "TEXT DEFAULT ''"),
    # Video script workshop + optional Google Doc link
    ("videos", "script_json", "TEXT DEFAULT '{}'"),
    ("videos", "google_doc_id", "TEXT DEFAULT ''"),
]


class Database:
    def __init__(self, path: str, tz: ZoneInfo):
        self.path = path
        self.tz = tz
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    def _migrate(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        for table, col, ddl in COLUMN_MIGRATIONS:
            cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        self.conn.commit()

    def now(self) -> dt.datetime:
        return dt.datetime.now(self.tz)

    def today(self) -> dt.date:
        return self.now().date()

    def now_iso(self) -> str:
        return self.now().isoformat(timespec="seconds")

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def executemany(self, sql: str, seq: list[tuple[Any, ...]]) -> sqlite3.Cursor:
        return self.conn.executemany(sql, seq)

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # --- key/value state helpers ---
    def get_state(self, key: str, default: str = "") -> str:
        row = self.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_state(self, key: str, value: str) -> None:
        self.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, value))
        self.commit()

    def get_json_state(self, key: str, default: Any) -> Any:
        raw = self.get_state(key)
        if not raw:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    def set_json_state(self, key: str, value: Any) -> None:
        self.set_state(key, json.dumps(value))

    # --- conversation history per (chat_id, thread_id) ---
    def load_history(self, chat_id: int, thread_id: int = 0, limit: int = 16) -> list[dict[str, str]]:
        rows = self.execute(
            "SELECT role, content FROM chat_history WHERE chat_id=? AND COALESCE(thread_id, 0)=? "
            "ORDER BY id DESC LIMIT ?",
            (chat_id, thread_id or 0, limit),
        ).fetchall()
        return [{"role": r, "content": c} for r, c in reversed(rows)]

    def save_turns(
        self,
        chat_id: int,
        *turns: tuple[str, str],
        thread_id: int = 0,
        replace_last_auto: bool = False,
    ) -> None:
        ts = self.now_iso()
        tid = thread_id or 0
        if replace_last_auto:
            # Avoid stacking unattended scheduled check-ins that evict real user conversations
            last = self.execute(
                "SELECT id, role FROM chat_history WHERE chat_id=? AND COALESCE(thread_id, 0)=? "
                "ORDER BY id DESC LIMIT 1",
                (chat_id, tid),
            ).fetchone()
            if last and last[1] == "assistant":
                self.execute("DELETE FROM chat_history WHERE id=?", (last[0],))
        self.executemany(
            "INSERT INTO chat_history(chat_id, role, content, thread_id, created_at) VALUES(?,?,?,?,?)",
            [(chat_id, r, c, tid, ts) for r, c in turns],
        )
        # Keep up to 400 recent messages per room so historical search stays useful without growing unbounded
        self.execute(
            "DELETE FROM chat_history WHERE chat_id=? AND COALESCE(thread_id, 0)=? AND id NOT IN ("
            "SELECT id FROM chat_history WHERE chat_id=? AND COALESCE(thread_id, 0)=? ORDER BY id DESC LIMIT 400)",
            (chat_id, tid, chat_id, tid),
        )
        self.commit()
