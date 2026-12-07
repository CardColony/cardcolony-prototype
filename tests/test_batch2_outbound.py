# -*- coding: utf-8 -*-
"""批二验收（2026-11-20 · 成本优化任务书 §二/§三/§四）：**实际出站**证据。

抓取点＝``httpx.AsyncClient.send``——它在适配器序列化之后、真正上网之前，
所以抓到的字节就是**适配器实际发出的请求正文**（OpenAI 兼容 chat-completions
与 Responses 两类序列化都在这里被抓到）。

覆盖：

- **首跳 / 真工具续跳 / 同跳重试**（同位置重发）；
- 同一回合里的一次**真实状态写入**（写在首跳与工具续跳之间）⇒ 续跳出站看得到
  新状态（清单/子卡现状走 tail 通道，每跳重渲染）；
- 每次出站里**清单/子卡快照各最多一份**；
- **三组读数**（第一批完成／仅移位／按任务缩量）。

隔离：pytest 沙箱（tests/conftest.py 的 ``sandbox`` 夹具）——不碰真实数据目录。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest

from src.api import context_regions  # noqa: F401
from outbound_probe import (CHILD_MARK, DEP_MARK, LIST_MARK,  # noqa: F401
                            OutboundRecorder, TurnScript, frame_finish,
                            frame_text, frame_tool, lcp_bytes, seg_bytes, sse)

ROOT = Path(__file__).resolve().parents[1]


# ============================================================
# 小世界：管理卡 ＋ 领域子卡 ＋ 一个带大正稿的目标卡
# ============================================================

TARGET_DOC = """# 上位需求正稿 v1.0

## A1 负责范围
本节写清楚谁负责什么。

- **A1 条目一**：核验方式与判据在这里。
  比对对象：正稿与实现。
  不合格：实现与正稿不一致。
- **A2 条目二**：第二条判据。
  比对对象：同上。

## A2 验收判据
整体验收必须同时证明下面几条：

