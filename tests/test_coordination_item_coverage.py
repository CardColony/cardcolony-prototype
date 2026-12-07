"""定时统筹的结论须覆盖同一责任线的独立在办事项。"""

import json
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.api import model_config, model_service
from src.infra import coordination_policy, coordination_watcher, policy_runner, policy_set
from src.storage import card_store, coordination_store, event_log
from test_coordination import _appoint_kwargs, _mk_card, _seeded_work


@pytest.fixture
async def hourly_item_inspection(sandbox, monkeypatch, scenario):
    work, _, _ = await _seeded_work(monkeypatch)
    owner = await _mk_card(work, "卡侧负责人")
    demo = await card_store.create_card(
        work, "演示执行卡", "模型生成", card_type="worker", parent=owner, skip_kick=True)
    pack = await card_store.create_card(
        work, "默认卡包执行卡", "模型生成", card_type="worker", parent=owner, skip_kick=True)
    demo_worker, pack_worker = demo["meta"]["card_id"], pack["meta"]["card_id"]
    agent = coordination_store.PROJECT_AGENT_ID
    models = _appoint_kwargs()["models"]
    appt = (await coordination_store.configure_project_agent(work, models))["appointment"]
    assignment_id = appt["assignment_id"]
    await coordination_store.save_plan(
        work, agent, assignment_id=assignment_id, expected_rev=appt["rev"],
        plan={"objective": "卡侧演示和默认卡包分别交付", "items": [
            {"item_id": "demo", "title": "首版演示", "status": "doing", "owner_card": owner},
            {"item_id": "default-pack", "title": "默认卡包独立交付", "status": "doing", "owner_card": owner},
        ]},
    )

    monkeypatch.setenv("ECO_POLICIES_PATH", str(sandbox.tmp / "item-coverage-policies.json"))
    monkeypatch.setattr(policy_set, "_SET", None)
    monkeypatch.setattr(policy_set, "_CONFIG_STAMP", ())
    monkeypatch.setattr(model_config, "load", lambda: {"models": {models["strong"]: {}}})
    stamp = int(datetime.now(timezone.utc).timestamp()) // 3600 * 3600 + 1
    monkeypatch.setattr(coordination_policy, "time", SimpleNamespace(time=lambda: stamp))
    monkeypatch.setattr(coordination_watcher, "now", lambda: stamp)
    monkeypatch.setattr(coordination_watcher, "_last_clock_slot", {})
    monkeypatch.setattr(coordination_watcher, "_spawn_strong_turn", lambda *args: False)
    coordination_policy.handle(work, assignment_id, {
        "id": "item-coverage", "op": "save", "trigger": coordination_policy.CLOCK_EVENT, "every": "1h",
        "check": "逐项核对责任线的阶段性结果", "card_ids": [owner], "coordinator_turn": True,
    }, {owner})
    for card, result in ((owner, "父卡汇总首版演示进展"), (demo_worker, "演示有浏览器验收回执"),
                         (pack_worker, "默认卡包有独立回归报告")):
        event = {"type": "worker_done", "data": {"result": result}}
        if card == pack_worker:
            if scenario in {"stale", "only-cardface"}:
                event["ts"] = datetime.fromtimestamp(stamp - 3600, timezone.utc).isoformat()
            if scenario == "repaired":
                event = {"type": "tool_result", "data": {"summary": result * 100, "tool": "exec", "ok": True}}
        event_log.append_sync(work, card, event)
    if scenario == "only-cardface":
        event_log.append_sync(work, pack_worker, {
            "type": "tool_result", "data": {"tool": "edit_status", "ok": True},
        })

    async def run_next_hour(model):
        nonlocal stamp
        stamp += 3600
        monkeypatch.setattr(model_service, "call_main", model)
        coordination_watcher.tick(work, project_only=True)
        await policy_runner.drain()
        waiting, = coordination_store.list_runs(work, active_only=True)
        run_id = waiting["run_id"]
        result = await coordination_watcher.run_owned_turn(work, agent, assignment_id, "scheduled_coordination", run_id)
        assert coordination_store.get_run(work, run_id)["phase"] == "archived"
        observation, = coordination_store.list_observations(work, agent, kind="strong_turn")
        assert observation["status"] == result["status"]
        assert not coordination_store.list_observations(work, agent, kind="instruction_delivered")
        return result, observation["detail"]

    return SimpleNamespace(work=work, owner=owner, demo_worker=demo_worker, pack_worker=pack_worker, run=run_next_hour)


