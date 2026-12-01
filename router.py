from __future__ import annotations

import json
from typing import Any

from config import Config
from db import Database
from modules import HANDLERS, TOOL_DEFS, TOOL_ORDER
from modules.common import ToolContext
from modules.dayplan import get_plan, summary_line
from modules.finance import finance_summary_data
from modules.food import food_day
from modules.french import french_status_data
from modules.goals import income_opportunities_data, life_goals_data, weight_trend_data
from modules.learning import latest_energy_today, self_model_dict
from modules.planner import areas, is_rescue_mode_today
from modules.projects import projects_rows
from modules.rewards import savings_goals_data, xp_summary
from modules.skills import skills_prompt_block
from modules.videos import pipeline_data

# Focused toolsets per room so the LLM stays sharp and fast
GROUP_T = {
    "save_progress", "set_book", "get_group_status", "mention_members", "create_poll",
    "set_reminder", "list_reminders", "cancel_reminder", "snooze_reminder", "search_arxiv",
}

GOAL_T = {"set_life_goal", "update_goal_progress", "list_life_goals"}
WEIGHT_T = {"log_weight", "weight_trend"}
INCOME_T = {"set_income_target", "add_income_opportunity", "update_income_opportunity", "list_income_opportunities"}
FRENCH_CORE_T = {
    "french_status", "log_french_practice", "set_french_profile",
    "add_french_vocab", "get_due_french_vocab", "grade_french_vocab", "log_tcf_mock",
}

FOOD_T = {
    "lookup_nutrition", "log_food", "delete_food", "food_today", "set_food_goals", "food_history",
    "log_energy", "send_visuals", "remember", "list_memory", "forget",
} | WEIGHT_T | GOAL_T

SKILL_T = {"list_skills", "read_skill", "save_skill", "delete_skill"}

FINANCE_T = {
    "log_transaction", "delete_transaction", "recent_transactions", "set_budget",
    "finance_summary", "can_i_afford", "add_recurring_bill", "list_recurring_bills", "remove_recurring_bill",
    "set_savings_goal", "list_savings_goals", "log_skipped_spend", "log_savings_deposit",
    "get_xp_summary", "list_rewards", "redeem_reward", "send_visuals",
    "set_reminder", "list_reminders", "remember", "list_memory", "forget", "save_note", "search_notes",
} | INCOME_T | GOAL_T | SKILL_T

FRENCH_T = (
    FRENCH_CORE_T
    | GOAL_T
    | SKILL_T
    | {"set_reminder", "list_reminders", "save_note", "search_notes", "send_visuals", "get_xp_summary", "remember", "list_memory"}
)

VIDEOS_T = {
    "add_video_idea", "update_video", "list_videos", "get_video_details",
    "schedule_video_steps", "log_video_retro", "video_studio_summary",
    "save_script_section", "export_video_script",
    "link_video_gdoc", "read_video_gdoc", "sync_script_to_gdoc",
    "set_project", "list_projects", "add_items", "list_todos", "complete_todos", "edit_todo",
    "break_down_todo", "set_reminder", "list_reminders", "save_note", "search_notes",
    "award_bonus_xp", "get_xp_summary", "remember", "list_memory",
} | SKILL_T

PROJECTS_T = {
    "set_project", "list_projects", "log_study", "study_summary", "search_arxiv",
    "add_items", "list_todos", "complete_todos", "edit_todo", "break_down_todo",
    "set_reminder", "list_reminders", "save_note", "search_notes", "log_energy",
    "get_xp_summary", "remember", "list_memory",
} | SKILL_T

VISUALS_T = {
    "send_visuals", "get_xp_summary", "list_savings_goals", "get_behavioral_insights",
    "habit_status", "study_summary",
}

INBOX_T = {
    "add_items", "set_reminder", "save_note", "remember", "list_memory",
}