1. 记录正确：权威清楚。
2. 分支正确：能建新方向。
3. 执行保真：行为基线逐项对照。
"""

NEW_CARD_ID = "card_new01"
NEW_CARD_TITLE = "本轮新建的子卡"


async def _mk_world(sandbox) -> dict[str, Any]:
    """建一棵小树：管理卡（域子卡×2 ＋ 孙卡×1）＋ 目标卡（带正稿）。"""
    from src.storage import card_store, work_store

    w = await work_store.create_work("批二出站验收")
    wid = w["work_id"]
    root = w["work_card_id"]

    async def _mk(title: str, parent: str, ctype: str = "sub_project") -> str:
        r = await card_store.create_card(
            wid, title, "用户直接创建", card_type=ctype, parent=parent,
            mission=f"{title}的使命。", skip_kick=True)
        assert "error" not in r, r
        return str((r.get("meta") or {}).get("card_id") or "")

    mid = await _mk("管理卡", root)
    cid1 = await _mk("子领域甲", mid)
    cid2 = await _mk("子领域乙", mid)
    cid3 = await _mk("孙卡丙", cid1)
    # 对象卡挂在**执行方**下面（父子线 ⇒ 可读全卡面；关系线只可读需求文档）
    tid = await _mk("目标卡", mid)

    # 子卡现状写厚一点（缩量前的子卡区就是被这些现状撑大的）
    for cid, tag in ((cid1, "甲"), (cid2, "乙"), (cid3, "丙")):
        await card_store.update_card(
            wid, cid, {"status_block": f"{tag}的现状。" + ("细节。" * 400)},
            "铺现状")
    # 目标卡的正稿（依赖区的正文源）
    await card_store.update_card(wid, tid, {"requirements": TARGET_DOC}, "写正稿")
    # 管理卡依赖目标卡：关系说明点名了 A1/A2 条款（定位锚）
    await card_store.update_card(
        wid, mid,
        {"relations": [{"target": tid, "kind": "依赖",
                        "detail": "消费目标卡需求文档正稿 A1/A2 中判给本域的条目。"}]},
        "立依赖")

    # 座位：生产在用的 ECO 座（openai 兼容直连）
    from src.storage import model_override as _mo
    _mo.put_row(wid, mid, {"model": "ds-v41-flash-eco-amr"}, src="manual")
    return {"wid": wid, "root": root, "mid": mid,
            "children": [cid1, cid2, cid3], "target": tid}


def _sync_new_child(wid: str, parent: str) -> str:
    """**同步**建一张子卡（替身回包里调；走正常存储入口的同一张表）。"""
    from src.storage import card_db

    def _fn(conn):
        card_db.insert_card(
            conn,
            {"card_id": NEW_CARD_ID, "work_id": wid, "title": NEW_CARD_TITLE,
             "source": "用户直接创建", "parent": parent,
             "card_type": "sub_project", "mission": "本轮才建的。",
             "created_at": "", "updated_at": "", "status_block": "",
             "requirements": "", "relations": [], "links": [], "tags": [],
             "goal_state": "", "goal_rounds": 0, "project_class": "",
             "mode": "manual", "abilities": [], "content_hash": ""},
            {"mission": "本轮才建的。", "status_block": "",
             "requirements": ""},
        )
        return NEW_CARD_ID

    out = str(card_db.write_sync(wid, _fn) or NEW_CARD_ID)
    # 写没落盘要当场知道（写路径失败会被吞掉 ⇒ 断言读回）
    back = card_db.read_sync(wid, lambda conn: [
        r["card_id"] for r in conn.execute(
            "SELECT card_id FROM cards WHERE card_id=?", (NEW_CARD_ID,))], [])
    assert back, "新卡没落盘（写路径失败被吞了）"
    return out


def _sync_update_child(wid: str, card_id: str, marker: str) -> str:
    """**同步**改一张卡的现状（替身回包里调；走正常存储入口的同一张表）。"""
    from src.storage import card_db

    def _fn(conn):
        conn.execute(
            "UPDATE cards SET status_block = ? WHERE card_id = ?",
            (marker + "新的现状正文。", card_id))
        return card_id

    card_db.write_sync(wid, _fn)
    back = card_db.read_sync(wid, lambda conn: [
        r["status_block"] for r in conn.execute(
            "SELECT status_block FROM cards WHERE card_id=?", (card_id,))], [])
    assert back and marker in back[0], "现状写入没落盘"
    return card_id


async def _run_turn(wid: str, card_id: str, script: TurnScript,
                     monkeypatch, task_binding: Optional[dict] = None
                     ) -> OutboundRecorder:
    """走生产入口跑一轮（routes._run_message），出站全被记录。"""
    from src.api import routes
    rec = OutboundRecorder(script)
    rec.install(monkeypatch)
    await routes._run_message(wid, card_id, "把这件事按判据做完", None,
                              source_kind="human",
                              task_binding=task_binding)
    return rec


@pytest.fixture(autouse=True)
def _stub_keys(monkeypatch):
    """替身用的假 key（请求体不受影响，**不出网**：httpx 已被拦）。"""
    for env in ("OPENDESIGN_API_KEY", "VOLCENGINE_CODING_API_KEY",
                "ZHIPU_CODING_API_KEY", "MINIMAX_API_KEY"):
        monkeypatch.setenv(env, "stub-key-not-used")


# ============================================================
# 用例
# ============================================================

@pytest.mark.asyncio
async def test_outbound_material_once_per_request(sandbox, monkeypatch):
    """首跳／同跳重试／工具续跳：每次出站里清单与子卡快照**各最多一份**。"""
    w = await _mk_world(sandbox)
    script = TurnScript(fail_first=True)
    rec = await _run_turn(w["wid"], w["mid"], script, monkeypatch)

    assert len(rec.requests) >= 3, (
        f"应有：断连首试＋同跳重试＋工具续跳（实得 {len(rec.requests)}）")
    for r in rec.requests:
        joined = rec.joined(r["index"])
        assert joined.count(LIST_MARK) == 1, f"第 {r['index']} 次出站清单份数≠1"
        assert joined.count(CHILD_MARK) == 1, f"第 {r['index']} 次出站子卡份数≠1"
    # 同跳重试：两次请求**逐字一致**（同一位置、同一快照）
    assert rec.requests[0]["raw"] == rec.requests[1]["raw"], "同位置重试必须复用原快照"
    # 工具续跳：原生调用与结果整对
    cont = rec.requests[-1]["body"]
    roles = [m.get("role") for m in cont.get("messages") or []]
    assert "assistant" in roles and "tool" in roles, "续跳请求里没有工具轮"


@pytest.mark.asyncio
async def test_current_card_facts_leave_shared_wire_prefix_intact(sandbox, monkeypatch):
    """本卡现状变化时，独立回合仍共享正稿，依赖说明在当轮尾部。"""
    from src.storage import card_store

    async def first_request(enabled, status):
        monkeypatch.setenv("CONTEXT_STABLE_CARD_PREFIX", "1" if enabled else "0")
        world = await _mk_world(sandbox)
        await card_store.update_card(
            world["wid"], world["mid"],
            {"status_block": status, "requirements": "本卡验收正稿\n" + ("保留完整判据。\n" * 400)},
            "准备当前卡材料",
        )
        recorder = await _run_turn(world["wid"], world["mid"], TurnScript(), monkeypatch)
        return recorder.requests[0]

    old = [await first_request(False, status) for status in ("旧版现状甲", "新版现状乙")]
    new = [await first_request(True, status) for status in ("旧版现状甲", "新版现状乙")]
    assert old[0]["body"]["messages"][0] != old[1]["body"]["messages"][0]
    assert new[0]["body"]["messages"][0] == new[1]["body"]["messages"][0]
    old_common = lcp_bytes(*(r["raw"].decode("utf-8") for r in old))
    new_common = lcp_bytes(*(r["raw"].decode("utf-8") for r in new))
    assert new_common > old_common + 8000
    for recorded, status in zip(new, ("旧版现状甲", "新版现状乙")):
        messages = recorded["body"]["messages"]
        system = messages[0]["content"]
        assert "本卡验收正稿" in system and "## 依赖关联" not in system
        assert "上位需求正稿 v1.0" not in system
        assert status not in system
        user_pos = next(i for i, m in enumerate(messages) if m["role"] == "user")
        facts = [m["content"] for m in messages[user_pos + 1:]
                 if m.get("content", "").startswith("〔当前卡现状与影子〕")]
        assert len(facts) == 1 and f"1│ {status}" in facts[0]
        relations = [m for m in messages[user_pos + 1:]
                     if m["content"].startswith("〔当前卡依赖关联〕")]
        assert len(relations) == 1 and relations[0]["role"] == "system"
        assert "消费目标卡需求文档正稿 A1/A2" in relations[0]["content"]
    print(f"当前卡现状变化，实际出站公共前缀 {old_common} B -> {new_common} B")


@pytest.mark.asyncio
async def test_outbound_current_card_facts_frozen_with_edit_receipts(sandbox, monkeypatch):
    """本卡现状、笔记固定在工具消息前；本轮新版本只经改动回执。"""
    from src.storage import card_store, shadow_store

    monkeypatch.setenv("CONTEXT_STABLE_CARD_PREFIX", "1")
    world = await _mk_world(sandbox)
    wid, card = world["wid"], world["mid"]
    await card_store.update_card(wid, card, {"status_block": "旧现状标记-alpha"}, "铺现状")
    await shadow_store.write_note(wid, card, "旧笔记标记-alpha")
    assert await shadow_store.read_note(wid, card) == "旧笔记标记-alpha"

    def edit_script(index, _body):
        if index == 0:
            return sse(frame_tool("edit-status", "edit_status", {
                "old_string": "旧现状标记-alpha", "new_string": "新现状标记-beta",
            }), frame_finish("tool_calls"))
        if index == 1:
            return sse(frame_tool("edit-note", "edit_note", {
                "old_string": "旧笔记标记-alpha", "new_string": "新笔记标记-beta",
            }), frame_finish("tool_calls"))
        return sse(frame_text("已整理。"), frame_finish("stop"))

    recorder = await _run_turn(wid, card, edit_script, monkeypatch)
    assert len(recorder.requests) == 3
    first, second, third = [r["body"]["messages"] for r in recorder.requests]
    assert second[:len(first)] == first
    assert third[:len(second)] == second
    snapshots = []
    for r in recorder.requests:
        messages = r["body"]["messages"]
        facts = [(i, m) for i, m in enumerate(messages)
                 if str(m.get("content", "")).startswith("〔当前卡现状与影子〕")]
        assert len(facts) == 1
        index, message = facts[0]
        assert message["role"] == "system"
        assert all(index < i for i, m in enumerate(messages) if m.get("tool_calls"))
        snapshots.append(message)
    assert snapshots[0] == snapshots[1] == snapshots[2]
    assert "本回合开始时" in snapshots[0]["content"]
    assert "旧现状标记-alpha" in snapshots[0]["content"]
    assert "旧笔记标记-alpha" in snapshots[0]["content"]
    last = recorder.requests[-1]["body"]["messages"]
    calls = [tc["id"] for m in last for tc in (m.get("tool_calls") or [])]
    results = [m for m in last if m["role"] == "tool"]
    assert calls == [m["tool_call_id"] for m in results]
    assert "新现状标记-beta" in results[0]["content"]
    assert "新笔记标记-beta" in results[1]["content"]
    next_turn = await _run_turn(
        wid, card, lambda *_: sse(frame_text("已看到最新内容。"), frame_finish("stop")),
        monkeypatch)
    latest = next(m["content"] for m in next_turn.requests[0]["body"]["messages"]
                  if str(m.get("content", "")).startswith("〔当前卡现状与影子〕"))
    assert "新现状标记-beta" in latest and "新笔记标记-beta" in latest


@pytest.mark.parametrize("large", [False, True])
def test_continuation_keeps_existing_replacement_policy_for_other_facts(large):
    from types import SimpleNamespace

    from src.api.message_runner import _continuation_facts

    listing = {"role": "system", "content": "〔当前卡依赖关联〕\n旧说明"}
    if large:
        listing["content"] += "原文" * 3000
    updated = {"role": "system", "content": "〔当前卡依赖关联〕\n新说明"}
    state = SimpleNamespace(
        first_tail_facts={"relations": [listing]},
        sent_fact_updates={},
    )
    request = {"prior_messages": [listing], "refreshable_tail": {"relations": [updated]}}
    _continuation_facts(state, request)
    if not large:
        assert request["prior_messages"] == [listing]
        assert request["turn_tail"][0]["role"] == "system"
        assert request["turn_tail"][0]["content"].startswith("〔当轮材料更新〕")
        assert "新说明" in request["turn_tail"][0]["content"]
    else:
        assert request["prior_messages"] == []
        assert request["turn_tail"] == [updated]


def test_card_prefix_respects_render_profile_and_region_controls(sandbox):
    ctx = context_regions.RegionCtx(
        cur={"card_id": "card_test", "title": "测试卡"},
        cur_body={"status_block": "本卡自己的现状"},
        cur_meta={"auto_mode": True, "goal": "测试目标", "goal_rounds": 1},
        stable_card_prefix=True,
    )
    main = context_regions.compose_model_context(ctx, profile="main")
    ctx.cur_meta["goal_rounds"] = 2
    updated = context_regions.compose_model_context(ctx, profile="main")
    assert main["system_prompt"] == updated["system_prompt"]
    assert "测试目标" not in updated["system_prompt"]
    assert any("已跑轮次：2" in m["content"] for m in updated["turn_tail"])
    for profile in ("viewpoint", "draft"):
        request = context_regions.compose_model_context(ctx, profile=profile)
        assert "本卡自己的现状" in request["system_prompt"]
        assert "测试目标" in request["system_prompt"]
    ctx.controls = {"current_card": {"enabled": False}, "goal": {"enabled": False}}
    ctx._system_render_cache.clear()
    disabled = context_regions.compose_model_context(ctx, profile="main")
    assert disabled["card_fact_regions"] == []
    assert "本卡自己的现状" not in disabled["system_prompt"]


def test_review_stage_and_cabinet_changes_keep_first_hop_system_identical(sandbox):
    def request(stage, decision, *, stable):
        ctx = context_regions.RegionCtx(
            cur={"card_id": "card_root", "title": "项目根卡"},
            work_card_id="card_root",
            cur_body={"requirements": "已存档的需求正文"},
            cur_meta={"requirements_state": stage,
                      "requirements_draft": "不随请求发出的草稿" if stage == "in_review" else ""},
            role_cabinet={"roles": [{"role_id": "fn_001", "duty": "active",
                                    "recent": [{"decision": decision}]}]},
            stable_card_prefix=stable,
        )
        return context_regions.compose_model_context(ctx, profile="main", user_content="继续")

    approved = request("approved", "判词甲", stable=True)
    reviewing = request("in_review", "判词乙", stable=True)
    assert approved["system_prompt"] == reviewing["system_prompt"]
    assert "已存档的需求正文" in reviewing["system_prompt"]
    for view, decision in ((approved, "判词甲"), (reviewing, "判词乙")):
        facts = [m["content"] for m in view["turn_tail"]]
        assert sum(decision in msg for msg in facts) == 1
        assert not any("不随请求发出的草稿" in msg for msg in facts)
    after = "\n".join(m["content"] for m in reviewing["turn_tail"])
    assert after.splitlines().count("需求文档评审中") == 1
    assert "另有一份草稿在改/在评" not in after
    for view in (approved, request("vetoed", "判词乙", stable=True)):
        assert not any("需求文档评审中" in m["content"] for m in view["turn_tail"])
    legacy = request("in_review", "判词乙", stable=False)
    assert "（评审中）" in legacy["system_prompt"] and "判词乙" in legacy["system_prompt"]


def test_changed_dependency_stays_after_reusable_history(sandbox):
    history = [{"role": "assistant", "content": "此前核实的结果"}]

    def request(detail):
        ctx = context_regions.RegionCtx(
            cur={"card_id": "card_source", "title": "源卡"},
            stable_card_prefix=True,
            dep_relations_out=[{"target": "card_neighbor", "kind": "依赖", "detail": detail}],
        )
        return context_regions.compose_model_context(
            ctx, profile="main", user_content="继续", prior_messages=history)

    previous = request("旧接口约定")
    current = request("新接口约定")
    assert current["system_prompt"] == previous["system_prompt"]
    assert current["prior_messages"] == previous["prior_messages"] == history
    relation = next(m for m in current["turn_tail"] if "新接口约定" in m["content"])
    assert relation["role"] == "system"
    assert "card_neighbor" in relation["content"]
    assert "view=\"outline\"" in relation["content"] and "sync" in relation["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("seat", ["ds-v41-flash-eco-amr", "glm-53-flash", "kimi-k3"])
async def test_seats_outbound_shape_and_material(sandbox, monkeypatch, seat):
    """生产在用的三种线路，首跳和续跳都按宿主身份发当轮材料。"""
    w = await _mk_world(sandbox)
    from src.storage import model_override as _mo
    monkeypatch.setenv("KIMI_API_KEY", "stub-key-not-used")
    _mo.put_row(w["wid"], w["mid"], {"model": seat}, src="manual")
    script = TurnScript(fail_first=False)
    rec = await _run_turn(w["wid"], w["mid"], script, monkeypatch)
    assert len(rec.requests) == 2, f"{seat} 应出站首跳和工具续跳"
    body = rec.requests[0]["body"] or {}
    assert body.get("model"), "出站体没有 model 字段"
    assert isinstance(body.get("messages"), list) and body["messages"], "出站体没有 messages"
    # OpenAI 兼容 chat-completions 形状
    assert "stream" in body, "不是 chat-completions 形状（stream 字段缺失）"
    for r in rec.requests:
        messages = r["body"]["messages"]
        user_index = next(i for i, m in enumerate(messages) if m["role"] == "user")
        for mark in (LIST_MARK, CHILD_MARK):
            materials = [(i, m) for i, m in enumerate(messages)
                         if mark in str(m.get("content") or "")]
            assert len(materials) == 1
            index, material = materials[0]
            assert material["role"] == "system" and index > user_index


@pytest.mark.asyncio
async def test_explicit_qwen_cache_is_route_opt_in_on_http_wire(sandbox, monkeypatch):
    from src.api import model_service

    monkeypatch.setenv("ALIYUN_TOKEN_PLAN_API_KEY", "stub-key-not-used")
    monkeypatch.setenv("STEPFUN_PLAN_API_KEY", "stub-key-not-used")
    monkeypatch.setenv("ALIYUN_EXPLICIT_CACHE", "1")
    rec = OutboundRecorder(lambda *_: sse(frame_text("ok"), frame_finish("stop")))
    rec.install(monkeypatch)
    system = "可复用的材料\n" * 1000
    prior = [
        {"role": "user", "content": "查证"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "read1", "type": "function", "function": {"name": "read_card", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "read1", "content": "工具原文"},
    ]
    await model_service.call_main(system, "查证", model_name="qwen38-max")
    await model_service.call_main(system, "", model_name="qwen38-max", prior_messages=prior)
    await model_service.call_main(system, "查证", model_name="step-5-sf")
    monkeypatch.delenv("ALIYUN_EXPLICIT_CACHE")
    await model_service.call_main(system, "查证", model_name="qwen38-max")

    first, continued, step, off = [r["body"]["messages"] for r in rec.requests]
    marker = {"type": "ephemeral"}
    assert first[0]["content"] == continued[0]["content"] == [
        {"type": "text", "text": system, "cache_control": marker},
    ]
    assert first[-1]["content"][0]["cache_control"] == marker
    assert continued[-1] == {**prior[-1], "content": [
        {"type": "text", "text": "工具原文", "cache_control": marker},
    ]}
    assert continued[-2] == prior[-2] and prior[-1]["content"] == "工具原文"
    assert step == off == [{"role": "system", "content": system}, prior[0]]


@pytest.mark.asyncio
async def test_siwc_seat_outbound_is_responses_class(sandbox, monkeypatch):
    """SIWC 实际出站材料和会话亲和头在首跳、续跳及不同会话间的契约。"""
    from src.api import model_service, routes
    from src.model_gateway.llm_siwc import adapter as _siwc

    async def stub_token(self):
        return "stub-token-not-used"

    monkeypatch.setattr(_siwc._TokenStore, "access_token", stub_token)
    monkeypatch.setenv("SIWC_CACHE_SESSION", "1")
    w = await _mk_world(sandbox)
    from src.storage import model_override as _mo
    wid, card = w["wid"], w["mid"]
    _mo.put_row(wid, card, {"model": "gpt-62-sol-siwc"}, src="manual")

    def responses_frames(index, body):
        if index == 0:
            return sse(
                {"type": "response.output_item.added",
                 "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1",
                          "name": "read_card"}},
                {"type": "response.function_call_arguments.done", "item_id": "fc_1",
                 "arguments": '{"card_id":"","block":"现状"}'},
                {"type": "response.completed", "response": {"status": "completed"}},
            )
        return sse(
            {"type": "response.output_text.delta", "delta": "已核对。"},
            {"type": "response.completed", "response": {"status": "completed"}},
        )

    rec = OutboundRecorder(responses_frames)
    session_headers = []

    async def capture(client, request, **kwargs):
        session_headers.append(request.headers.get("session-id"))
        return await rec.send(client, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    await routes._run_message(wid, card, "检查现状", None, source_kind="human")
    assert len(rec.requests) == 2
    body = rec.requests[0]["body"] or {}
    assert isinstance(body.get("input"), list), "SIWC 出站应是 Responses 的 input 数组"
    assert body.get("store") is False and body.get("stream") is True
    joined = json.dumps(body.get("input"), ensure_ascii=False)
    assert joined.count(LIST_MARK) == 1, "SIWC 出站里清单份数≠1"
    assert joined.count(CHILD_MARK) == 1, "SIWC 出站里子卡份数≠1"
    assert any(m.get("type") == "function_call_output"
               for m in rec.requests[1]["body"]["input"])
    first_session, later_session = session_headers
    assert first_session and len(first_session) == 32 and first_session == later_session

    for session_id in ("another-session", card):
        await model_service.call_main("固定材料", "OK", model_name="gpt-62-sol-siwc",
                                      work_id=wid, card_id=card, session_id=session_id)
    assert session_headers[2] and session_headers[2] != first_session
    assert session_headers[3] == first_session
    monkeypatch.setenv("SIWC_CACHE_SESSION", "0")
    await model_service.call_main("固定材料", "OK", model_name="gpt-62-sol-siwc",
                                  work_id=wid, card_id=card, session_id=card)
    assert session_headers[4] is None


@pytest.mark.asyncio
async def test_same_turn_state_write_visible_next_hop(sandbox, monkeypatch):
    """同一回合里的一次真实写入 ⇒ **下一次**需要它的请求看得到新版本。"""
    w = await _mk_world(sandbox)
    wid = w["wid"]

    script = TurnScript(on_first_hop=lambda: _sync_new_child(wid, w["mid"]))
    rec = await _run_turn(wid, w["mid"], script, monkeypatch)

    first = rec.joined(0)
    last = rec.joined(len(rec.requests) - 1)
    assert NEW_CARD_TITLE not in first, "首跳不该看见回合之后才建的卡"
    assert NEW_CARD_TITLE in last, (
        "续跳必须看见本轮写入的新卡（当轮事实要刷新，不能停在回合开始那一份）")


@pytest.mark.asyncio
async def test_large_roster_updates_leave_previous_wire_prefix_intact(sandbox, monkeypatch):
    from src.storage import card_db

    monkeypatch.setenv("CONTEXT_SCOPE", "0")
    w = await _mk_world(sandbox)
    wid, mid = w["wid"], w["mid"]
    long_title = "同一大清单已有派工条目" * 5

    def seed(conn):
        for index in range(150):
            card_db.insert_card(conn, {
                "card_id": f"card_fixture_{index:03}", "work_id": wid,
                "title": long_title, "card_type": "worker", "parent": w["children"][0],
            }, {})

    card_db.write_sync(wid, seed)

    def edit_new_row(parent, title):
        card_db.write_sync(wid, lambda conn: conn.execute(
            "UPDATE cards SET parent=?, title=? WHERE card_id=?", (parent, title, NEW_CARD_ID)))

    moved_title = "本轮新卡已改名"

    def script(index, _body):
        if index == 0:
            _sync_new_child(wid, w["children"][0])
        elif index == 1:
            edit_new_row(w["children"][1], moved_title)
        elif index == 3:
            edit_new_row(w["root"], moved_title)
        if index < 4:
            return sse(frame_tool(f"read_list_{index}", "read_card", {"block": "现状"}),
                       frame_finish())
        return sse(frame_text("核对完毕。"), frame_finish("stop"))

    rec = await _run_turn(wid, mid, script, monkeypatch)
    requests = [r["body"]["messages"] for r in rec.requests]
    first_list = next(msg["content"] for msg in requests[0] if msg.get("content", "").startswith(LIST_MARK))
    assert len(first_list.encode("utf-8")) > 16_384
    assert len(requests) == 5
    for prev, later in zip(requests, requests[1:]):
        assert later[:len(prev)] == prev
    deltas = [msg["content"] for msg in requests[-1]
              if msg.get("content", "").startswith("〔卡片清单变更〕")]
    assert len(deltas) == 3
    assert f"新增：{NEW_CARD_ID} · {NEW_CARD_TITLE}" in deltas[0]
    assert f"更新：{NEW_CARD_ID} · {moved_title}（父：{w['children'][1]}）" in deltas[1]
    assert f"移出：{NEW_CARD_ID}" in deltas[2]
    assert all(len(delta.encode("utf-8")) < 512 and long_title not in delta for delta in deltas)
    assert all(sum(m.get("content", "").startswith(LIST_MARK) for m in req) == 1 for req in requests)

    next_turn = await _run_turn(wid, mid, lambda *_: sse(frame_text("核对完毕。"), frame_finish("stop")),
                                monkeypatch)
    assert moved_title not in next_turn.joined(0)
    assert "〔卡片清单变更〕" not in next_turn.joined(0)


@pytest.mark.asyncio
async def test_condense_publication_applies_on_next_turn(sandbox, monkeypatch):
    from src.storage import memory_store, session_store

    monkeypatch.setenv("CONDENSE_ENABLED", "1")
    w = await _mk_world(sandbox)
    wid, cid = w["wid"], w["mid"]
    original = "〔等待凝练的原始历史〕"
    old = "〔开场读取的记忆〕"
    updated = "〔并行发布的新记忆〕"
    await session_store.append_message(wid, cid, "user", original)

    def data(mark, text):
        return {"card_id": cid, "mark": mark, "entries": [{
            "anchor": {"sessionId": cid, "seq": 0}, "gist": text,
            "level": 1, "role": "gist", "upper": [], "lower": [],
            "coveredSeqs": [0], "status": "ongoing", "kind": "fact",
        }]}

    await memory_store.save_memory(wid, cid, data(0, old))

    def publish():
        memory_store._publish_memory(wid, cid, data(1, updated))

    rec = await _run_turn(wid, cid, TurnScript(on_first_hop=publish), monkeypatch)
    assert len(rec.requests) == 2
    before, continued = [request["body"]["messages"] for request in rec.requests]
    assert continued[:len(before)] == before
    assert old in rec.joined(1) and original in rec.joined(1)
    assert updated not in rec.joined(1)
    assert memory_store.read_snapshot(wid, cid)["state"]["mark"] == 1

    next_turn = await _run_turn(wid, cid, TurnScript(), monkeypatch)
    first = next_turn.joined(0)
    assert updated in first and old not in first
    assert original not in first


@pytest.mark.asyncio
async def test_same_turn_existing_child_status_visible_next_hop(sandbox,
                                                                monkeypatch):
    """已有子卡的变化在续跳出现，原快照继续占原来的位置。"""
    monkeypatch.setenv("CONTEXT_SCOPE", "0")
    w = await _mk_world(sandbox)
    wid = w["wid"]
    child = w["children"][0]
    marker = "〔本轮改了子卡现状〕"

    def _write():
        _sync_update_child(wid, child, marker)

    script = TurnScript(on_first_hop=_write)
    rec = await _run_turn(wid, w["mid"], script, monkeypatch)
    first, last = [req["body"]["messages"] for req in rec.requests]
    assert last[:len(first)] == first
    updates = [m["content"] for m in last if "〔直接子卡变更〕" in m.get("content", "")]
    assert len(updates) == 1 and marker in updates[0] and child in updates[0]
    assert "使命：" not in updates[0]
    next_turn = await _run_turn(wid, w["mid"], TurnScript(), monkeypatch)
    initial = next_turn.requests[0]["body"]["messages"]
    fresh_snapshot = next(m["content"] for m in initial if m.get("content", "").startswith(CHILD_MARK))
    assert marker in fresh_snapshot
    assert all("〔直接子卡变更〕" not in m.get("content", "") for m in initial)


@pytest.mark.asyncio
async def test_unchanged_child_update_reuses_outbound_prefix(sandbox, monkeypatch):
    from src.api import card_tools
    from src.storage import card_db

    monkeypatch.setenv("CONTEXT_SCOPE", "0")
    w = await _mk_world(sandbox)
    marker = "〔更新后的子卡现状〕"
    large = "〔其他子卡长现状〕" + "规格。" * 21000
    _sync_update_child(w["wid"], w["children"][1], large)
    minute = 0
    monkeypatch.setattr(card_tools, "_activity_ago", lambda _: f"测试时钟过去了{minute}分钟")

    def script(index, body):
        nonlocal minute
        minute += 1
        if index == 1:
            _sync_update_child(w["wid"], w["children"][0], marker)
        if index == 3:
            def reparent(conn):
                conn.execute("UPDATE cards SET parent=? WHERE card_id=?",
                             (w["root"], w["children"][0]))

            card_db.write_sync(w["wid"], reparent)
        if index < 4:
            return sse(frame_tool(f"read_{index}", "read_card", {"block": "现状"}),
                       frame_finish("tool_calls"))
        return sse(frame_text("核对完毕"), frame_finish("stop"))

    rec = await _run_turn(w["wid"], w["mid"], script, monkeypatch)
    assert len(rec.requests) == 5
    first, clock_only, with_change, unchanged, after_move = [req["body"]["messages"] for req in rec.requests]
    snapshot = next(m for m in first if m.get("content", "").startswith(CHILD_MARK))
    assert len(snapshot["content"].encode("utf-8")) > 180_000
    assert "测试时钟" not in snapshot["content"]
    assert clock_only[:len(first)] == first
    assert with_change[:len(clock_only)] == clock_only
    assert unchanged[:len(with_change)] == with_change
    assert not any("〔直接子卡变更〕" in m.get("content", "") for m in clock_only)
    updates = [msg for msg in unchanged if marker in msg.get("content", "")]
    assert len(updates) == 1 and updates[0]["role"] == "system"
    assert "〔直接子卡变更〕" in updates[0]["content"]
    assert len(updates[0]["content"].encode("utf-8")) < 512
    assert "〔其他子卡长现状〕" not in updates[0]["content"]
    assert with_change.index(updates[0]) > max(i for i, msg in enumerate(with_change) if msg["role"] == "tool")
    assert all(marker not in msg.get("content", "") for msg in after_move)


@pytest.mark.asyncio
async def test_same_turn_bound_object_status_visible_next_hop(sandbox,
                                                             monkeypatch):
    """对象卡正文独立读最新版本，权限收回后退出发送材料。"""
    from src.storage import card_db

    monkeypatch.setenv("CONTEXT_SCOPE", "1")
    w = await _mk_world(sandbox)
    wid = w["wid"]
    obj = w["target"]
    marker = "〔本轮改了对象卡现状〕"
    old = "〔对象卡最初现状〕"
    _sync_update_child(wid, obj, old)

    def script(index, _body):
        if index == 0:
            _sync_update_child(wid, obj, marker)
        if index == 1:
            card_db.write_sync(wid, lambda conn: conn.execute(
                "UPDATE cards SET parent=? WHERE card_id=?", (w["root"], obj)))
        if index < 2:
            return sse(frame_tool(f"read_object_{index}", "read_card", {"block": "现状"}),
                       frame_finish())
        return sse(frame_text("核对完毕。"), frame_finish("stop"))

    rec = await _run_turn(wid, w["mid"], script, monkeypatch,
                           task_binding={"kind": "card", "card_id": obj})
    object_body = [[m["content"] for m in r["body"]["messages"]
                    if m.get("content", "").startswith("〔对象卡正文〕")] for r in rec.requests]
    assert [len(b) for b in object_body] == [1, 1, 0]
    assert old in object_body[0][0] and marker not in object_body[0][0]
    assert marker in object_body[1][0] and old not in object_body[1][0]
    assert marker not in rec.joined(2) and old not in rec.joined(2)


@pytest.mark.asyncio
async def test_turn_material_not_persisted_into_history(sandbox, monkeypatch):
    """当轮材料（清单/子卡现状）**不该进会话历史/缓存板**——进了就每轮重发。

    生产样本实测：历史段里带着**旧轮**的当轮材料（副本的 context_board 与
    session_blocks 都能查到〔卡片清单〕行）⇒ A→B 总字节几乎不变（材料只是
    从 system 挪进了历史），真正省下的只有可缓存前缀。
    """
    from src.storage import context_board as _cb
    from src.storage import session_facade as _sf

    w = await _mk_world(sandbox)
    script = TurnScript(fail_first=False)
    rec = await _run_turn(w["wid"], w["mid"], script, monkeypatch)
    # 本轮出站：材料各一份（当轮）
    assert rec.count_mark(0, LIST_MARK) == 1
    assert rec.count_mark(0, CHILD_MARK) == 1
    # 会话历史里不该有当轮材料
    hist = str(await _sf.read(w["wid"], w["mid"]) or "")
    assert LIST_MARK not in hist, "当轮材料落进了会话历史（每轮重发）"
    # 缓存板里也不该有
    rows = _cb.read_board(w["wid"], w["mid"]) or []
    blob = json.dumps(rows, ensure_ascii=False, default=str)
    assert LIST_MARK not in blob, "当轮材料落进了缓存板（每轮重发）"


@pytest.mark.asyncio
async def test_three_groups_readings(sandbox, monkeypatch):
    """三组读数：第一批完成／仅移位／按任务缩量（同一棵树、同一入口）。"""
    from src.api import context_regions

    w = await _mk_world(sandbox)
    wid = w["wid"]

    async def _run_group(delivery: str, scope_on: bool,
                         binding_kind: Optional[str] = None) -> dict[str, Any]:
        """跑一组：同一棵树、同一入口，只换槽位与范围档。

        ``binding_kind``＝本轮**可信任务绑定**的形态（``jurisdiction`` 管辖
        范围／``card`` 对象卡）。没有绑定（None）⇒ 范围判不出来 ⇒ 完整材料
        （返工①的对照组）。
        """
        monkeypatch.setenv("CONTEXT_SCOPE", "1" if scope_on else "0")
        g = await _mk_world(sandbox)
        binding = ({"kind": binding_kind, "card_id": g["mid"]}
                   if binding_kind else None)
        patched = []
        for spec in context_regions.REGION_TABLE:
            if spec.get("key") in ("card_list", "child_status"):
                patched.append((spec, spec.get("delivery"), spec.get("render")))
                spec["delivery"] = delivery
                if delivery == "system":
                    orig = spec["render"]

                    def _as_system(ctx, _orig=orig):
                        out = _orig(ctx)
                        if isinstance(out, list):
                            if not out:
                                return ""
                            c = str((out[0] or {}).get("content") or "")
                            parts = c.split("\n", 1)
                            return parts[1] if len(parts) > 1 else ""
                        return out

                    spec["render"] = _as_system
        try:
            script = TurnScript(fail_first=False)
            rec = await _run_turn(g["wid"], g["mid"], script, monkeypatch,
                                   task_binding=binding)
        finally:
            for spec, old_delivery, old_render in patched:
                spec["delivery"] = old_delivery
                spec["render"] = old_render
        system = rec.system_text(0)
        per_request = []
        for r in rec.requests:
            joined = rec.joined(r["index"])
            per_request.append({
                "index": r["index"],
                "bytes": r["bytes"],
                "system_bytes": len(rec.system_text(r["index"]).encode("utf-8")),
                "list_bytes": seg_bytes(joined, LIST_MARK, "## 卡片清单"),
                "child_bytes": seg_bytes(joined, CHILD_MARK, "## 直接子卡"),
                "dep_bytes": seg_bytes(joined, DEP_MARK, "## 依赖关联"),
                "list_count": joined.count(LIST_MARK),
                "child_count": joined.count(CHILD_MARK),
            })
        return {
            "requests": len(rec.requests),
            "total_bytes": sum(r["bytes"] for r in rec.requests),
            "first_bytes": rec.requests[0]["bytes"],
            "system_bytes": len(system.encode("utf-8")),
            # 移位前 system 里没有来源标记 ⇒ 按区头判在不在
            "list_header_in_system": system.count("## 卡片清单"),
            "child_header_in_system": system.count("## 直接子卡"),
            "list_mark_in_system": system.count(LIST_MARK),
            "child_mark_in_system": system.count(CHILD_MARK),
            "list_in_tail": rec.count_mark(0, LIST_MARK),
            "child_in_tail": rec.count_mark(0, CHILD_MARK),
            "per_request": per_request,
        }

    # 本轮的可信任务绑定（**知道任务的人给的**）：管辖范围＝管理卡自己的子树
    a = await _run_group("system", False, "jurisdiction")  # 第一批完成（清单/子卡还在 system）
    b = await _run_group("tail", False, "jurisdiction")    # 仅移位（清单/子卡走当轮，未缩量）
    c = await _run_group("tail", True, "jurisdiction")     # 按任务缩量（移位＋缩量）
    u = await _run_group("tail", True, None)               # **无绑定** ⇒ 完整材料（返工①）

    # A：清单/子卡在 system（无来源标记）；B/C：在 tail（system 里没有）
    assert a["list_header_in_system"] == 1 and a["child_header_in_system"] == 1
    assert b["list_header_in_system"] == 0 and b["child_header_in_system"] == 0
    assert c["list_header_in_system"] == 0 and c["child_header_in_system"] == 0
    assert b["list_in_tail"] == 1 and c["list_in_tail"] == 1
    assert b["child_in_tail"] == 1 and c["child_in_tail"] == 1
    # 缩量 ⇒ 出站更小
    assert c["total_bytes"] <= b["total_bytes"], "缩量后不该变大"
    # **无绑定 ⇒ 完整材料**（与 B 组同量：没有可信绑定就不缩量）
    assert u["total_bytes"] == b["total_bytes"], (
        f"无绑定必须走完整材料：{u['total_bytes']}B vs B {b['total_bytes']}B")
    evidence = {"group_a_batch1_only": a, "group_b_tail_only": b,
                "group_c_tail_and_narrowed": c,
                "group_c_unbound_full_material": u}
    out_dir = os.environ.get("BATCH2_EVIDENCE_DIR")
    if out_dir:
        out = Path(out_dir) / "batch2_groups.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                       encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))


@pytest.mark.asyncio
async def test_prefix_divergence_moves_later(sandbox, monkeypatch):
    """前缀分歧：**按适配器实际发出的请求正文**比（不是装配文本拼接）。

    口径（任务书 §五.2）：两次**可比请求**＝同一路由、同一任务，**只改一项子卡
    状态**；比较对象＝**适配器实际交付的请求正文**（出站抓取器抓到的字节，
    消息顺序＝适配器 wire 顺序）。移位前那项状态在 system（分歧早），移位后
    在 tail（分歧后移，且 system 段逐字相同）。
    """
    from src.storage import card_store

    async def _first_outbound(delivery: str, changed: bool) -> str:
        """跑一轮真实回合，抓**首跳**的实际出站正文。"""
        monkeypatch.setenv("CONTEXT_SCOPE", "0")   # 两档都用完整材料：只比移位
        g = await _mk_world(sandbox)
        wid, mid = g["wid"], g["mid"]
        if changed:
            # 只改**这一项**子卡状态（别的材料不动）
            await card_store.update_card(
                wid, g["children"][0],
                {"status_block": "甲的现状。〔本轮改了状态〕" + "细节。" * 400},
                "改一项状态")
        patched = []
        for spec in context_regions.REGION_TABLE:
            if spec.get("key") in ("card_list", "child_status"):
                patched.append((spec, spec.get("delivery"), spec.get("render")))
                spec["delivery"] = delivery
                if delivery == "system":
                    orig = spec["render"]

                    def _as_system(ctx, _orig=orig):
                        out = _orig(ctx)
                        if isinstance(out, list):
                            if not out:
                                return ""
                            c = str((out[0] or {}).get("content") or "")
                            parts = c.split("\n", 1)
                            return parts[1] if len(parts) > 1 else ""
                        return out

                    spec["render"] = _as_system
        try:
            script = TurnScript(fail_first=False)
            rec = await _run_turn(wid, mid, script, monkeypatch)
        finally:
            for spec, old_delivery, old_render in patched:
                spec["delivery"] = old_delivery
                spec["render"] = old_render
        assert rec.requests, "没有出站记录"
        return rec.requests[0]["raw"].decode("utf-8", "replace")

    def _compare(raw_a: str, raw_b: str) -> dict[str, Any]:
        n = min(len(raw_a), len(raw_b))
        i = 0
        while i < n and raw_a[i] == raw_b[i]:
            i += 1
        return {
            "common_prefix_bytes": len(raw_a[:i].encode("utf-8")),
            "total_bytes": len(raw_a.encode("utf-8")),
            "divergence_ratio": round(
                len(raw_a[:i].encode("utf-8")) / max(1, len(raw_a.encode("utf-8"))), 4),
            "divergence_context": raw_a[max(0, i - 70):i + 130],
        }

    # 移位前（清单/子卡在 system）
    a = _compare(await _first_outbound("system", False),
                 await _first_outbound("system", True))
    # 移位后（清单/子卡在 tail）
    b = _compare(await _first_outbound("tail", False),
                 await _first_outbound("tail", True))
    assert b["common_prefix_bytes"] > a["common_prefix_bytes"], (
        f"移位后分歧必须后移：移位前 {a['common_prefix_bytes']}B "
        f"→ 移位后 {b['common_prefix_bytes']}B")
    out_dir = os.environ.get("BATCH2_EVIDENCE_DIR")
    if out_dir:
        out = Path(out_dir) / "batch2_divergence.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"before_shift": a, "after_shift": b},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"before_shift": a, "after_shift": b},
                     ensure_ascii=False, indent=2))
