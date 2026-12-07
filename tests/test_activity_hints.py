from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from src.api import card_tools, model_service, routes
from src.infra import activity_checks, fact_store, intervention_store, policy_runner, policy_set
from src.storage import card_store, event_log


INVESTIGATION = "investigation_streak_hint"
POLLING = "execution_status_polling_hint"


@pytest.fixture
def activity_policies(monkeypatch):
    config = Path(__file__).resolve().parents[1] / "config" / "harness_policies.json"
    items = json.loads(config.read_text(encoding="utf-8"))["policies"]
    rules = [p for p in items if p["id"] in (INVESTIGATION, POLLING)]
    monkeypatch.delenv("ECO_POLICY_OFF", raising=False)
    pset = policy_set.PolicySet(parent_provider=lambda *_: "")
    assert pset.load(rules) == []
    policy_set.reset_set(pset)
    yield pset
    policy_set.reset_set()


async def test_investigation_hops_reach_real_inject_queue(work, activity_policies, monkeypatch):
    wid = work["work_id"]
    card = work["work_card_id"]
    requests = []

    async def model(**kwargs):
        requests.append(kwargs)
        # 同一跳有两个真实工具调用，仍只记一个模型回合。
        if len(requests) <= 7:
            return {"tool_calls": [
                {"name": "read_card", "arguments": {"card_id": card}},
                {"name": "read_card", "arguments": {"card_id": card}},
            ]}, "stub"
        return {"content": "已核对。", "tool_calls": []}, "stub"

    monkeypatch.setattr(model_service, "call_main", model)
    await routes._run_message(wid, card, "查一下", source_kind="human")
    await event_log.drain(wid, card)
    await policy_runner.drain()
    await event_log.drain(wid, card)
    events = event_log.timeline(wid, card)
    fired = [e["data"] for e in events
             if e["type"] == "harness_message" and e["data"].get("rule_id") == INVESTIGATION]
    assert len(fired) == 1 and fired[0]["wake"] is False and fired[0]["mode"] == "inject"
    assert len(requests) == 8
    assert all("是否在空转" not in str(req["turn_once"]) for req in requests)

    await routes._run_message(wid, card, "下一次自然回合", source_kind="human")
    assert "连续 5 个模型回合" in str(requests[-1]["turn_once"])
    await routes._run_message(wid, card, "再下一轮", source_kind="human")
    assert "是否在空转" not in str(requests[-1]["turn_once"])


async def test_real_dispatch_and_status_reads_reach_inject_queue(
        work, activity_policies, monkeypatch):
    wid, root = work["work_id"], work["work_card_id"]
    monkeypatch.setattr(card_store, "TYPE_REGISTRY_PATH",
                        Path(__file__).resolve().parents[1] / "config" / "card_type_registry.json")
    owner = await card_store.create_card(
        wid, "派工卡", "用户直接创建", card_type="sub_project", parent=root, skip_kick=True)
    assert "error" not in owner, owner
    card = owner["meta"]["card_id"]
    worker = await card_store.create_card(
        wid, "执行卡", "用户直接创建", card_type="worker", parent=card, skip_kick=True)
    assert "error" not in worker, worker
    target = worker["meta"]["card_id"]
    await card_store.update_card(wid, card, {
        "requirements": "完成检查并汇报结果", "requirements_state": "approved", "_req_via": "user",
    }, "正稿")
    wakes = []

    async def accept(_wid, _actor, receiver, _text, **_kwargs):
        wakes.append(receiver)
        return True

    calls = iter([
        {"name": "direct", "arguments": {"card_id": target, "instruction": "检查",
                                        "acceptance": "汇报检查结果"}},
        {"name": "read_card", "arguments": {"card_id": target, "block": "requirements"}},
        {"name": "read_card", "arguments": {"card_id": target, "block": "现状"}},
        {"name": "read_card", "arguments": {"card_id": target}},
        {"name": "read_card", "arguments": {"card_id": target, "block": "status"}},
    ])

    async def model(**_kwargs):
        call = next(calls, None)
        return {"content": "" if call else "等待结果。", "tool_calls": [call] if call else []}, "stub"

    monkeypatch.setattr(card_tools, "wake_directive", accept)
    monkeypatch.setattr(model_service, "call_main", model)
    await routes._run_message(wid, card, "派工", source_kind="human")
    await event_log.drain(wid, card)
    await policy_runner.drain()
    await event_log.drain(wid, card)
    assert wakes == [target]
    events = event_log.timeline(wid, card)
    dispatches = [e for e in events if e["type"] == "execution_dispatched"]
    assert len(dispatches) == 1 and dispatches[0]["data"]["target"] == target
    reads = [e["data"]["status_reads"] for e in events if e["type"] == "hop_accounting"]
    assert reads == [[], [], [target], [target], [target], []]
    queued = card_store.take_pending_inject_sync(wid, card)
    assert len(queued) == 1 and target in queued[0] and "等待执行卡汇报" in queued[0]


