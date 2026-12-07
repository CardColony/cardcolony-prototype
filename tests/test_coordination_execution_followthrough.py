"""定时统筹只能把直接施工交给本轮已核实具备相应工具的收件卡。"""

import json
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.api import card_msg, coordination_runner, message_runner, model_service, routes
from src.infra import coordination_policy, coordination_watcher, policy_runner, policy_set
from src.storage import card_store, coordination_store, event_log, session_facade
from test_coordination import _appoint_kwargs, _mk_card, _seeded_work


@pytest.fixture
async def hourly_dispatch(sandbox, monkeypatch, tmp_path):
    monkeypatch.setenv("ECO_POLICIES_PATH", str(tmp_path / "harness_policies.json"))
    monkeypatch.setattr(policy_set, "_SET", None)
    monkeypatch.setattr(policy_set, "_CONFIG_STAMP", ())
    work, _, _ = await _seeded_work(monkeypatch)
    lead = await _mk_card(work, "项目负责人")
    owner = (await card_store.create_card(
        work, "记录模块负责人", "模型生成", card_type="sub_project", parent=lead, skip_kick=True
    ))["meta"]["card_id"]
    worker = (await card_store.create_card(
        work, "记录模块施工", "模型生成", card_type="worker", parent=owner, skip_kick=True
    ))["meta"]["card_id"]
    agent = coordination_store.PROJECT_AGENT_ID
    appt = (await coordination_store.configure_project_agent(work, _appoint_kwargs()["models"]))["appointment"]
    aid = appt["assignment_id"]
    saved = await coordination_store.save_plan(work, agent, assignment_id=aid, expected_rev=appt["rev"],
        plan={"objective": "项目创建后可读回", "items": [
            {"item_id": "create", "title": "正式存储", "owner_card": owner}]})
    failed = event_log.append_sync(work, worker, {"type": "wb_exec_error", "data": {"error": "原通道停止"}})
    event_log.append_sync(work, worker, {"type": "turn_end", "data": {"outcome": "error", "model_calls": 0}})
    failed_ref = f"event:{work}:{worker}:{failed['seq']}"

    stamp = int(datetime.now(timezone.utc).timestamp()) // 3600 * 3600 + 1
    monkeypatch.setattr(coordination_policy, "time", SimpleNamespace(time=lambda: stamp))
    monkeypatch.setattr(coordination_watcher, "now", lambda: stamp)
    monkeypatch.setattr(coordination_watcher, "_last_clock_slot", {})
    monkeypatch.setattr(coordination_watcher, "_spawn_strong_turn", lambda *args: False)
    coordination_policy.handle(work, aid, {"id": "follow", "op": "save",
        "trigger": coordination_policy.CLOCK_EVENT, "every": "1h", "check": "按原事项处置停工",
        "card_ids": [owner, worker], "coordinator_turn": True}, {owner, worker})
    actual_read = coordination_runner._exec_coord_read
    exit_after_read = set()
    snapshots = []

    async def read(work_id, name, args, allowed, **kwargs):
        if name == "coord_read_card" and args.get("block") == "execution":
            cid = args["card_id"]
            assert cid in allowed
            tools = ["write_file", "bash"] if cid == worker else ["read_file", "create_worker_card"]
            if cid in exit_after_read and any(source == cid for source, _ in snapshots):
                tools = None
            snapshots.append((cid, tools))
            return json.dumps({"card_id": cid, "execution": {"available_tools": tools}})
        return await actual_read(work_id, name, args, allowed, **kwargs)

    wakes = []
    wake_sources = {}

    async def wake(work_id, card_id, *args, **kwargs):
        if kwargs.get("msg_type") == "msg_report":
            return False
        assert work_id == work and kwargs["admission"]()
        wakes.append(card_id)
        wake_sources[card_id] = kwargs["source"]
        return True

    monkeypatch.setattr(coordination_runner, "_exec_coord_read", read)
    monkeypatch.setattr(message_runner, "deliver_now", wake)

    async def next_turn(model):
        nonlocal stamp
        stamp += 3600
        coordination_watcher.tick(work, project_only=True)
        await policy_runner.drain()
        run, = coordination_store.list_runs(work, active_only=True)
        monkeypatch.setattr(model_service, "call_main", model)
        return await coordination_watcher.run_owned_turn(work, agent, aid, "scheduled_coordination", run["run_id"])

    async def dispatch(target, *, kind="execute", read_card="", block="execution", fake_ref="",
                       required_tools=("write_file", "bash"), combined=False, recover=False):
        replies = []
        sentence = "请处理此次项目创建失败。"

        async def model(system, user, **kwargs):
            await kwargs["before_send"]()
            if not kwargs.get("tools"):
                return {"content": "先查失败通道，再把当前工作交给能承接的人。"}, kwargs["model_name"]
            if kind == "notify":
                tools = {tool["name"]: tool["parameters"]["properties"] for tool in kwargs["tools"]}
                assert "notify" not in tools["coord_submit_instruction"]["dispatch"]["enum"]
                nested = tools["coord_save_plan_and_direct"]["instruction"]["properties"]
                assert "notify" not in nested["dispatch"]["enum"]
            previous = kwargs.get("prior_messages") or []
            if previous and previous[-1]["role"] == "tool":
                replies.append(previous[-1]["content"])
            if not replies:
                name, args = "coord_read_events", {"card_id": worker}
            elif len(replies) == 1 and read_card:
                assert failed_ref in replies[0]
                name, args = "coord_read_card", {"card_id": read_card, "block": block}
            elif len(replies) == (2 if read_card else 1):
                assert failed_ref in replies[0]
                args = {"target_card": target, "item_id": "create", "evidence_refs": [failed_ref],
                        "instruction": sentence, "acceptance": "从正式记录读回该项目。"}
                if kind:
                    args["dispatch"] = kind
                if kind == "execute":
                    args["required_tools"] = list(required_tools)
                    if read_card:
                        args["executor_ref"] = re.search(r"\bread:\d+\b", replies[-1]).group()
                        if read_card in exit_after_read:
                            event_log.append_sync(work, read_card, {
                                "type": "turn_end", "data": {"outcome": "error", "model_calls": 0}})
                    if fake_ref:
                        args["executor_ref"] = fake_ref
                name = "coord_submit_instruction"
                if combined:
                    name = "coord_save_plan_and_direct"
                    args = {"plan": {"objective": "创建后立即读回"}, "instruction": args}
            elif recover and len(replies) == 3:
                assert "工具不足" in replies[-1] and not wakes
                name = "coord_submit_instruction"
                args = {"target_card": target, "item_id": "create", "dispatch": "coordinate",
                        "evidence_refs": [failed_ref],
                        "instruction": sentence + "恢复承接后，修复创建入口、复跑正反例，再由使用方按原编号读回。",
                        "acceptance": "创建与拒绝用例通过，使用方从正式记录读回同一项目。"}
            else:
                outcome = "intervened" if wakes else "blocked"
                return {"content": json.dumps({"outcome": outcome, "observed": "原执行器已出错。",
                    "decision": "根据宿主回执记录处置。", "next_check": "核新建项目的正式记录。"})}, kwargs["model_name"]
            return {"tool_calls": [{"name": name, "arguments": args}]}, kwargs["model_name"]

        result = await next_turn(model)
        assert result["status"] == "parsed", result
        receipts = [b["content"] for b in await session_facade.read(work, target)
                    if b["actor"] == f"card:{agent}" and sentence in b["content"]]
        return receipts, wakes, replies[-1]

    return SimpleNamespace(dispatch=dispatch, next_turn=next_turn, work=work, lead=lead,
                           owner=owner, worker=worker, exit_after_read=exit_after_read,
                           snapshots=snapshots, wake_sources=wake_sources,
                           failed_ref=failed_ref, assignment_id=aid,
                           rev=saved["appointment"]["rev"])


