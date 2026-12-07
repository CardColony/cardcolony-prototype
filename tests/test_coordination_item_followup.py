"""统筹按事项追上一道令时，区分送达、唤醒和经核实的回报。"""

import json
import sqlite3

from src.api import coordination_runner, message_runner
from src.storage import card_db, coordination_store, event_log, session_facade
from test_coordination import _appoint_kwargs, _mk_card, _seeded_work


def test_followup_uses_verified_reports_from_current_assignment_and_scope(monkeypatch):
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        monkeypatch.setattr(card_db, "read_sync", lambda work, fn, default: fn(conn))
        appointment = {"assignment_id": "current", "rev": 10, "plan": {
            "items": [{"item_id": "web", "title": "前端", "owner_card": "card_a"}]}}

        def read():
            return coordination_runner._read_plan_board(
                "work", "coordination", appointment, {"item_id": "web"}, {"card_a"})

        assert read()["recent_instructions"] == []
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
        coordination_runner._ensure_actions(conn)
        coordination_runner._ensure_evidence(conn)
        for seq, assignment, target, item in (
            (1, "current", "card_a", "web"), (2, "current", "card_a", "web"),
            (3, "current", "out_of_scope", "web"), (4, "revoked", "card_a", "web"),
            (5, "current", "card_a", "other"),
        ):
            key = f"key-{seq}"
            conn.execute(
                "INSERT INTO coordination_actions (work_id,plan_card_id,assignment_id,"
                "action_key,turn_id,rev,item_id,target_card,instruction,status,receipt_id,msg_id,"
                "woke,projected_session,projected_origin,projected_event,projection_verified)"
                " VALUES ('work','coordination',?,?,?,?,?,?,'private-body','projected',?,?,1,1,1,1,1)",
                (assignment, key, key, 10, item, target, f"accepted-{seq}", f"msg-{seq}"))
            if seq != 2:
                conn.execute(
                    "INSERT INTO coordination_evidence (work_id,plan_card_id,assignment_id,action_key,"
                    "item_id,target_card,msg_id,reply_msg_id,from_card,status)"
                    " VALUES ('work','coordination',?,?,?,?,?,?,?,'verified')",
                    (assignment, key, item, target, f"msg-{seq}", f"reply-{seq}", target))

        result = read()
        assert result["verified_receipts"] == ["receipt:reply-1"]
        latest, previous = result["recent_instructions"]
        assert latest["delivery"] == "已唤醒" and latest["msg_id"] == "msg-2"
        assert latest["latest_verified_reply"] is None
        assert previous["latest_verified_reply"] == "receipt:reply-1"
        assert "private-body" not in json.dumps(result)
        assert "out_of_scope" not in json.dumps(result)


async def test_scheduled_instruction_gates_use_host_observation_and_recheck_event(sandbox, monkeypatch):
    work, _, _ = await _seeded_work(monkeypatch)
    target = await _mk_card(work, "开发卡")
    other = await _mk_card(work, "另一张卡")
    agent = coordination_store.PROJECT_AGENT_ID
    appt = (await coordination_store.configure_project_agent(work, _appoint_kwargs()["models"]))["appointment"]
    aid = appt["assignment_id"]
    board = await coordination_store.board_apply(
        work, agent, assignment_id=aid, expected_rev=appt["rev"],
        changes=[{"op": "add", "title": "接收任务", "owner_card": target}])
    item, = board["allocated"].values()
    run = "run_test_hourly"
    await coordination_store.set_run_phase(work, aid, run, phase="working", trigger="scheduled_coordination")
    event = event_log.append_sync(work, target, {"type": "tool_result", "data": {"ok": False}})
    unseen = event_log.append_sync(work, target, {"type": "tool_result", "data": {"ok": True}})
    clock = event_log.append_sync(work, target, {"type": "project_inspection_due", "data": {}})
    ref = f"event:{work}:{target}:{event['seq']}"
    clock_ref = f"event:{work}:{target}:{clock['seq']}"

    async def intake(refs, *, turn=run, instruction="修复真实失败"):
        return await coordination_runner.coordination_intake(
            work, agent, assignment_id=aid, rev=board["rev"], turn_id=turn, item_id=item,
            target_card=target, instruction=instruction, evidence_refs=refs, acceptance="返回结果")

    assert (await intake([]))["code"] == "bad_evidence"
    assert (await intake([ref]))["code"] == "bad_evidence"
    await coordination_runner._record_run(
        work, run, "strong_tool_result", ref, cards={target}, tool_call_id="read",
        status="executed", assignment_id=aid, event_refs=(ref, clock_ref))
    for bad in (f"event:{work}:{target}:{unseen['seq']}", f"event:{work}:{other}:{event['seq']}",
                f"event:another:{target}:{event['seq']}", clock_ref, ref + ":extra"):
        assert (await intake([bad]))["code"] == "bad_evidence"
    assert (await intake([ref], turn="other_run"))["code"] == "bad_evidence"
    accepted = await intake([ref])
    assert accepted["ok"], accepted

    async def wake(_work, _card, *args, **kwargs):
        assert kwargs["admission"]()
        return True

    monkeypatch.setattr(message_runner, "deliver_now", wake)
    delivered = await coordination_runner.coordination_deliver(
        work, agent, assignment_id=aid, rev=board["rev"], action_key=accepted["action_key"])
    assert delivered["ok"] and delivered["msg_id"] and delivered["woke"]
    assert any(delivered["msg_id"] in block["content"] for block in await session_facade.read(work, target))
    second = await intake([ref], instruction="再次处置")
    assert second["ok"]
    await event_log.revoke(work, target, event["seq"])
    refused = await coordination_runner.coordination_deliver(
        work, agent, assignment_id=aid, rev=board["rev"], action_key=second["action_key"])
    assert not refused["ok"] and refused["code"] == "bad_evidence"