@pytest.mark.parametrize("scenario", ["omitted", "no-board-read", "reuse-ref", "reuse-activity", "zero-call",
                                      "stale", "only-cardface", "repaired"])
async def test_scheduled_continue_requires_independent_evidence_for_each_open_item(hourly_item_inspection, scenario):
    case = hourly_item_inspection
    first_pass = [
        ("coord_read_events", {"card_id": case.owner}, None, "父卡汇总首版演示进展"),
        ("coord_plan_board", {"op": "read", "item_id": "demo"}, None, "首版演示"),
        ("coord_read_events", {"card_id": case.demo_worker}, "demo", "演示有浏览器验收回执"),
    ]
    pack_item = ("coord_plan_board", {"op": "read", "item_id": "default-pack"}, None, "默认卡包独立交付")
    pack_proof = ("coord_read_events", {"card_id": case.pack_worker}, "default-pack", "默认卡包有独立回归报告")
    if scenario in {"reuse-ref", "reuse-activity", "zero-call", "stale", "only-cardface"}:
        first_pass.append(pack_item)
    if scenario == "reuse-activity":
        first_pass.append(("coord_read_events", {"card_id": case.demo_worker, "tail": 1},
                           "default-pack", "演示有浏览器验收回执"))
    if scenario in {"no-board-read", "zero-call", "stale", "only-cardface"}:
        first_pass.append(pack_proof)
    if scenario == "zero-call":
        event_log.append_sync(case.work, case.pack_worker, {
            "type": "turn_end", "data": {"outcome": "ok", "model_calls": 0},
        })
    reads = iter(first_pass)
    item_refs = {}
    submitted = []
    corrections = []
    previous_action = None

    async def model(system, user, **kwargs):
        nonlocal previous_action, reads
        await kwargs["before_send"]()
        model_name = kwargs["model_name"]
        if not kwargs["tools"]:
            return {"content": "核对卡侧在做的事项。"}, model_name
        if previous_action is not None:
            receipt = kwargs["prior_messages"][-1]["content"]
            proof, receipt_for = previous_action
            assert proof in receipt
            if receipt_for:
                ref = re.search(r"\bread:\d+\b", receipt)
                assert ref is not None, receipt
                item_refs[receipt_for] = ref.group()
            if scenario == "zero-call" and receipt_for == "default-pack":
                event = json.loads(receipt.split("\n", 1)[1])["events"][-1]
                assert event["type"] == "turn_end"
                assert json.loads(event["data"]) == {"outcome": "ok", "model_calls": 0}
            previous_action = None
        elif submitted:
            corrections.append(user)
            if scenario == "repaired":
                reads = iter([pack_item, pack_proof])
        action = next(reads, None)
        if action:
            name, args, receipt_for, proof = action
            previous_action = proof, receipt_for
            return {"tool_calls": [{"name": name, "arguments": args}]}, model_name

        checks = [{"item_id": "demo", "status": "moving", "evidence_ref": item_refs["demo"], "reason": "演示回执已出"}]
        if scenario == "reuse-ref" or "default-pack" in item_refs:
            checks.append({"item_id": "default-pack", "status": "moving",
                           "evidence_ref": item_refs.get("default-pack", item_refs["demo"]), "reason": "卡包在做"})
        submitted.append(checks)
        return {"content": json.dumps({"outcome": "continue", "observed": "卡侧工作在推进",
            "decision": "维持当前安排", "next_check": "核下一次交付", "item_checks": checks},
            ensure_ascii=False)}, model_name

    result, audit = await case.run(model)

    assert len(corrections) == 1, (result, submitted)
    assert "default-pack" in corrections[0] or "默认卡包独立交付" in corrections[0]
    assert len(submitted) == 2
    if scenario == "repaired":
        assert result["status"] == "parsed", result
        assert item_refs["demo"] != item_refs["default-pack"]
        assert audit["unchecked_items"] == []
        assert audit["management_decision"]["outcome"] == "continue"
        assert audit["management_decision"]["item_checks"] == submitted[-1]
    else:
        assert result["status"] != "parsed", result
        assert audit["unchecked_items"] == ["default-pack"]
    if scenario == "reuse-activity":
        assert item_refs["demo"] != item_refs["default-pack"]