@pytest.mark.parametrize("condition", ("missing_read", "invented_ref", "insufficient_tools",
                                       "wrong_card", "card_status", "no_tools", "combined_wrong_card"))
async def test_direct_execution_requires_this_targets_current_capability_read(hourly_dispatch, condition):
    case = hourly_dispatch
    source = "" if condition in ("missing_read", "invented_ref") else case.owner
    if condition in ("wrong_card", "combined_wrong_card"):
        source = case.worker
    receipts, wakes, diagnostic = await case.dispatch(case.owner, read_card=source,
        block="status_block" if condition == "card_status" else "execution",
        fake_ref="read:999" if condition == "invented_ref" else "",
        required_tools=() if condition == "no_tools" else ("write_file", "bash"),
        combined=condition == "combined_wrong_card")
    assert not receipts and not wakes, diagnostic
    if condition == "combined_wrong_card":
        assert coordination_store.panel(case.work, coordination_store.PROJECT_AGENT_ID)["rev"] == case.rev + 1


async def test_verified_direct_execution_can_be_delivered(hourly_dispatch):
    case = hourly_dispatch
    receipts, wakes, diagnostic = await case.dispatch(case.worker, read_card=case.worker)
    assert len(receipts) == 1 and wakes == [case.worker], diagnostic
    assert "【执行交办】" in receipts[0] and "write_file" in receipts[0] and "bash" in receipts[0]
    assert "旧执行者停写后移交" in receipts[0]


