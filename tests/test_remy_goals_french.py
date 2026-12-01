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
from modules.skills import load_all_skills
from router import build_system_prompt, dispatch_tool


async def run_tests() -> None:
    tmp_dir = tempfile.mkdtemp(prefix="remy_gf_")
    try:
        db_path = os.path.join(tmp_dir, "gf.db")
        cfg = Config(
            bot_name="Remy",
            owner_id=12345,
            hq_group_id=-100999,
            topic_finance=10,
            topic_food=30,
            topic_french=45,
            db_path=db_path,
            skills_dir=str(ROOT / "skills"),
        )
        db = Database(db_path, ZoneInfo("America/Toronto"))

        dm = ToolContext(db=db, cfg=cfg, chat_id=12345, thread_id=0, user_id=12345, user_name="Arezoo", bot=None, mode="dm")
        fin = ToolContext(db=db, cfg=cfg, chat_id=-100999, thread_id=10, user_id=12345, user_name="Arezoo", bot=None, mode="finance")
        food = ToolContext(db=db, cfg=cfg, chat_id=-100999, thread_id=30, user_id=12345, user_name="Arezoo", bot=None, mode="food")
        fr = ToolContext(db=db, cfg=cfg, chat_id=-100999, thread_id=45, user_id=12345, user_name="Arezoo", bot=None, mode="french")

        # 1. Weight Loss + Universal Goal Coach
        g_list = json.loads(
            await dispatch_tool(
                "set_life_goal",
                {
                    "name": "Lose Weight",
                    "area": "Health",
                    "start_value": 70.0,
                    "current_value": 70.0,
                    "target_value": 60.0,
                    "unit": "kg",
                    "direction": "down",
                    "deadline": "2027-06-01",
                },
                food,
            )
        )
        assert g_list[0]["direction"] == "down" and g_list[0]["remaining"] == 10.0

        await dispatch_tool("log_weight", {"weight": 69.2, "unit": "kg"}, food)
        w2 = json.loads(await dispatch_tool("log_weight", {"weight": 68.0, "unit": "kg"}, food))
        assert w2["count"] == 2 and w2["rolling_7_entry_avg"] == 68.6
        assert w2["weight_goal"]["current"] == 68.0 and w2["weight_goal"]["pct"] == 20.0
        assert w2["xp"]["xp_added"] == 10
        print("PASS: Weight logging, 7-entry rolling avg, auto-sync to downward weight goal & Health XP")

        # 2. Income Growth Engine
        await dispatch_tool("set_income_target", {"monthly_target": 6000}, fin)
        opp = json.loads(
            await dispatch_tool(
                "add_income_opportunity",
                {
                    "title": "AI Knowledge Graph Consulting Sprint",
                    "stream_type": "consulting",
                    "est_monthly_value": 1500,
                    "next_action": "Send 3 outreach messages to startups",
                },
                fin,
            )
        )
        oid = opp["opportunity_id"]
        adv = json.loads(await dispatch_tool("update_income_opportunity", {"id": oid, "stage": "applying"}, fin))
        assert adv["xp"]["xp_added"] == 30, adv
        opps = json.loads(await dispatch_tool("list_income_opportunities", {}, fin))
        assert opps["monthly_income_target"] == 6000.0 and opps["active_pipeline_monthly_potential"] == 1500.0
        print("PASS: Income growth pipeline, outreach action XP (+30), and monthly target gap tracking")

        # 3. French TCF B2 Coach + Spaced Repetition Vocab + Mock Scores
        await dispatch_tool("set_french_profile", {"current_level": "Mid-A2", "tcf_target_date": "2027-04-15"}, fr)
        p1 = json.loads(await dispatch_tool("log_french_practice", {"pillar": "EO", "minutes": 20, "cefr_est": "A2+", "notes": "Voice note Tache 2"}, fr))
        assert p1["xp"]["xp_added"] == 15 and p1["streak_days"] == 1
        await dispatch_tool("log_french_practice", {"pillar": "EE", "minutes": 25, "cefr_est": "B1"}, fr)
        await dispatch_tool("log_french_practice", {"pillar": "CO", "minutes": 15}, fr)

        v1 = json.loads(
            await dispatch_tool(
                "add_french_vocab",
                {"term": "en revanche", "meaning": "on the other hand", "example": "En revanche, cette solution coûte moins cher.", "category": "b2_connector"},
                fr,
            )
        )
        due = json.loads(await dispatch_tool("get_due_french_vocab", {"limit": 5}, fr))
        assert len(due) == 1 and due[0]["term"] == "en revanche"
        graded = json.loads(await dispatch_tool("grade_french_vocab", {"id": v1["vocab_id"], "rating": "good"}, fr))
        assert graded["interval_days"] == 1 and graded["xp"]["xp_added"] == 5

        mock = json.loads(
            await dispatch_tool(
                "log_tcf_mock",
                {"co_score": "A2+", "ce_score": "B1", "ee_score": "A2+", "eo_score": "A2", "overall_cefr": "High-A2", "weakest_area": "EO"},
                fr,
            )
        )
        assert mock["xp"]["xp_added"] == 40
        st = mock["status"]
        assert st["current_level"] == "High-A2" and st["recommended_pillar_today"] == "CE"  # CE had 0 min in practice logs
        print("PASS: French TCF B2 tracker, SRS flashcards, mock logging (+40 XP), and weakest-pillar detection")

        # 4. Charts + Prompts + 7 Living Skills
        assert len(generate_charts(db, "weight")) == 1
        assert len(generate_charts(db, "french")) == 1
        all_c = generate_charts(db, "all")
        assert len(all_c) >= 4
        print("PASS: Weight & French TCF charts wired into charts.py")

        p_fr = build_system_prompt(cfg, db, "french")
        assert "French TCF B2 Accelerator" in p_fr and "High-A2" in p_fr
        p_fin = build_system_prompt(cfg, db, "finance")
        assert "Income Growth" in p_fin and "Lose Weight" in p_fin
        p_food = build_system_prompt(cfg, db, "food")
        assert "68.0 kg" in p_food and "Weight Loss & Goal Coach" in p_food
        p_grp = build_system_prompt(cfg, db, "group")
        assert "Lose Weight" not in p_grp and "High-A2" not in p_grp and "Income Growth" not in p_grp

        skills = load_all_skills(str(ROOT / "skills"))
        slugs = [s["slug"] for s in skills]
        assert len(slugs) == 7, f"Expected 7 starter playbooks, got {slugs}"
        print("PASS: Prompts, privacy isolation, and all 7 Living Skills verified:", slugs)

        db.close()
        print("\nALL GOALS, WEIGHT, INCOME & FRENCH TCF TESTS PASSED!")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_tests())
