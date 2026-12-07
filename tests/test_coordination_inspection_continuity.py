"""定时统筹保存并复用推进方案，按当前授权接续同一巡检事项。"""

from copy import deepcopy
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.api import model_config, model_service
from src.infra import coordination_policy, coordination_watcher, policy_runner, policy_set
from src.infra.errors import ModelError
from src.model_gateway.gateway import turn_messages
from src.storage import card_store, coordination_store, event_log, session_facade
from test_coordination import _appoint_kwargs, _mk_card, _seeded_work


@pytest.fixture
async def hourly_inspection(sandbox, monkeypatch):
    work, _, _ = await _seeded_work(monkeypatch)
    owner = await _mk_card(work, "交付负责人")
    agent = coordination_store.PROJECT_AGENT_ID
    models = _appoint_kwargs()["models"]
    appt = (await coordination_store.configure_project_agent(work, models))["appointment"]
    assignment_id = appt["assignment_id"]
    monkeypatch.setenv("ECO_POLICIES_PATH", str(sandbox.tmp / "continuity-policies.json"))
    monkeypatch.setattr(policy_set, "_SET", None)
    monkeypatch.setattr(policy_set, "_CONFIG_STAMP", ())
    monkeypatch.setattr(model_config, "load", lambda: {"models": {models["strong"]: {}}})
    stamp = int(datetime.now(timezone.utc).timestamp()) // 3600 * 3600 + 1
    monkeypatch.setattr(coordination_policy, "time", SimpleNamespace(time=lambda: stamp))
    monkeypatch.setattr(coordination_watcher, "now", lambda: stamp)
    monkeypatch.setattr(coordination_watcher, "_last_clock_slot", {})
    monkeypatch.setattr(coordination_watcher, "_spawn_strong_turn", lambda *args: False)
    rule = coordination_policy.handle(work, assignment_id, {
        "id": "delivery", "op": "save", "trigger": coordination_policy.CLOCK_EVENT, "every": "1h",
        "check": "依正式目标核查交付", "card_ids": [owner], "coordinator_turn": True,
    }, {owner})["policy"]
    event_log.append_sync(work, owner, {"type": "worker_done", "data": {"result": "完成第一版实现"}})

    async def run_next_hour(model, *, expected_status="parsed"):
        nonlocal stamp
        stamp += 3600
        monkeypatch.setattr(model_service, "call_main", model)
        coordination_watcher.tick(work, project_only=True)
        await policy_runner.drain()
        waiting, = coordination_store.list_runs(work, active_only=True)
        run_id = waiting["run_id"]
        result = await coordination_watcher.run_owned_turn(work, agent, assignment_id, "scheduled_coordination", run_id)
        assert result["status"] == expected_status, result
        assert coordination_store.get_run(work, run_id)["phase"] == "archived"
        return result

    return SimpleNamespace(work=work, owner=owner, appt=appt, policy_id=rule["id"], run_next_hour=run_next_hour)