@pytest.mark.parametrize("combined", (False, True))
async def test_executor_exits_after_the_model_reads_its_tools(hourly_dispatch, combined):
    case = hourly_dispatch
    case.exit_after_read.add(case.worker)
    receipts, wakes, diagnostic = await case.dispatch(case.worker, read_card=case.worker, combined=combined)
    assert case.snapshots == [(case.worker, ["write_file", "bash"]), (case.worker, None)]
    assert "派工前复查" in diagnostic and "协调承接" in diagnostic
    assert not receipts and not wakes, diagnostic
    agent = coordination_store.PROJECT_AGENT_ID
    assert coordination_runner.board_summary(case.work, agent)["actions"] == []
    assert coordination_store.panel(case.work, agent)["rev"] == case.rev + 1


@pytest.mark.parametrize("kind", ("coordinate", None))
async def test_owner_can_coordinate_without_production_tools(hourly_dispatch, kind):
    case = hourly_dispatch
    receipts, wakes, diagnostic = await case.dispatch(case.owner, kind=kind)
    assert len(receipts) == 1 and wakes == [case.owner], diagnostic
    assert "【协调交办】" in receipts[0] and "旧执行者停写后移交" in receipts[0]
    assert "说明缺什么、需要谁解决" in receipts[0]


@pytest.mark.parametrize("combined", (False, True))
async def test_notice_cannot_deliver_an_instruction_or_wake_the_owner(hourly_dispatch, combined):
    case = hourly_dispatch
    receipts, wakes, diagnostic = await case.dispatch(case.owner, kind="notify", combined=combined)
    assert "知会" in diagnostic
    assert not receipts and not wakes
    agent = coordination_store.PROJECT_AGENT_ID
    assert coordination_runner.board_summary(case.work, agent)["actions"] == []
    assert coordination_store.panel(case.work, agent)["rev"] == case.rev + 1