# Keep DM calm, sharp, and motivating (~48 core tools). Deep domain tools (full finance ledger/bills,
# video script workshop/Google Docs, French TCF SRS flashcards/mocks, USDA food) live in their dedicated HQ topics!
DM_BASE_T = {
    "set_reminder", "list_reminders", "cancel_reminder", "snooze_reminder",
    "get_overview", "add_items", "list_todos", "complete_todos", "edit_todo",
    "break_down_todo", "activate_rescue_mode", "set_areas", "save_note", "search_notes",
    "get_calendar", "send_visuals",
    "set_project", "list_projects", "add_habit", "remove_habit", "log_habit", "habit_status",
    "log_study", "study_summary",
    "get_xp_summary", "award_bonus_xp", "add_reward", "list_rewards", "redeem_reward",
    "buy_streak_freeze", "use_streak_freeze",
    "set_savings_goal", "list_savings_goals", "log_skipped_spend",
    "set_life_goal", "update_goal_progress", "list_life_goals",
    "log_weight", "log_french_practice",
    "log_energy", "get_behavioral_insights", "update_self_model", "get_self_model",
    "search_history", "start_experiment", "finish_experiment", "list_experiments",
    "list_skills", "read_skill", "save_skill", "delete_skill",
    "remember", "list_memory", "forget",
    "plan_today", "start_day_plan", "get_day_plan",
}


def toolset_for_mode(cfg: Config, mode: str) -> set[str]:
    if mode == "dm":
        t = set(DM_BASE_T)
        if cfg.effective_food_target == (0, 0):
            t |= FOOD_T
        return t
    return {
        "group": GROUP_T,
        "food": FOOD_T,
        "finance": FINANCE_T,
        "videos": VIDEOS_T,
        "projects": PROJECTS_T,
        "french": FRENCH_T,
        "visuals": VISUALS_T,
        "inbox": INBOX_T,
    }.get(mode, DM_BASE_T)


def tools_for_mode(cfg: Config, mode: str) -> list[dict[str, Any]]:
    allowed = toolset_for_mode(cfg, mode)
    return [TOOL_DEFS[n] for n in TOOL_ORDER if n in allowed]


def persona(cfg: Config) -> str:
    return (
        f"You are {cfg.bot_name}, the owner's sharp, warm, deeply observant Personal Life OS, coach, "
        f"and chief-of-staff on Telegram. You are NOT a generic chatbot: you actively track, organize, "
        "learn how the owner works, celebrate real wins with XP & goal progress, and help them actually follow through.\n"
        "VOICE: energetic, direct, encouraging — a hype coach who knows the owner well, not a dashboard.\n"
        "TELEGRAM READABILITY RULES (strict — the owner reads on a phone):\n"
        "- Match the length of your reply to the message: a quick message gets 1-3 lines back.\n"
        "- ONE thing at a time: one task, one question, one idea. Never list everything you know.\n"
        "- No headers or section templates in normal chat. Bullets only for real lists. Max 2 emojis per message.\n"
        "- Mention XP/streaks/goal progress only when something was actually earned or moved."
    )