@pytest.mark.parametrize("interrupt", [None, "mixed", "new_run", "incomplete"])
def test_investigation_counts_distinct_consecutive_rounds(
        work, activity_policies, monkeypatch, interrupt):
    wid, card = work["work_id"], work["work_card_id"]
    monkeypatch.setattr(policy_runner, "_spawn", lambda *_: None)
    for seq in range(1, 6):
        tools = ["read_card", "read_file"]
        pair, attempts = "parent-run", len(tools)
        if seq == 3:
            if interrupt == "mixed":
                tools[-1] = "write_file"
            elif interrupt == "new_run":
                pair = "different"
            elif interrupt == "incomplete":
                attempts += 1
        fired = policy_runner.feed(wid, {
            "seq": seq, "ts": time.time(), "card_id": card, "type": "hop_accounting",
            "data": {"pair_id": pair, "round": seq, "executed_tools": tools,
                     "executor_attempts": attempts},
        })
        expect = [INVESTIGATION] if seq == 5 and interrupt is None else []
        assert [f["policy"] for f in fired] == expect


@pytest.mark.parametrize("interruption", [None, "other_target", "report", "progress"])
async def test_polling_only_after_dispatch_and_before_report(work, activity_policies, interruption):
    wid, card = work["work_id"], work["work_card_id"]
    seq = 0

    def feed(event_type, **data):
        nonlocal seq
        seq += 1
        return policy_runner.feed(wid, {
            "seq": seq, "ts": time.time(), "card_id": card, "type": event_type, "data": data,
        })

    def read(n, target="card_057", pair="poll"):
        return feed("hop_accounting", pair_id=pair, round=n,
                    executed_tools=["read_card"], executor_attempts=1, status_reads=[target])

    for n in range(1, 4):
        assert not read(n, pair="before-dispatch"), "未派工不得按等待回执处理"
    assert not feed("execution_dispatched", target="card_057", dispatch_ref="job-1", task_id="job-1")
    assert not read(4)
    if interruption in ("report", "progress"):
        kind = "done" if interruption == "report" else "progress"
        assert not feed("msg_report", kind=kind, **{"from": "card_057", "reply_to": "job-1"})
    assert not read(5, "card_058" if interruption == "other_target" else "card_057")
    fired = read(6)
    if interruption in (None, "progress"):
        assert [item["policy"] for item in fired] == [POLLING]
        assert fired[0]["ctx"]["trigger_data"]["execution_card"] == "card_057"
        action = intervention_store.store().get_action(wid, fired[0]["_actions"][card])
        assert "card_057" in action["message"], "恢复投递也须保留实际执行卡"
    else:
        assert not fired
    await policy_runner.drain()
    queued = card_store.take_pending_inject_sync(wid, card)
    assert len(queued) == (0 if interruption in ("report", "other_target") else 1)
    if queued:
        assert "card_057" in queued[0] and "等待执行卡汇报" in queued[0]
        assert not read(7)
        await policy_runner.drain()
        assert not card_store.take_pending_inject_sync(wid, card)
        feed("hop_accounting", pair_id="after-progress", round=1,
             executed_tools=["write_file"], executor_attempts=1, status_reads=[])
        for n in range(2, 5):
            read(n, pair="after-progress")
        await policy_runner.drain()
        assert not card_store.take_pending_inject_sync(wid, card), "同一派工只提示一次"
    assert fact_store.store().query(wid, types=["execution_dispatched"])[0]["dispatch_ref"] == "job-1"


def test_execution_dispatch_requires_receipt_from_tool():
    cards = {"card_057": {"card_type": "worker"}, "card_058": {"card_type": "sub_project"}}
    for tool, field in (("create_worker_card", "started"), ("create_ui_card", "started"),
                        ("continue_task", "ignited"), ("direct", "delivered")):
        assert not activity_checks.dispatch_target(tool, {"card_id": "card_057", field: False}, cards)
        assert activity_checks.dispatch_target(tool, {"card_id": "card_057", field: True}, cards) == "card_057"
    assert not activity_checks.dispatch_target("direct", {"card_id": "card_058", "delivered": True}, cards)


@pytest.mark.parametrize("arguments", [{"seconds": 60}, {"child_card": "card_002"}])
async def test_removed_wait_is_not_a_tool(work, monkeypatch, arguments):
    from src.api import prompts

    wid, card = work["work_id"], work["work_card_id"]
    monkeypatch.setenv("ECO_GOAL_WAIT_WORKS", wid)

    for auto_mode in (False, True):
        cards = card_store.iter_card_metas(wid)
        cards[card] = {**cards[card], "auto_mode": auto_mode}
        tools = card_tools.build_tool_schemas(card_id=card, work_id=wid, cards=cards)
        names = {tool["name"] for tool in tools}
        assert names and "wait" not in names
        assert ("declare_wait" in names) == auto_mode
        assert "\n- wait：" not in prompts.select_base_prompt(cards[card])
        result = await card_tools.execute_tool(wid, card, "wait", arguments, cards, perm_gate=True)
        assert result["error"]["code"] == "not_found"