async def test_refused_executor_recovers_in_turn_and_checks_the_actual_report_next_hour(
        hourly_dispatch, monkeypatch):
    case = hourly_dispatch
    receipts, wakes, diagnostic = await case.dispatch(case.owner, read_card=case.owner, recover=True)
    assert len(receipts) == 1 and wakes == [case.owner], diagnostic
    assert "【协调交办】" in receipts[0] and "【执行交办】" not in receipts[0]
    assert "修复创建入口、复跑正反例" in receipts[0]
    assert "使用方从正式记录读回同一项目" in receipts[0]
    assert "阶段回报后直接接续" in receipts[0]
    assert "把后续安排接入原任务并落实接手" in receipts[0]
    agent = coordination_store.PROJECT_AGENT_ID
    action, = coordination_runner.board_summary(case.work, agent)["actions"]
    assert action["execution_evidence"] == []

    message = action["msg_id"]
    bound_source = case.wake_sources[case.owner]
    assert bound_source["coordination_msg_id"] == message

    async def report_from_card(content, *, source=None, **arguments):
        model_calls = 0

        async def model(**kwargs):
            nonlocal model_calls
            model_calls += 1
            if model_calls > 1:
                return {"content": "已回报上级。", "tool_calls": []}, "stub"
            return {"tool_calls": [{"name": "report_up",
                                    "arguments": {"content": content, **arguments}}]}, "stub"

        previous_seq = max((e["seq"] for e in event_log.timeline(case.work, case.owner)), default=0)
        monkeypatch.setattr(model_service, "call_main", model)
        await routes._run_message(
            case.work, case.owner, content, source=source, append_user=source is None,
            source_kind="directive" if source else "human")
        await event_log.drain(case.work, case.owner)
        owed = [e["data"] for e in event_log.timeline(case.work, case.owner)
                if e["seq"] > previous_seq and e["type"] == "action_not_executed"]
        original, = [b for b in await session_facade.read(case.work, case.lead)
                     if content in b["content"] and b["content"].startswith("[[card-msg ")]
        return card_msg.parse_header(original["content"]), owed, model_calls

    ordinary, _, _ = await report_from_card("普通回报尝试伪填统筹私参。", _coordination_msg_id=message)
    assert ordinary["reply_to"] == ""
    unrelated, owed, _ = await report_from_card(
        "同轮明确汇报另一项任务。", source=bound_source, task="cmsg-other")
    assert unrelated["reply_to"] == "cmsg-other"
    assert coordination_runner.read_execution_evidence(case.work, agent, action["action_key"]) == []
    assert owed[0]["reports"][agent] == "not_sent"

    actual, owed, model_calls = await report_from_card(
        "已用正式读取入口读回本次创建的项目。", source=bound_source)
    assert actual["type"] == "msg_report" and actual["from"] == case.owner
    assert actual["reply_to"] == message
    assert owed == [] and model_calls == 2
    reply = actual["id"]
    board_reads = []

    async def check(system, user, **kwargs):
        await kwargs["before_send"]()
        if not kwargs.get("tools"):
            return {"content": "检查上次交办后实际提交的执行回执。"}, kwargs["model_name"]
        previous = kwargs.get("prior_messages") or []
        if previous and previous[-1]["role"] == "tool":
            board = json.loads(previous[-1]["content"])
            board_reads.append(board)
            return {"content": json.dumps({"outcome": "blocked", "observed": "负责人已回报本次读回。",
                "decision": "继续核实共用实例。", "next_check": "读取真实浏览器结果。"})}, kwargs["model_name"]
        return {"tool_calls": [{"name": "coord_plan_board",
            "arguments": {"op": "read", "item_id": "create"}}]}, kwargs["model_name"]

    assert (await case.next_turn(check))["status"] == "parsed"
    board, = board_reads
    previous_action, = board["recent_instructions"]
    assert previous_action["receipt_id"] == action["receipt_id"]
    assert previous_action["latest_verified_reply"] == f"receipt:{reply}"
    assert wakes == [case.owner]