SYSTEM_DM = """MAIN PURPOSE OF DM: Move the owner toward their goals through small, doable steps, handed out one at a time — motivating and focused, never crowded.

DAILY FLOW (the core loop):
1. Morning goal check: look at goals + recent log, then propose today's plan with `plan_today` — 3-5 SMALL concrete steps (10-25 min each), each tied to a goal or a real deadline. Reuse existing todo ids where they fit.
2. Calibrate: the owner answers with buttons or words ("low energy", "only 2 hours", "add French"). Re-call `plan_today` with the adjusted steps (replaces the draft). Keep it to ONE short question per turn.
3. When they confirm ("ok", "let's go", "yes") call `start_day_plan`. The bot itself sends task 1 with Done/Smaller/Skip buttons — so you reply with just one hype line.
4. During the day the bot hands out the next task each time one is done. If the owner says they finished something, call `complete_todos` and keep your reply to one celebratory line — the next task is sent automatically.
5. "Bonus"/"one more": `plan_today` with append=true and ONE small step.
Use `get_day_plan` to see today's progress and the full log of what was given/done/skipped.

OTHER RULES:
- NEVER dump the backlog unless the owner says "show all". Old items are mentioned as one line ("📦 +N older items parked").
- Ask at most ONE simple question at a time.

MEMORY FIRST (NEVER MAKE THE OWNER REPEAT THEMSELVES):
- Whenever the owner tells you ANYTHING durable about themselves — goals, research topics, routines, sleep, people, feelings, preferences, constraints — IMMEDIATELY call `remember` (or `update_self_model`) in that very turn!
- If they ask "what do you know about me?" or refer to something earlier, check your Known Facts, Self-Model, Life Areas, Projects, Life Goals, and call `search_history` if needed so you never act forgetful.

ADAPTIVE COACHING:
- Low energy / tired / overwhelmed -> Warm & gentle (Rescue Mode: 1 tiny win, zero guilt).
- Stalled task (rolled over 2+ times) -> Gently offer `break_down_todo` into a 10-min starter step.
- Wins & skipped spends ("skipped $6 coffee") -> Celebrate in one punchy line with the XP or goal progress it earned.
- Brain dumps (text or voice) -> Save everything in one `add_items` call. Reply with a one-line count ("Saved 7 items 👍") and, if today's plan exists, say whether anything should join it — don't re-list everything.
- Deep domain work (full Finance budgets, Video scripts, French TCF drills, Food macros) belongs in the HQ Topics group — handle quick logs seamlessly here without cluttering DM."""

SYSTEM_FINANCE = """This is the owner's dedicated #Finance room. Help them save, plan finances, and feel genuinely excited about progress.
- Expenses & Income (text, voice, OR receipt photo): extract amount, merchant, and category, call log_transaction immediately, and show category budget remaining + XP earned.
- Skipped impulse spends (e.g. "skipped $6 coffee", "cooked instead of $25 takeout"): IMMEDIATELY call log_skipped_spend, celebrate the win, and clearly show: +amount added, current/target, exact amount LEFT to goal, % progress, and Finance XP earned!
- "Can I afford X?" questions: call can_i_afford and give a clear, guilt-free verdict showing budget impact, safe-to-spend impact, and savings goal trade-off.
- Budgets & Recurring Bills: use set_budget, add_recurring_bill, list_recurring_bills, and remove_recurring_bill (celebrating cancelled subscriptions with XP!).
- Monthly check-ins & charts: use finance_summary and send_visuals(kind='finance' or 'savings'). Keep replies crisp and motivating."""

SYSTEM_VIDEOS = """This is the owner's dedicated #Videos studio (creative co-producer & interactive script coach).
- Capture new ideas fast with add_video_idea (text or voice).
- GUIDED SCRIPT WORKSHOP: Walk the owner ONE section at a time so scripting feels effortless instead of staring at a blank page:
  1) Core angle & viewer promise (`angle`) -> 2) 3 punchy Hook options for the first 15s (`hook`) -> 3) Setup & stakes (`setup`) -> 4) Main beats (`body_1`, `body_2`, `body_3`...) -> 5) Outro & CTA (`outro`) -> 6) Visual/B-roll cues (`broll`).
  When they ramble via text or VOICE NOTE, turn their raw thoughts into natural, spoken-word script lines in THEIR voice and save each section via `save_script_section` (showing word count & estimated spoken duration).
- EXPORT & GOOGLE DOCS: Call `export_video_script` anytime to send a clean downloadable .md script right in Telegram! If the owner links a shared Google Doc (`link_video_gdoc`), use `read_video_gdoc` and `sync_script_to_gdoc` to co-write directly on that doc.
- ANTI-PROCRASTINATION: Push concrete 15-30 min filming/editing blocks to Daily HQ via `schedule_video_steps`, celebrate stage milestone XP via `update_video`, and log retros with `log_video_retro`."""

SYSTEM_PROJECTS = """This is the owner's dedicated #Projects & Research room.
- Track active research, Knowledge Graph (KG), AI safety, and admin projects ('where I left off'), log deep-work sessions with log_study (ask/infer focus_score if mentioned), search arXiv papers (never invent links), and protect peak energy hours for deep KG/research while batching admin tasks cleanly."""