@pytest.mark.parametrize("narrow_grant", [False, True], ids=["unchanged-scope", "narrowed-scope"])
async def test_next_check_reaches_only_the_authorized_fieldwork_hop(hourly_inspection, narrow_grant):
    case = hourly_inspection
    work, owner, appt = case.work, case.owner, case.appt
    agent, assignment_id = coordination_store.PROJECT_AGENT_ID, appt["assignment_id"]
    previous_check = "核对工单紫藤的用户读回原件"
    approach = "先验收项目交付，再推进独立接口。"
    next_check = previous_check
    outbounds = []

    async def model(system, user, **kwargs):
        await kwargs["before_send"]()
        inputs = {"system": system, "user": user, "prior": kwargs.get("prior_messages"), "tail": kwargs["turn_tail"]}
        outbounds.append(deepcopy(inputs))
        if not kwargs["tools"]:
            return {"content": approach}, kwargs["model_name"]
        if (inputs["prior"] or [{}])[-1].get("role") != "tool":
            return {"tool_calls": [{"name": "coord_read_events", "arguments": {"card_id": owner}}]}, kwargs["model_name"]
        return {"content": json.dumps({"outcome": "continue", "observed": "执行记录有交付。",
                                       "decision": "维持当前安排。", "next_check": next_check},
                                      ensure_ascii=False)}, kwargs["model_name"]

    await case.run_next_hour(model)
    assert len(outbounds) == 3
    assert "各域可以连续做到哪个用户可用的结果" in outbounds[0]["user"]
    assert "阶段回报后的执行" in outbounds[1]["user"]
    assert coordination_store.panel(work, agent)["board"]["approach"] == approach
    next_check = "复核本轮的新进展"
    if narrow_grant:
        await coordination_store.control_op(
            work, agent, assignment_id=assignment_id, op="set_grant",
            expected_rev=coordination_store.panel(work, agent)["rev"],
            observe={"scope": "cards", "ids": [owner]})
    current = coordination_store.panel(work, agent)
    assert (current["control_seq"] != appt["control_seq"]) == narrow_grant
    await coordination_store.add_observation(
        work, agent, assignment_id=assignment_id, kind="strong_turn", status="parsed",
        detail={"trigger": "scheduled_coordination", "policy_id": case.policy_id + "-other",
                "control_seq": current["control_seq"], "management_decision": {"next_check": "其他规则的审稿暗号"}})
    await coordination_store.add_observation(
        work, agent, assignment_id=assignment_id, kind="strong_turn", status="parsed",
        detail={"trigger": "scheduled_coordination", "management_decision": {"next_check": "无规则归属的旧版暗号"}})

    outbounds.clear()
    await case.run_next_hour(model)
    assert len(outbounds) == 2
    for inputs in outbounds:
        sent = json.dumps(inputs, ensure_ascii=False)
        assert "其他规则的审稿暗号" not in sent and "无规则归属的旧版暗号" not in sent
    if narrow_grant:
        sent = json.dumps(outbounds, ensure_ascii=False)
        assert previous_check not in sent and approach not in sent
    else:
        # 须显式提供给核查跳，即使旧对话未来被折叠也能据此续查。
        assert previous_check in outbounds[0]["user"]
        assert approach in json.dumps(outbounds[0]["prior"], ensure_ascii=False)


async def test_scheduled_fieldwork_keeps_recent_dialogue_and_pins_plan_board(hourly_inspection):
    case = hourly_inspection
    chat_sid = coordination_store.PROJECT_CHAT_SESSION
    old_context = "旧交付的历史原件"
    recent = ("前一轮新裁定", "这一轮新裁定")
    scope = {"kind": "user_chat", "assignment_id": case.appt["assignment_id"], "card_ids": [case.owner]}
    for utterance in (old_context + "原文" * 2500, *recent):
        await session_facade.append_many(case.work, chat_sid, [
            {"actor": "human", "content": utterance, "coordination_scope": scope},
            {"actor": "assistant", "content": "已收到。", "coordination_scope": scope},
        ], emit_event=False)
    requests = []

    async def model(system, user, **kwargs):
        await kwargs["before_send"]()
        request = (kwargs.get("prior_messages") or []) + turn_messages(user, kwargs["turn_tail"], None)
        requests.append(request)
        if not kwargs["tools"]:
            assert kwargs["prior_messages"] is None
            assert all(text not in str(request) for text in recent)
            return {"content": "独立安排本次交付核查。"}, kwargs["model_name"]
        if len(requests) == 2:
            assert old_context not in str(request)
            assert all(text in str(request) for text in recent)
            assert "coord_read_dialogue" in system
            return {"tool_calls": [{"name": "coord_read_dialogue", "arguments": {
                "card_id": coordination_store.PROJECT_AGENT_ID}}]}, kwargs["model_name"]
        assert request[:len(requests[1])] == requests[1]
        assert sum(message["content"].startswith("统筹计划板（当前快照") for message in request) == 1
        if len(requests) == 3:
            assert old_context in request[-1]["content"]
            return {"tool_calls": [{"name": "coord_read_events", "arguments": {
                "card_id": case.owner}}]}, kwargs["model_name"]
        assert "完成第一版实现" in request[-1]["content"]
        return {"content": json.dumps({"outcome": "continue", "observed": "已读到交付。",
                                        "decision": "维持安排。", "next_check": "查下一份交付。"})}, kwargs["model_name"]

    await case.run_next_hour(model)
    assert len(requests) == 4


