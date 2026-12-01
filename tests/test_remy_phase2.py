from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from charts import generate_charts
from config import Config
from db import Database
from modules.common import ToolContext
from router import build_system_prompt, dispatch_tool


async def run_phase2_tests() -> None:
    tmp_dir = tempfile.mkdtemp(prefix="remy_p2_")
    try:
        db_path = os.path.join(tmp_dir, "p2.db")
        cfg = Config(bot_name="Remy", owner_id=12345, hq_group_id=-100999, topic_finance=10, topic_videos=20, db_path=db_path)
        db = Database(db_path, ZoneInfo("America/Toronto"))

        fin = ToolContext(db=db, cfg=cfg, chat_id=-100999, thread_id=10, user_id=12345, user_name="Arezoo", bot=None, mode="finance")
        vid = ToolContext(db=db, cfg=cfg, chat_id=-100999, thread_id=20, user_id=12345, user_name="Arezoo", bot=None, mode="videos")

        # --- FINANCE TESTS ---
        await dispatch_tool("set_savings_goal", {"name": "Japan Trip", "target_amount": 2500, "current_amount": 500}, fin)
        await dispatch_tool("set_budget", {"category": "Dining", "monthly_limit": 200}, fin)
        await dispatch_tool("set_budget", {"category": "Shopping", "monthly_limit": 150}, fin)

        inc = json.loads(await dispatch_tool("log_transaction", {"kind": "income", "amount": 3200, "category": "Salary"}, fin))
        assert inc["xp"]["xp_added"] == 15

        e1 = json.loads(await dispatch_tool("log_transaction", {"kind": "expense", "amount": 45.50, "category": "Dining", "merchant": "Ramen"}, fin))
        assert e1["category_remaining"] == 154.5 and e1["over_budget"] is False

        e2 = json.loads(await dispatch_tool("log_transaction", {"kind": "expense", "amount": 120, "category": "Shopping", "merchant": "Desk lamp"}, fin))
        assert e2["category_remaining"] == 30.0

        afford = json.loads(await dispatch_tool("can_i_afford", {"amount": 80, "item": "Mic", "category": "Shopping"}, fin))
        assert afford["fits_category_budget"] is False, afford
        assert afford["goal_tradeoff"]["goal"] == "Japan Trip"
        print("PASS: Finance expenses, budgets, and can_i_afford tradeoff check")

        today_day = db.today().day
        bill = json.loads(await dispatch_tool("add_recurring_bill", {"name": "Spotify", "amount": 11.99, "due_day": today_day}, fin))
        assert bill["monthly_total"] == 11.99 and len(bill["upcoming_next_7d"]) == 1
        rem_b = json.loads(await dispatch_tool("remove_recurring_bill", {"name": "Spotify"}, fin))
        assert rem_b["removed"] is True and rem_b["xp"]["xp_added"] == 20 and rem_b["monthly_total"] == 0.0
        print("PASS: Recurring bills tracking + subscription cancellation XP")

        await dispatch_tool("log_skipped_spend", {"item": "Matcha latte", "amount": 7.0}, fin)
        summary = json.loads(await dispatch_tool("finance_summary", {}, fin))
        assert summary["income"] == 3200.0 and summary["expenses"] == 165.5
        assert summary["skipped_spends_this_month"] == 7.0
        assert summary["safe_to_spend_per_day"] is not None
        print(f"PASS: Finance summary (net=${summary['net_cashflow']}, safe/day=${summary['safe_to_spend_per_day']})")

        fin_charts = generate_charts(db, "finance")
        assert len(fin_charts) == 1 and "Monthly Finance" in fin_charts[0][1]
        all_charts = generate_charts(db, "all")
        assert len(all_charts) >= 4
        print("PASS: Finance chart integrated into charts.py")

        # --- VIDEO STUDIO TESTS ---
        idea = json.loads(
            await dispatch_tool(
                "add_video_idea",
                {"title": "How I Built My AI Life OS", "platform": "YouTube", "hook": "I replaced 6 apps with 1 Telegram bot"},
                vid,
            )
        )
        vid_id = idea["video_id"]
        assert idea["stage"] == "idea" and idea["xp"]["xp_added"] == 5

        up_script = json.loads(
            await dispatch_tool(
                "update_video",
                {"id": vid_id, "stage": "script", "outline": "1. Problem 2. Demo 3. Rewards", "script_notes": "Keep intro under 20s"},
                vid,
            )
        )
        assert up_script["stage"] == "script" and up_script["xp"]["xp_added"] == 30

        sched = await dispatch_tool(
            "schedule_video_steps",
            {"video_id": vid_id, "steps": ["Record screen demo", "Film A-roll intro"], "effort_min_each": 20},
            vid,
        )
        assert "Scheduled 2 Daily HQ tasks" in sched
        todo_rows = db.execute("SELECT text, area, project FROM todos WHERE area='Videos'").fetchall()
        assert len(todo_rows) == 2 and todo_rows[0][2] == "How I Built My AI Life OS"
        print("PASS: Video pipeline stages, milestone XP, and cross-sync to Daily HQ todos")

        up_pub = json.loads(await dispatch_tool("update_video", {"id": vid_id, "stage": "published"}, vid))
        assert up_pub["xp"]["xp_added"] == 100

        retro = json.loads(
            await dispatch_tool(
                "log_video_retro",
                {"video_id": vid_id, "views": 1850, "likes": 140, "retention_pct": 54.5, "retro_notes": "Demo hook performed great!"},
                vid,
            )
        )
        assert retro["xp"]["xp_added"] == 25

        vstats = json.loads(await dispatch_tool("video_studio_summary", {}, vid))
        assert vstats["published_count"] == 1 and vstats["avg_views"] == 1850.0 and vstats["avg_retention_pct"] == 54.5
        print("PASS: Video publishing milestone (+100 XP) and post-publish retro analytics")

        # Guided script workshop + Telegram .md export + Google Doc URL linking
        sent_docs = []

        async def fake_send_doc(doc_bytes: bytes, filename: str, caption: str) -> str:
            sent_docs.append((filename, caption, doc_bytes.decode("utf-8")))
            return f"Sent {filename}"

        vid_doc = ToolContext(
            db=db, cfg=cfg, chat_id=-100999, thread_id=20, user_id=12345, user_name="Arezoo", bot=None, mode="videos", send_doc_cb=fake_send_doc
        )
        sc_idea = json.loads(await dispatch_tool("add_video_idea", {"title": "Knowledge Graphs Explained Simply", "platform": "YouTube"}, vid_doc))
        sc_id = sc_idea["video_id"]
        s1 = json.loads(await dispatch_tool("save_script_section", {"video_id": sc_id, "section": "hook", "content": "What if your AI could actually remember how ideas connect instead of forgetting everything after 10 messages?"}, vid_doc))
        assert s1["section_saved"] == "hook" and s1["spoken_words"] > 10 and s1["xp"]["xp_added"] == 30
        s2 = json.loads(await dispatch_tool("save_script_section", {"video_id": sc_id, "section": "body_1", "content": "Here is how a knowledge graph turns messy notes into structured reasoning."}, vid_doc))
        assert "hook" in s2["sections_present"] and "body_1" in s2["sections_present"] and s2["xp"]["xp_added"] == 10
        exp = json.loads(await dispatch_tool("export_video_script", {"video_id": sc_id}, vid_doc))
        assert len(sent_docs) == 1 and sent_docs[0][0].endswith(".md") and "Hook (0:00-0:15)" in sent_docs[0][2]
        lnk = json.loads(
            await dispatch_tool(
                "link_video_gdoc",
                {"video_id": sc_id, "doc_url_or_id": "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/edit?usp=sharing"},
                vid_doc,
            )
        )
        assert lnk["google_doc_id"] == "1AbCdEfGhIjKlMnOpQrStUvWxYz"
        print(f"PASS: Guided script workshop, Telegram .md export ({exp['est_duration']}), and Google Doc URL linking")

        # Prompt injection checks
        p_fin = build_system_prompt(cfg, db, "finance")
        assert "finance snapshot" in p_fin and "Japan Trip" in p_fin
        idea2 = json.loads(await dispatch_tool("add_video_idea", {"title": "Prompt Sensitivity Explained", "platform": "Shorts"}, vid))
        p_vid = build_system_prompt(cfg, db, "videos")
        assert "Prompt Sensitivity Explained" in p_vid
        print("PASS: Live #Finance and #Videos context injected cleanly into system prompts")

        # --- LIVING SKILLS TESTS ---
        tmp_skills = os.path.join(tmp_dir, "skills")
        cfg_sk = Config(bot_name="Remy", owner_id=12345, db_path=db_path, skills_dir=tmp_skills)
        dm_sk = ToolContext(db=db, cfg=cfg_sk, chat_id=12345, thread_id=0, user_id=12345, user_name="Arezoo", bot=None, mode="dm")
        saved = json.loads(
            await dispatch_tool(
                "save_skill",
                {
                    "name": "Monday Light Mode",
                    "rooms": ["dm"],
                    "description": "Keep Mondays light after lab meeting",
                    "content": "- Never schedule more than 2 MITs on Mondays.",
                },
                dm_sk,
            )
        )
        assert saved["saved"] == "monday_light_mode"
        listed = json.loads(await dispatch_tool("list_skills", {}, dm_sk))
        assert len(listed) == 1 and listed[0]["slug"] == "monday_light_mode"
        read_back = json.loads(await dispatch_tool("read_skill", {"name": "Monday Light Mode"}, dm_sk))
        assert "Never schedule more than 2 MITs" in read_back["body"]
        p_dm_sk = build_system_prompt(cfg_sk, db, "dm")
        assert "Monday Light Mode" in p_dm_sk and "Never schedule more than 2 MITs" in p_dm_sk
        p_grp_sk = build_system_prompt(cfg_sk, db, "group")
        assert "Monday Light Mode" not in p_grp_sk, "Privacy leak: private skill in group prompt!"
        del_res = await dispatch_tool("delete_skill", {"name": "monday_light_mode"}, dm_sk)
        assert "Deleted skill" in del_res
        print("PASS: Living Skills CRUD, room auto-injection, and group privacy isolation")

        # Also verify the 3 starter skills in repo load cleanly
        from modules.skills import load_all_skills
        starter = load_all_skills(str(ROOT / "skills"))
        assert len(starter) >= 3, f"Expected >=3 starter skills, got {starter}"
        print("PASS: Starter skills loaded cleanly:", [s["slug"] for s in starter])

        db.close()
        print("\nALL PHASE 2 + LIVING SKILLS TESTS PASSED!")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_phase2_tests())