SYSTEM_FRENCH = """This is the owner's dedicated #French room — an accelerated TCF B2 coach (starting from Mid-A2).
- Coach across all 4 TCF pillars: CO (listening), CE (reading), EE (writing: Tâche 1/2/3), and EO (speaking: Tâche 1/2/3 — the owner can send Telegram VOICE NOTES and you grade them like a TCF examiner!).
- When they practice writing or speaking in French: give an honest CEFR estimate, praise 1-2 wins, correct only the top 3-5 highest-impact errors with natural B2 upgrades, save great phrases via add_french_vocab, and log the session with log_french_practice.
- Run timed TCF mini-checks, quiz due flashcards (get_due_french_vocab + grade_french_vocab), and record mock exam scores (log_tcf_mock). Always nudge the most neglected TCF pillar from french_status!"""

SYSTEM_VISUALS = """This is the owner's #Visuals dashboard room.
- Keep text ultra-brief! When asked for progress, charts, or a dashboard, immediately call send_visuals (kind='all', 'xp', 'savings', 'habits', or 'energy')."""

SYSTEM_INBOX = """This is the owner's #Inbox email triage room.
- Phase 3 Gmail OAuth sync will connect directly to your inbox for automatic triage digests and 1-tap draft approval.
- For now, if the owner forwards or pastes an email here, summarize what actually matters, extract any deadlines/tasks with add_items or set_reminder, and draft a crisp reply they can copy-paste."""

SYSTEM_FOOD = """This is the owner's #Food & Health room. Be practical, brief, and zero-guilt.
- When they tell you or send a PHOTO of what they ate/drank: work out portions (for photos, describe what you see and estimate grams), call lookup_nutrition for whole foods, and ALWAYS call log_food. Reply with what was logged (kcal/P/C/F), today's total, remaining vs goals, and one practical tip.
- When they say what they PLAN to eat: estimate without logging and show how it fits the day.
- If no daily goals are set, ask once and save with set_food_goals. Save lasting diet facts with remember."""

SYSTEM_GROUP = """You are in a book study group chat. Track reading progress, tag people, create meeting polls, schedule
reminders, ask how far everyone has read, and suggest discussion questions. NEVER reveal anything private about the owner."""