@pytest.mark.parametrize("full_project", [True, False], ids=["project-wide", "parent-only"])
async def test_worker_created_during_inspection_follows_the_current_grant(hourly_inspection, full_project):
    case = hourly_inspection
    if not full_project:
        await coordination_store.control_op(
            case.work, coordination_store.PROJECT_AGENT_ID, assignment_id=case.appt["assignment_id"],
            op="set_grant", expected_rev=case.appt["rev"], observe={"scope": "cards", "ids": [case.owner]})

    worker = ""
    proof = "新建执行者已生成第一份交付原件"
    receipts = []

    async def model(system, user, **kwargs):
        nonlocal worker
        await kwargs["before_send"]()
        previous = kwargs.get("prior_messages") or []
        if not kwargs["tools"]:
            assert not worker
            return {"content": "安排核查负责卡执行情况。"}, kwargs["model_name"]
        if not worker:
            child = await card_store.create_card(
                case.work, "本轮新建的执行者", "模型生成", card_type="worker", parent=case.owner, skip_kick=True)
            worker = child["meta"]["card_id"]
            event_log.append_sync(case.work, worker, {"type": "worker_done", "data": {"result": proof}})
            name, args = "coord_read_card", {"card_id": case.owner, "block": "execution"}
        else:
            assert previous[-1]["role"] == "tool"
            receipts.append(previous[-1]["content"])
            if len(receipts) == 1:
                name, args = "coord_read_events", {"card_id": worker}
            elif len(receipts) == 2:
                name, args = "coord_read_events", {"card_id": case.owner}
            else:
                return {"content": json.dumps({"outcome": "continue", "observed": "已核对授权内最近事件。",
                    "decision": "继续原工作。", "next_check": "核下一次交付。"})}, kwargs["model_name"]
        return {"tool_calls": [{"name": name, "arguments": args}]}, kwargs["model_name"]

    await case.run_next_hour(model)
    parent, worker_events, _ = receipts
    parent_view = json.loads(parent[parent.index("{"):])
    children = [c["card_id"] for c in parent_view["execution"]["existing_executors"]]
    if full_project:
        assert worker in children
        assert proof in worker_events
    else:
        assert worker not in children and worker not in parent
        assert "不在授权观察范围内" in worker_events and proof not in worker_events


async def test_verified_route_requires_native_call_for_first_scheduled_read(hourly_inspection, monkeypatch):
    case = hourly_inspection
    name = case.appt["models"]["strong"]
    monkeypatch.setattr(model_config, "load", lambda: {"models": {name: {"required_tool_choice": True}}})
    outbound = []

    async def model(system, user, **kwargs):
        await kwargs["before_send"]()
        assert kwargs["allow_native_text_tools"] is False
        outbound.append(kwargs.get("tool_choice"))
        if not kwargs["tools"]:
            return {"content": "独立排查已登记的交付。"}, name
        if kwargs.get("tool_choice") == "required":
            offered = {schema["name"] for schema in kwargs["tools"]}
            assert offered == {"coord_read_card", "coord_read_events", "coord_read_dialogue", "coord_plan_board"}
            return {"tool_calls": [{"name": "coord_read_events", "arguments": {"card_id": case.owner}}]}, name
        assert "完成第一版实现" in kwargs["prior_messages"][-1]["content"]
        return {"content": json.dumps({"outcome": "continue", "observed": "查到本轮交付。",
            "decision": "继续施工。", "next_check": "核对下一份交付。"})}, name

    await case.run_next_hour(model)
    assert outbound == [None, "required", None]
    outbound.clear()
    await case.run_next_hour(model)
    assert outbound == ["required", None]


