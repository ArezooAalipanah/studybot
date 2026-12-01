from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import shutil
import sqlite3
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
from modules.planner import rollover_overdue_todos
from modules.projects import streak
from router import build_system_prompt, dispatch_tool, tools_for_mode


async def run_all_tests() -> None:
    tmp_dir = tempfile.mkdtemp(prefix="remy_test_")
    try:
        orig_db = ROOT / "agent.db"
        test_db_path = os.path.join(tmp_dir, "agent_copy.db")
        if orig_db.exists():
            shutil.copy2(orig_db, test_db_path)
            pre = sqlite3.connect(test_db_path)
            pre_counts = {
                t: pre.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("todos", "reminders", "memory", "chat_history", "food_log", "state")
            }
            pre.close()
        else:
            pre_counts = None

        cfg = Config(
            bot_name="Remy",
            owner_id=12345,
            hq_group_id=-100999,
            topic_finance=10,
            topic_videos=20,
            topic_food=30,
            topic_projects=40,
            topic_visuals=50,
            topic_inbox=60,
            db_path=test_db_path,
        )
        db = Database(test_db_path, ZoneInfo("America/Toronto"))

        # 1. Verify non-destructive migration preserved all existing rows
        if pre_counts is not None:
            for t, c in pre_counts.items():
                after = db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                assert after == c, f"Migration changed row count for {t}: {c} -> {after}"
            print("PASS: Non-destructive migration preserved all existing agent.db rows:", pre_counts)

        def make_ctx(mode: str = "dm") -> ToolContext:
            return ToolContext(
                db=db, cfg=cfg, chat_id=12345, thread_id=0, user_id=12345, user_name="Arezoo", bot=None, mode=mode
            )

        dm = make_ctx("dm")
        fin = make_ctx("finance")

        # 2. Planner + Overdue Rollover + Comeback XP + Break Down + Rescue Mode
        yesterday = (db.today() - dt.timedelta(days=2)).isoformat()
        res = await dispatch_tool(
            "add_items",
            {
                "items": [
                    {"text": "Write intro section", "area": "Research", "due_local": yesterday, "priority": 1, "is_mit": True, "effort_min": 45},
                    {"text": "Film YouTube intro", "area": "Videos", "due_local": yesterday, "priority": 2, "effort_min": 30},
                ]
            },
            dm,
        )
        assert "Saved:" in res, res
        # Simulate two days of rollovers on overdue tasks
        bumped = rollover_overdue_todos(db)
        assert bumped >= 2, f"Expected >=2 rolled over, got {bumped}"
        # Force rollover_count=2 on the first added todo to test comeback bonus
        t1_id = db.execute("SELECT id FROM todos WHERE text='Write intro section'").fetchone()[0]
        t2_id = db.execute("SELECT id FROM todos WHERE text='Film YouTube intro'").fetchone()[0]
        db.execute("UPDATE todos SET rollover_count=2 WHERE id IN (?,?)", (t1_id, t2_id))
        db.commit()

        comp = json.loads(await dispatch_tool("complete_todos", {"ids": [t1_id]}, dm))
        assert comp["total_xp_earned"] == 35, f"Expected 25 (MIT) + 10 (comeback) = 35 XP, got {comp}"
        print("PASS: Task completion + MIT + stalled comeback bonus XP:", comp["total_xp_earned"])

        split_res = await dispatch_tool(
            "break_down_todo",
            {"id": t2_id, "steps": ["Write 3 hook lines", "Set up tripod", "Record 1-min test take"], "effort_min_each": 10},
            dm,
        )
        assert "Replaced #" in split_res and "3 tiny steps" in split_res, split_res
        print("PASS: break_down_todo split stalled task into micro-steps")

        rescue_res = json.loads(await dispatch_tool("activate_rescue_mode", {"reason": "tired"}, dm))
        assert rescue_res["rescue_mode"] is True
        print("PASS: Rescue Mode activated")

        # 3. Savings Goals + Skipped-Spend Booster
        await dispatch_tool(
            "set_savings_goal",
            {"name": "Emergency Fund", "target_amount": 1000, "current_amount": 400, "currency": "USD"},
            fin,
        )
        skip = json.loads(
            await dispatch_tool("log_skipped_spend", {"item": "Iced latte", "amount": 6.50}, fin)
        )
        assert skip["current"] == 406.5 and skip["remaining"] == 593.5 and skip["xp"]["xp_added"] >= 10, skip
        print(f"PASS: Skipped-spend booster: +${skip['amount_saved']} -> ${skip['current']}/${skip['target']} (${skip['remaining']} left, +{skip['xp']['xp_added']} XP)")

        # 4. Reward Shop + Spendable XP vs Lifetime Level + Streak Freeze
        await dispatch_tool("award_bonus_xp", {"area": "Research", "amount": 120, "reason": "Finished milestone"}, dm)
        await dispatch_tool("add_reward", {"name": "Guilt-free movie night", "cost_xp": 80, "description": "Popcorn + zero guilt"}, dm)
        shop_before = json.loads(await dispatch_tool("list_rewards", {}, dm))
        assert shop_before["rewards"][0]["can_afford"] is True, shop_before
        xp_before_redeem = json.loads(await dispatch_tool("get_xp_summary", {}, dm))
        red = json.loads(await dispatch_tool("redeem_reward", {"name": "movie night"}, dm))
        assert red["ok"] is True
        xp_after_redeem = json.loads(await dispatch_tool("get_xp_summary", {}, dm))
        assert xp_after_redeem["overall"]["total_xp"] == xp_before_redeem["overall"]["total_xp"]
        assert xp_after_redeem["spendable_xp"] == xp_before_redeem["spendable_xp"] - 80
        print("PASS: Reward shop redemption spends balance while preserving lifetime Area XP & levels")

        # Habit streak + freeze bridge
        await dispatch_tool("add_habit", {"name": "Read 20 pages"}, dm)
        hid = db.execute("SELECT id FROM habits WHERE name='Read 20 pages'").fetchone()[0]
        d_today = db.today()
        d_yest = (d_today - dt.timedelta(days=1)).isoformat()
        d_two = (d_today - dt.timedelta(days=2)).isoformat()
        await dispatch_tool("log_habit", {"name": "Read 20 pages", "day": d_two}, dm)
        await dispatch_tool("log_habit", {"name": "Read 20 pages", "day": d_today.isoformat()}, dm)
        assert streak(db, hid) == 1, f"Expected broken streak=1 without freeze, got {streak(db, hid)}"
        buy = json.loads(await dispatch_tool("buy_streak_freeze", {}, dm))
        assert buy["ok"] is True
        use = json.loads(await dispatch_tool("use_streak_freeze", {"habit_name": "Read 20 pages", "day": d_yest}, dm))
        assert use["ok"] is True
        assert streak(db, hid) == 2, f"Expected bridged streak=2 with freeze, got {streak(db, hid)}"
        print("PASS: Streak freeze bridged missed day cleanly (streak 1 -> 2)")

        # 5. Behavioral Learning + Energy + Self-Model + Experiments
        await dispatch_tool("log_energy", {"energy": 4, "mood": "focused"}, dm)
        await dispatch_tool("update_self_model", {"section": "peak_hours", "content": "Best deep work 9am-12pm"}, dm)
        exp_before = len(json.loads(await dispatch_tool("get_behavioral_insights", {"days": 14}, dm))["active_experiments"])
        await dispatch_tool("start_experiment", {"hypothesis": "No email before 11am", "metric": "deep work mins"}, dm)
        ins = json.loads(await dispatch_tool("get_behavioral_insights", {"days": 14}, dm))
        # Real agent.db copies may already hold experiments, so check for exactly one more
        assert ins["tasks_completed"] >= 1 and ins["avg_energy"] is not None and len(ins["active_experiments"]) == exp_before + 1, ins
        print("PASS: Behavioral insights, energy log, self-model, and life experiments")

        # 6. Router & Prompt isolation
        for mode in ("dm", "finance", "videos", "food", "projects", "visuals", "inbox", "group"):
            prompt = build_system_prompt(cfg, db, mode)
            tools = tools_for_mode(cfg, mode)
            assert len(tools) > 0, f"No tools for {mode}"
            if mode == "group":
                assert "Emergency Fund" not in prompt, "Privacy leak: savings goal in group prompt!"
                assert "Best deep work" not in prompt, "Privacy leak: self_model in group prompt!"
            if mode == "dm":
                assert "Remy" in prompt and "Emergency Fund" in prompt and "RESCUE MODE" in prompt
        # Verify tool refusal across rooms
        refused = await dispatch_tool("log_skipped_spend", {"item": "x", "amount": 5}, make_ctx("group"))
        assert refused.startswith("Refused:"), refused
        print("PASS: Router, room isolation, and prompt builder verified for all 8 modes")

        # 7. Charts generation
        charts = generate_charts(db, "all")
        assert len(charts) >= 3, f"Expected >=3 charts, got {len(charts)}"
        png_count = sum(1 for png, _ in charts if png)
        print(f"PASS: Charts generator returned {len(charts)} items ({png_count} PNGs rendered)")

        db.close()
        print("\nALL PHASE 1 TESTS PASSED!")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_all_tests())