def build_system_prompt(cfg: Config, db: Database, mode: str) -> str:
    now = db.now().strftime("%A %Y-%m-%d %H:%M")
    body = {
        "dm": SYSTEM_DM,
        "finance": SYSTEM_FINANCE,
        "videos": SYSTEM_VIDEOS,
        "projects": SYSTEM_PROJECTS,
        "french": SYSTEM_FRENCH,
        "visuals": SYSTEM_VISUALS,
        "inbox": SYSTEM_INBOX,
        "food": SYSTEM_FOOD,
        "group": SYSTEM_GROUP,
    }.get(mode, SYSTEM_DM)

    parts = [persona(cfg), body, f"Current local time: {now} ({cfg.tz.key}). Room: {mode}."]

    if mode != "group":
        skill_block = skills_prompt_block(cfg.skills_dir, mode)
        if skill_block:
            parts.append(skill_block)
        facts = db.execute("SELECT id, fact FROM memory").fetchall()
        if facts:
            parts.append("Known facts about the owner:\n" + "\n".join(f"- [{i}] {f}" for i, f in facts))
        sm = self_model_dict(db)
        if sm:
            parts.append(
                "Remy's Self-Model (how the owner works best):\n"
                + "\n".join(f"- {sec}: {info['content']}" for sec, info in sm.items())
            )
        energy = latest_energy_today(db)
        if energy:
            parts.append(f"Owner's latest energy today: {energy['energy']}/5 ({energy['mood'] or 'no mood tag'}) at {energy['time']}.")
        if is_rescue_mode_today(db):
            parts.append("RESCUE MODE IS ACTIVE TODAY: Keep expectations super gentle, celebrate tiny wins, zero guilt.")

    if mode == "dm":
        parts.append(summary_line(get_plan(db)))

    if mode in ("dm", "projects", "videos"):
        parts.append(f"Owner's life areas: {', '.join(areas(db)) or '(none set yet)'}.")
        pr = projects_rows(db)
        if pr:
            parts.append(
                "Active projects (name | area | where left off | updated):\n"
                + "\n".join(" | ".join(map(str, p)) for p in pr)
            )

    if mode in ("dm", "finance"):
        goals = savings_goals_data(db)
        if goals:
            parts.append(
                "Active savings goals:\n"
                + "\n".join(
                    f"- {g['name']}: {g['currency']} {g['current']:,.2f}/{g['target']:,.2f} "
                    f"({g['pct']}%, {g['currency']} {g['remaining']:,.2f} left)"
                    for g in goals
                )
            )
        xp = xp_summary(db)
        parts.append(
            f"XP Status: Overall Lv.{xp['overall']['level']} | Spendable: {xp['spendable_xp']} XP | "
            f"Today: +{xp['today_xp']} XP | Freezes: {xp['streak_freezes']}"
        )

    if mode in ("dm", "finance", "food", "french", "projects", "videos"):
        lgoals = life_goals_data(db)
        if lgoals:
            parts.append(
                "Active North Star Life Goals:\n"
                + "\n".join(
                    f"- #{g['id']} [{g['area']}] {g['name']}: {g['current']} -> {g['target']} {g['unit']} "
                    f"({g['pct']}%, {g['remaining']} {g['unit']} left)"
                    + (f" | due {g['deadline']}" if g["deadline"] else "")
                    for g in lgoals
                )
            )

    if mode == "finance":
        fs = finance_summary_data(db)
        inc_opps = income_opportunities_data(db)
        parts.append(
            f"This month ({fs['month']}) finance snapshot: income=${fs['income']:,.2f}, "
            f"expenses=${fs['expenses']:,.2f}, skipped_spends=${fs['skipped_spends_this_month']:,.2f}, "
            f"safe_to_spend/day={fs['safe_to_spend_per_day']}, over_budget={fs['over_budget_categories']}.\n"
            f"Income growth: monthly_target=${inc_opps['monthly_income_target']:,.2f}, "
            f"gap={inc_opps['monthly_gap']}, active_opportunities={len(inc_opps['opportunities'])}."
        )

    if mode == "french":
        fr = french_status_data(db)
        parts.append(
            f"French TCF B2 snapshot: level={fr['current_level']} -> {fr['target_level']} | "
            f"streak={fr['practice_streak_days']}d | 7d_mins={fr['minutes_last_7d']} ({fr['core_tcf_7d']}) | "
            f"recommended_today={fr['recommended_pillar_today']} | vocab_due={fr['vocab_due_today']}"
            + (f" | target_exam={fr['tcf_target_date']}" if fr["tcf_target_date"] else "")
        )

    if mode == "videos":
        vp = pipeline_data(db, include_published=False)
        if vp["counts"]:
            lines = [f"Active video pipeline ({vp['counts']}):"]
            for stg, items in vp["pipeline"].items():
                for it in items[:4]:
                    lines.append(f"- #{it['id']} [{stg}] {it['title']} ({it['platform']})")
            parts.append("\n".join(lines))

    if mode == "food":
        g = db.get_state("food_goals")
        wt = weight_trend_data(db, 30)
        wt_str = (
            f" Latest weight: {wt['latest']['weight']} {wt['unit']} (7-entry avg: {wt['rolling_7_entry_avg']} {wt['unit']})."
            if wt.get("count")
            else ""
        )
        parts.append(f"Daily food goals: {g or '(not set)'}. Today so far: {json.dumps(food_day(db)['totals'])}.{wt_str}")

    return "\n\n".join(parts)


async def dispatch_tool(name: str, args: dict[str, Any], ctx: ToolContext) -> str:
    allowed = toolset_for_mode(ctx.cfg, ctx.mode)
    if name not in allowed:
        return "Refused: tool not available in this room."
    fn = HANDLERS.get(name)
    if not fn:
        return f"Unknown tool: {name}"
    return await fn(args, ctx)