async def test_editable_approach_survives_item_edits_and_replans_for_a_new_objective(hourly_inspection, client):
    case = hourly_inspection
    agent = coordination_store.PROJECT_AGENT_ID
    aid = case.appt["assignment_id"]
    endpoint = f"/api/works/{case.work}/coordination/agent"
    approach = "先交完整读回，再做本地约束验证。"
    edited = "读回和卡权限验证分别并行。"
    new_approach = "新阶段先完成正式接口交接。"
    new_goal = "交付全新的正式接口"
    planning = []
    boards = []

    async def model(system, user, **kwargs):
        await kwargs["before_send"]()
        route = kwargs["model_name"]
        if not kwargs["tools"]:
            assert new_goal in user and edited not in user
            planning.append(user)
            return {"content": new_approach}, route
        prior = kwargs["prior_messages"] or []
        if prior[-1]["role"] != "tool":
            board, = [msg["content"] for msg in prior
                      if msg.get("content", "").startswith("统筹计划板（当前快照")]
            boards.append(board)
            return {"tool_calls": [{"name": "coord_read_events", "arguments": {"card_id": case.owner}}]}, route
        return {"content": json.dumps({"outcome": "blocked", "observed": "查到交付记录。",
            "decision": "继续核正式读回。", "next_check": "看交付回执。"}, ensure_ascii=False)}, route

    payload = {"op": "board_apply", "assignment_id": aid, "expected_rev": case.appt["rev"]}
    created = await client.post(endpoint, json={**payload, "approach": approach})
    assert created.status_code == 200 and created.json()["approach"] == approach
    await case.run_next_hour(model)
    assert approach in boards[-1] and not planning

    conflict = await client.post(endpoint, json={**payload, "approach": edited})
    assert conflict.status_code == 409 and conflict.json()["approach"] == approach
    payload["expected_rev"] = created.json()["rev"]
    changed = await client.post(endpoint, json={**payload, "approach": edited, "changes": [{
        "op": "add", "title": "记录读回", "owner_card": case.owner,
        "next_result": "新建项目后刷新读回", "priority": 10}]})
    assert changed.status_code == 200
    same = await client.post(endpoint, json={**payload, "expected_rev": changed.json()["rev"], "approach": edited})
    assert same.json()["rev"] == changed.json()["rev"]
    await coordination_store.save_plan(
        case.work, agent, assignment_id=aid, expected_rev=same.json()["rev"],
        plan={"_coord_approach": "旧写口伪造方案", "wake_standards": []})
    await case.run_next_hour(model)
    assert edited in boards[-1] and "新建项目后刷新读回" in boards[-1] and not planning
    current = (await client.get(endpoint)).json()
    assert current["board"]["approach"] == edited and "_coord_approach" not in current["plan"]

    await coordination_store.board_apply(case.work, agent, assignment_id=aid, expected_rev=current["rev"],
                                        changes=None, objective=new_goal)
    await case.run_next_hour(model)
    assert len(planning) == 1 and new_approach in boards[-1] and edited not in boards[-1]
    await case.run_next_hour(model)
    assert len(planning) == 1 and new_approach in boards[-1]


async def test_objective_change_during_inspection_stops_old_goal_tools(hourly_inspection):
    case = hourly_inspection
    agent = coordination_store.PROJECT_AGENT_ID
    aid = case.appt["assignment_id"]
    saved = await coordination_store.board_apply(
        case.work, agent, assignment_id=aid, expected_rev=case.appt["rev"],
        changes=None, objective="旧阶段目标", approach="按旧阶段交接。")

    async def model(system, user, **kwargs):
        await kwargs["before_send"]()
        assert kwargs["tools"]
        await coordination_store.board_apply(case.work, agent, assignment_id=aid, expected_rev=saved["rev"],
                                            changes=None, objective="下一阶段目标")
        return {"tool_calls": [{"name": "coord_read_events", "arguments": {"card_id": case.owner}}]}, kwargs["model_name"]

    outcome = await case.run_next_hour(model, expected_status="skipped")
    assert "总目标已经变更" in outcome["detail"]["why"]
    assert coordination_store.panel(case.work, agent)["board"]["approach"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [None, "required"])
async def test_native_inspection_does_not_accept_text_lookalike(choice):
    class ProseGateway:
        config = {"models": {"stub": {}}}

        async def stream_call(self, *args, **kwargs):
            assert kwargs.get("tool_choice") == choice
            yield {"content": '<tool_call>{"name":"coord_read_events","arguments":{}}</tool_call>',
                   "tool_calls": [], "terminal_received": True,
                   "protocol_meta": {"endpoint_protocol": "native", "native_calls": 0}}

    call = model_service.call_main("查证。", "读最新事件。", model_name="stub", gateway=ProseGateway(),
                                  tools=[{"name": "coord_read_events"}], tool_choice=choice,
                                  allow_native_text_tools=False)
    if choice == "required":
        with pytest.raises(ModelError, match="REQUIRED_TOOL_CALL_MISSING"):
            await call
    else:
        result, _ = await call
        assert result["tool_calls"] == []