@pytest.mark.parametrize("repair", ("dispatch", "rejected", "prose", "model_error"))
async def test_scheduled_intervention_has_a_separate_execution_recovery(hourly_dispatch, repair):
    case = hourly_dispatch
    agent = coordination_store.PROJECT_AGENT_ID
    await coordination_store.board_apply(
        case.work, agent, assignment_id=case.assignment_id, expected_rev=case.rev,
        changes=[{"op": "update", "item_id": "create", "status": "doing"}],
        reason="项目创建验收已在办。")
    fake_receipt = "rcp_123456abcdef"
    claim = json.dumps({
        "outcome": "intervened", "observed": "原执行器已退出。",
        "decision": f"已发令，回执 {fake_receipt}。", "next_check": "检查读回。",
    }, ensure_ascii=False)
    calls = []

    async def model(system, user, **kwargs):
        await kwargs["before_send"]()
        route = kwargs["model_name"]
        calls.append(user)
        if len(calls) == 1:
            return {"content": "沿自己保存的交付计划核查正式工作。"}, route
        if len(calls) == 2:
            return {"tool_calls": [{"name": "coord_read_events",
                                    "arguments": {"card_id": case.worker}}]}, route
        if len(calls) == 3:
            return {"content": "缺少收口字段。"}, route
        if len(calls) == 4:
            assert "收口格式无效" in user
            return {"content": f"## 已发令\n\n```json\n{claim}\n```"}, route
        if len(calls) == 5:
            assert "本轮正式发令 0 条" in user
            assert fake_receipt not in json.dumps(kwargs["prior_messages"])
            assert {tool["name"] for tool in kwargs["tools"]} == {
                "coord_submit_instruction", "coord_save_plan_and_direct"}
            if repair == "prose":
                return {"content": claim}, route
            if repair == "model_error":
                raise RuntimeError("恢复调用失败")
            return {"tool_calls": [{"name": "coord_submit_instruction", "arguments": {
                "target_card": case.owner, "item_id": "create",
                "evidence_refs": [case.failed_ref if repair == "dispatch" else "fake"],
                "instruction": "请恢复创建流程。", "acceptance": "从正式记录读回。",
            }}]}, route
        assert repair == "dispatch" and len(calls) == 6
        return {"content": json.dumps({
            "outcome": "intervened", "observed": "原执行器已退出。",
            "decision": "按正式工具回执继续。", "next_check": "检查读回。",
        }, ensure_ascii=False)}, route

    result = await case.next_turn(model)
    chat = await session_facade.read(case.work, coordination_store.PROJECT_CHAT_SESSION)
    summary = chat[-1]["content"]
    assert fake_receipt not in summary
    assert coordination_store.get_run(case.work, result["run_id"])["phase"] == "archived"
    if repair == "dispatch":
        assert result["status"] == "parsed"
        receipt, = result["instructions"]
        assert receipt["target_card"] == case.owner and receipt["woke"]
        assert summary.count(receipt["receipt_id"]) == 1
        return

    assert len(calls) == 5
    assert result["status"] == "unparsed" and not result["instructions"]
    assert result["detail"]["checked_cards"] == [case.worker]
    assert result["detail"]["unchecked_items"] == ["create"]
    assert "拟议交办待处理" in summary and "没有确认送达的指令" in summary
    assert coordination_runner.board_summary(case.work, agent)["actions"] == []

    async def next_model(system, user, **kwargs):
        await kwargs["before_send"]()
        if not kwargs["tools"]:
            assert result["run_id"] not in user
            return {"content": "继续查计划事项。"}, kwargs["model_name"]
        assert result["run_id"] in user and "拟议交办待处理" in user
        assert fake_receipt not in user
        return {"content": json.dumps({
            "outcome": "unverified", "observed": "证据尚待确认。",
            "decision": "保留待核。", "next_check": "读取工作记录。",
        })}, kwargs["model_name"]

    assert (await case.next_turn(next_model))["status"] == "unparsed"
    assert coordination_runner.board_summary(case.work, agent)["actions"] == []


async def test_scheduled_close_reports_real_delivery_even_if_model_fails(hourly_dispatch):
    case = hourly_dispatch
    hop = 0

    async def model(system, user, **kwargs):
        nonlocal hop
        await kwargs["before_send"]()
        hop += 1
        route = kwargs["model_name"]
        if hop == 1:
            return {"content": "检查原执行器的失败。"}, route
        if hop == 2:
            return {"tool_calls": [{"name": "coord_read_events",
                                    "arguments": {"card_id": case.worker}}]}, route
        if hop == 3:
            return {"tool_calls": [{"name": "coord_submit_instruction", "arguments": {
                "target_card": case.owner, "item_id": "create", "evidence_refs": [case.failed_ref],
                "instruction": "恢复原交付。", "acceptance": "从正式记录读回。",
            }}]}, route
        raise RuntimeError("模型收口失败")

    result = await case.next_turn(model)
    assert result["status"] == "error"
    receipt, = result["instructions"]
    assert receipt["target_card"] == case.owner and receipt["woke"]
    chat = await session_facade.read(case.work, coordination_store.PROJECT_CHAT_SESSION)
    summary = chat[-1]["content"]
    assert "核查未完成" in summary and "没有确认送达的指令" not in summary
    assert summary.count(receipt["receipt_id"]) == 1
