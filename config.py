from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")


def _int_env(key: str, default: int = 0) -> int:
    val = os.environ.get(key, "").strip()
    return int(val) if val else default


def _int_set_env(key: str) -> set[int]:
    return {int(x) for x in os.environ.get(key, "").split(",") if x.strip()}


@dataclass
class Config:
    # Identity & timezone
    bot_name: str = field(default_factory=lambda: os.environ.get("BOT_NAME", "Remy"))
    tz_name: str = field(default_factory=lambda: os.environ.get("TIMEZONE", "America/Toronto"))

    # LLM settings (model-agnostic: default OpenAI, easy swap via LLM_PROVIDER / LLM_BASE_URL)
    llm_provider: str = field(default_factory=lambda: os.environ.get("LLM_PROVIDER", "openai").lower())
    llm_base_url: str = field(default_factory=lambda: os.environ.get("LLM_BASE_URL", "").strip())
    llm_api_key: str = field(
        default_factory=lambda: os.environ.get("LLM_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
    )
    model: str = field(default_factory=lambda: os.environ.get("MODEL", "gpt-6-luna"))
    fast_model: str = field(
        default_factory=lambda: os.environ.get("FAST_MODEL", "").strip()
        or os.environ.get("MODEL", "gpt-6-luna")
    )
    transcribe_model: str = field(
        default_factory=lambda: os.environ.get("TRANSCRIBE_MODEL", "gpt-4o-mini-transcribe")
    )

    # Telegram auth & routing
    telegram_token: str = field(default_factory=lambda: os.environ.get("TELEGRAM_TOKEN", ""))
    owner_id: int = field(default_factory=lambda: _int_env("OWNER_ID", 0))
    group_ids: set[int] = field(default_factory=lambda: _int_set_env("GROUP_IDS"))

    # Private HQ Supergroup with Topics (all optional; falls back cleanly to DM + legacy FOOD_CHAT_ID)
    hq_group_id: int = field(default_factory=lambda: _int_env("HQ_GROUP_ID", 0))
    topic_finance: int = field(default_factory=lambda: _int_env("TOPIC_FINANCE", 0))
    topic_videos: int = field(default_factory=lambda: _int_env("TOPIC_VIDEOS", 0))
    topic_food: int = field(default_factory=lambda: _int_env("TOPIC_FOOD", 0))
    topic_projects: int = field(default_factory=lambda: _int_env("TOPIC_PROJECTS", 0))
    topic_french: int = field(default_factory=lambda: _int_env("TOPIC_FRENCH", 0))
    topic_visuals: int = field(default_factory=lambda: _int_env("TOPIC_VISUALS", 0))
    topic_inbox: int = field(default_factory=lambda: _int_env("TOPIC_INBOX", 0))

    # Legacy food chat support (100% backward compatible with StudyBot v1)
    food_chat_id: int = field(default_factory=lambda: _int_env("FOOD_CHAT_ID", 0))
    food_thread_id: int = field(default_factory=lambda: _int_env("FOOD_THREAD_ID", 0))
    food_extra_ids: set[int] = field(default_factory=lambda: _int_set_env("FOOD_EXTRA_IDS"))

    # Schedule & external integrations
    wake_hour: int = field(default_factory=lambda: _int_env("WAKE_HOUR", 7))
    wake_minute: int = field(default_factory=lambda: _int_env("WAKE_MINUTE", 30))
    night_hour: int = field(default_factory=lambda: _int_env("NIGHT_HOUR", 21))
    # Day plan pacing: nudge once if a task sits untouched this long; length of a "☕ Break"
    nudge_minutes: int = field(default_factory=lambda: _int_env("NUDGE_MINUTES", 90))
    break_minutes: int = field(default_factory=lambda: _int_env("BREAK_MINUTES", 20))
    # Comma-separated HH:MM times for food check-ins (empty = off). e.g. "09:30,14:00,20:00"
    food_check_times: list[str] = field(
        default_factory=lambda: [t.strip() for t in os.environ.get("FOOD_CHECK_TIMES", "20:00").split(",") if t.strip()]
    )
    ics_url: str = field(default_factory=lambda: os.environ.get("CALENDAR_ICS_URL", "").strip())
    usda_key: str = field(default_factory=lambda: os.environ.get("USDA_API_KEY", "DEMO_KEY").strip())
    google_sa_file: str = field(
        default_factory=lambda: os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    )
    db_path: str = field(default_factory=lambda: os.environ.get("DB_PATH", "agent.db"))
    skills_dir: str = field(
        default_factory=lambda: os.environ.get("SKILLS_DIR", "").strip()
        or str(Path(__file__).resolve().parent / "skills")
    )

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)

    @property
    def admin_ids(self) -> set[int]:
        return {self.owner_id} if self.owner_id else set()

    @property
    def effective_food_target(self) -> tuple[int, int]:
        """Return (chat_id, thread_id) for dedicated food chat/topic, or (0, 0) if handled in DM."""
        if self.hq_group_id and self.topic_food:
            return (self.hq_group_id, self.topic_food)
        if self.food_chat_id:
            return (self.food_chat_id, self.food_thread_id)
        return (0, 0)

    @property
    def effective_visuals_target(self) -> tuple[int, int]:
        """Return (chat_id, thread_id) for posting charts; defaults to owner DM if #Visuals isn't configured."""
        if self.hq_group_id and self.topic_visuals:
            return (self.hq_group_id, self.topic_visuals)
        return (self.owner_id, 0)

    def topic_map(self) -> dict[int, str]:
        mapping: dict[int, str] = {}
        for tid, name in (
            (self.topic_finance, "finance"),
            (self.topic_videos, "videos"),
            (self.topic_food, "food"),
            (self.topic_projects, "projects"),
            (self.topic_french, "french"),
            (self.topic_visuals, "visuals"),
            (self.topic_inbox, "inbox"),
        ):
            if tid:
                mapping[tid] = name
        return mapping


cfg = Config()
