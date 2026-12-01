"""End-to-end test of the day plan loop: morning draft -> calibrate -> one task at a time -> night wrap.

Runs against a throwaway database with a fake Telegram bot; the LLM is never called.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp(prefix="remy_dayplan_")
os.environ["DB_PATH"] = os.path.join(TMP, "test.db")  # must be set before importing bot/config
os.environ["OWNER_ID"] = "12345"

import bot as B  # noqa: E402
from modules import dayplan  # noqa: E402
from modules.common import ToolContext  # noqa: E402
from router import dispatch_tool  # noqa: E402

OWNER = 12345


class FakeBot:
    id = 1
    username = "remy_test_bot"

    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((text, kw.get("reply_markup")))

    def last(self) -> str:
        return self.sent[-1][0]

    def last_buttons(self) -> list[str]:
        kb = self.sent[-1][1]
        return [b.callback_data for row in kb.inline_keyboard for b in row] if kb else []


async def tap(fb: FakeBot, data: str) -> None:
    async def _noop(*a, **k):
        return None

    msg = SimpleNamespace(chat=SimpleNamespace(id=OWNER), message_thread_id=0, edit_reply_markup=_noop)
    q = SimpleNamespace(from_user=SimpleNamespace(id=OWNER), data=data, message=msg, answer=_noop)
    await B.on_callback(SimpleNamespace(callback_query=q), SimpleNamespace(bot=fb))


async def main() -> None:
    db = B.db
    B.cfg.owner_id = OWNER
    B.cfg.wake_hour, B.cfg.wake_minute, B.cfg.night_hour = 0, 0, 24  # let tick() run whatever the clock says
    fb = FakeBot()
    jobctx = SimpleNamespace(bot=fb)
    tctx = ToolContext(db=db, cfg=B.cfg, chat_id=OWNER, thread_id=0, user_id=OWNER, user_name="T", bot=fb, mode="dm")

    async def no_llm(*a, **k):
        raise RuntimeError("LLM offline in tests")

    B.run_agent = no_llm

    await dispatch_tool(
        "add_items",
        {"items": [
            {"text": "Outline KG paper section", "effort_min": 20},
            {"text": "French: 10 flashcards", "effort_min": 10},
            {"text": "Pay phone bill", "effort_min": 5},
            {"text": "Film video intro", "effort_min": 25},
        ]},
        tctx,
    )

    # 1. Morning with LLM down -> deterministic draft of 3 steps + calibration buttons
    await B.morning_prompt(jobctx)
    plan = dayplan.get_plan(db)
    assert plan["status"] == "proposed" and len(plan["steps"]) == 3, plan
    assert fb.last_buttons() == ["plan:go", "plan:lighter", "plan:more"], fb.last_buttons()
    print("PASS: morning fallback drafts 3 steps with calibration buttons")

    # 2. Calibration via the LLM tool: replace draft; a plan-created step not kept gets cleaned up
    first_ids = [s["id"] for s in plan["steps"]]
    await dispatch_tool("plan_today", {"steps": [{"text": "Temp step", "effort_min": 10}]}, tctx)
    await dispatch_tool(
        "plan_today",
        {"steps": [
            {"todo_id": first_ids[0], "why": "KG paper due Friday"},
            {"todo_id": first_ids[1]},
            {"text": "Tidy desk", "effort_min": 10},
        ]},
        tctx,
    )
    plan = dayplan.get_plan(db)
    assert [s["text"] for s in plan["steps"]][:2] == ["Outline KG paper section", "French: 10 flashcards"]
    assert db.execute("SELECT COUNT(*) FROM todos WHERE text='Temp step'").fetchone()[0] == 0
    print("PASS: recalibration replaces the draft and removes discarded plan-only todos")

    # 3. Let's go -> exactly one task with its buttons
    await tap(fb, "plan:go")
    assert "Task 1 of 3" in fb.last() and "Outline KG paper" in fb.last(), fb.last()
    assert fb.last_buttons()[0] == f"task:done:{first_ids[0]}"
    print("PASS: 'Let's go' starts the plan and sends task 1 only")

    # 4. Done -> XP + next task in the same message
    n = len(fb.sent)
    await tap(fb, f"task:done:{first_ids[0]}")
    assert len(fb.sent) == n + 1 and "XP" in fb.last() and "Task 2 of 3" in fb.last(), fb.last()
    print("PASS: Done awards XP and hands out the next task in one message")

    # 5. Skip -> moved to the end, next task given
    await tap(fb, f"task:skip:{first_ids[1]}")
    assert "Tidy desk" in fb.last(), fb.last()
    print("PASS: Skip parks the task for later and moves on")

    # 6. Break -> silent until it ends, then the same task returns
    cur = dayplan.current_step(dayplan.get_plan(db))
    await tap(fb, "task:break")
    n = len(fb.sent)
    await B.tick(jobctx)
    assert len(fb.sent) == n, "tick should stay quiet during a break"
    p = dayplan.get_plan(db)
    p["resume_at"] = (db.now() - dt.timedelta(minutes=1)).isoformat(timespec="seconds")
    dayplan.save_plan(db, p)
    await B.tick(jobctx)
    assert "Break's over" in fb.last() and cur["text"] in fb.last(), fb.last()
    print("PASS: Break pauses, then brings the same task back")

    # 7. One nudge only when a task sits untouched
    p = dayplan.get_plan(db)
    old = (db.now() - dt.timedelta(minutes=B.cfg.nudge_minutes + 5)).isoformat(timespec="seconds")
    p["given_at"] = old
    dayplan.save_plan(db, p)
    db.set_state("last_owner_msg", old)
    await B.tick(jobctx)
    assert "How's it going" in fb.last()
    n = len(fb.sent)
    await B.tick(jobctx)
    assert len(fb.sent) == n, "second nudge must not be sent"
    print("PASS: exactly one gentle nudge for a stalled task")

    # 8. Smaller -> break_down_todo swaps the step for tiny ones
    await dispatch_tool("break_down_todo", {"id": cur["id"], "steps": ["Clear the laptop area", "Bin old papers"], "effort_min_each": 5}, tctx)
    await B.advance_plan(fb)
    assert "Clear the laptop area" in fb.last(), fb.last()
    print("PASS: splitting a task replaces it in the plan with tiny steps")

    # 9. Finishing via chat (complete_todos) also advances; plan ends with a celebration
    for _ in range(5):
        cur = dayplan.current_step(dayplan.get_plan(db))
        if not cur:
            break
        await dispatch_tool("complete_todos", {"ids": [cur["id"]]}, tctx)
        await B.advance_plan(fb)
    assert "Plan complete" in fb.last(), fb.last()
    assert fb.last_buttons() == ["plan:onemore", "plan:finish"]
    print("PASS: completing everything ends the plan with One more / Call it a win")

    # 10. Night wrap + full log
    await B.night_review(jobctx)
    assert "Day wrap" in fb.last()
    events = [e for _, e, _, _ in dayplan.log_for_day(db, db.today().isoformat())]
    for needed in ("plan_proposed", "plan_started", "task_given", "task_done", "task_skipped_later", "break", "nudge", "task_split", "plan_finished"):
        assert needed in events, (needed, events)
    print("PASS: night wrap sent and every step is in the plan log")

    print("\nALL DAY PLAN TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
