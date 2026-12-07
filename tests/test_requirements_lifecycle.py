# -*- coding: utf-8 -*-
"""需求文档生命周期：草稿 → 评审 → 正稿。派工独立按权限执行。

[2026-10-28 用户令 · 第一手]
- 「worker 卡，不需要走评审；只有子卡的需求文档需要评审」
- 「需求文档可以分成草稿和正稿两版，草稿随便改，不对外暴露，正稿必须经过评审」
- 流程：使命 → 写草稿 → 评审 → 正稿 → 按正稿执行 → 冲突改草稿 → 再评审

钉住：
T1 草稿只有本卡看得到（不进 read_card / 不进别的卡上下文），正稿才是公共读
T2 未定稿的有权子卡也能建卡和派工
T3 评审对象是草稿：没有草稿 ⇒ 拒绝开评审
T4 全员通过 ⇒ 草稿转正稿、草稿清空、状态 approved
T5 草稿转正保持原有派工工具面
T6 worker 卡不在这条流程里（没有需求文档、不评审）
"""
from __future__ import annotations

import pytest

from src.api import card_tools, function_room, review_runner
from src.storage import card_store, function_store, review_store, work_store

DISPATCH_TOOLS = {"create_card", "create_worker_card"}


def _use_repo_catalog(monkeypatch) -> None:
    monkeypatch.setenv(function_room.ENV_CATALOG_PATH,
                       str(function_room._DEFAULT_PATH))
    function_room.reset_cache()


async def _seed(monkeypatch):
    _use_repo_catalog(monkeypatch)
    w = await work_store.create_work("需求生命周期")
    wid = w["work_id"]
    root = work_store.work_card_id_of(wid)
    await function_room.seed_work(wid)
    sub = (await card_store.create_card(wid, "子卡", "模型生成",
                                        parent=root))["meta"]["card_id"]
    return wid, root, sub


def _face(wid, cid):
    cards = card_tools._collect_card_meta(wid)
    return {str(t.get("name")) for t in
            card_tools.build_tool_schemas(card_id=cid, work_id=wid, cards=cards)}


# ---------------------------------------------------------------- T2 / T5

@pytest.mark.asyncio
async def test_dispatch_tools_available_without_approved_requirements(sandbox, monkeypatch):
    wid, root, sub = await _seed(monkeypatch)
    names = _face(wid, sub)
    assert DISPATCH_TOOLS <= names
    assert "report_up" in names and "sync" in names and "direct" in names
    result = await card_tools.execute_tool(
        wid, sub, "create_card", {"title": "实施子卡", "mission": "核对页面导出功能和验收坐标"},
        card_tools._collect_card_meta(wid), perm_gate=True)
    assert result["ok"], result


# ---------------------------------------------------------------- T1

@pytest.mark.asyncio
async def test_draft_is_private_and_does_not_touch_approved(sandbox, monkeypatch):
    wid, root, sub = await _seed(monkeypatch)
    await card_store.update_card(wid, sub, {"requirements": "正稿：R1 导出"}, "预置正稿")
    await card_store.update_card(wid, sub, {"requirements_state": "approved"}, "预置状态")

    cards = card_tools._collect_card_meta(wid)
    r = await card_tools.execute_tool(
        wid, sub, "edit_requirements",
        {"old_string": "正稿：R1 导出", "new_string": "正稿：R1 导出（改）"}, cards)
    assert r.get("ok") is True, r

    meta = card_store._meta_of(wid, sub)
    body = (await card_store.read_card(wid, sub))["body"]
    assert str(meta.get("requirements_draft") or "").strip() == "正稿：R1 导出（改）"
    assert str(body.get("requirements") or "").strip() == "正稿：R1 导出", "正稿不该被草稿改动带跑"

    # 别的卡读它：只有正稿，看不到草稿（父卡读子卡＝关系线内允许读）
    cards = card_tools._collect_card_meta(wid)
    out = await card_tools.execute_tool(wid, root, "read_card",
                                        {"card_id": sub}, cards)
    body = out["data"]
    assert "R1 导出（改）" not in str(body), "草稿不该进别人的读卡结果"
    assert "正稿：R1 导出" in str(body.get("需求文档") or "")


# ---------------------------------------------------------------- T3

@pytest.mark.asyncio
async def test_review_requires_draft(sandbox, monkeypatch):
    wid, root, sub = await _seed(monkeypatch)
    cards = card_tools._collect_card_meta(wid)
    # [2026-10-28 用户令] 评审只能由**该卡自己**发起
    r = await card_tools.execute_tool(
        wid, sub, "open_review",
        {"focus": "需求", "brief": "评审需求"}, cards)
    assert r.get("ok") is False, r
    assert "草稿" in r["error"]["message"], r


@pytest.mark.asyncio
async def test_only_the_card_itself_can_open_review(sandbox, monkeypatch):
    """[2026-10-28 用户令「必须经过子卡发起评审」]

    草稿谁都能写（自己／父卡／根卡），但开评审只能这张卡自己：
    代开等于替它答应。父卡写了草稿 ⇒ 用 direct 通知它来开。
    """
    wid, root, sub = await _seed(monkeypatch)
    cards = card_tools._collect_card_meta(wid)
    await card_tools.execute_tool(
        wid, sub, "edit_requirements",
        {"old_string": "", "new_string": "R1 草稿"}, cards)
    # 根卡代开 → 拒
    cards = card_tools._collect_card_meta(wid)
    r = await card_tools.execute_tool(
        wid, root, "open_review",
        {"card_id": sub, "focus": "需求", "brief": "根卡代开"}, cards)
    assert r.get("ok") is False, r
    assert r["error"]["code"] == "denied", r
    assert card_store._meta_of(wid, sub).get("requirements_state") == "draft"
    # 本卡自己开 → 通过
    cards = card_tools._collect_card_meta(wid)
    r2 = await card_tools.execute_tool(
        wid, sub, "open_review",
        {"focus": "需求", "brief": "本卡自己开"}, cards)
    assert r2.get("ok") is not False, r2
    assert card_store._meta_of(wid, sub).get("requirements_state") == "in_review"


# ---------------------------------------------------------------- T4 / T5

@pytest.mark.asyncio
async def test_all_approved_promotes_draft_to_final(sandbox, monkeypatch):
    wid, root, sub = await _seed(monkeypatch)
    cards = card_tools._collect_card_meta(wid)
    await card_tools.execute_tool(
        wid, sub, "edit_requirements",
        {"old_string": "", "new_string": "R1 支持导出（判据：pytest 全绿）"}, cards)
    assert card_store._meta_of(wid, sub).get("requirements_state") == "draft"

    # 开需求评审（对象＝草稿）
    cards = card_tools._collect_card_meta(wid)
    opened = await card_tools.execute_tool(
        wid, sub, "open_review",
        {"focus": "需求", "brief": "评审需求草稿"}, cards)
    assert opened.get("ok") is not False, opened
    assert card_store._meta_of(wid, sub).get("requirements_state") == "in_review"
    tools_before = _face(wid, sub)
    assert DISPATCH_TOOLS <= tools_before

    rid = await review_store.ensure_review_card(wid, sub, "子卡")

    # [两轮评审 2026-11-14] 第一轮对齐批＝总裁（根卡）一席：
    # 它过了才开第二轮三席批。
    cards = card_tools._collect_card_meta(wid)
    r = await card_tools.execute_tool(
        wid, root, "approve", {"review_card_id": rid}, cards)
    assert r.get("ok") is not False, r
    await review_runner._run_step(wid, rid)

    members = await review_store.members_of(wid, rid)
    assert members, "评审要有在职职能成员"

    # 全员逐个 approve——全员通过只是「可以写正稿了」（事件 need_promote），
    # [2026-10-29 用户口径] 收口＝子卡自己调 promote_draft 写完正稿。
    for i, m in enumerate(members):
        cards = card_tools._collect_card_meta(wid)
        r = await card_tools.execute_tool(wid, m, "approve",
                                          {"review_card_id": rid}, cards)
        assert r.get("ok") is not False, (i, m, r)
    assert card_store._meta_of(wid, sub).get("requirements_state") == "in_review"

    cards = card_tools._collect_card_meta(wid)
    promoted = await card_tools.execute_tool(
        wid, sub, "promote_draft", {"card_id": sub}, cards)
    assert promoted.get("ok") is not False, promoted

    meta = card_store._meta_of(wid, sub)
    body = (await card_store.read_card(wid, sub))["body"]
    assert meta.get("requirements_state") == "approved", meta.get("requirements_state")
    assert "R1 支持导出" in str(body.get("requirements") or ""), "草稿要转成正稿"
    assert not str(meta.get("requirements_draft") or "").strip(), "转正后草稿要清空"

    assert _face(wid, sub) == tools_before


# ---------------------------------------------------------------- T7
# [死后重放 2026-11-07 · card_061←rv_3ee3fe5776 实案] 转正完成后评审场还在
# 无限重放「请调 promote_draft」：每次调只吃「草稿为空」，每次交回又把
# promote_asked 清零 ⇒ 永动。两道防线：分类器「草稿已空」判停；promote_draft
# 幂等收口（草稿空∧正稿在∧全员过 ⇒ 修齐状态位＋关批次＋如实回「已是正稿」）。

@pytest.mark.asyncio
async def test_classify_stops_when_draft_empty(sandbox, monkeypatch):
    from src.api import review_runner
    st = {"batch": "b1", "type": "requirements", "promote_asked": False,
          "dispatch_fails": 0, "wake_nudges": 0, "seats": {}, "responded_seq": 0,
          "asked_seq": 0}
    st_now = {"all_passed": True, "members": ["m1"],
              "votes": {"m1": {"verdict": "approve", "draft_ver": 1}},
              "stale": [], "pending": []}
    # 草稿还在 ⇒ 照常派「请调」
    nxt, why = review_runner._classify(
        st, st_now, {"m1"}, promoted=False, tail_seq=5, has_draft=True)
    assert nxt == ("dispatch", "promote"), (nxt, why)
    # 草稿已空（未转正口径）⇒ 判停，不再派/不再唤醒
    nxt2, why2 = review_runner._classify(
        st, st_now, {"m1"}, promoted=False, tail_seq=5, has_draft=False)
    assert nxt2 is None and why2 == "draft_empty", (nxt2, why2)
    # promote_asked 已挂也一样停（不补唤醒）
    st2 = dict(st, promote_asked=True, promote_asked_seq=1)
    nxt3, why3 = review_runner._classify(
        st2, st_now, {"m1"}, promoted=False, tail_seq=5, has_draft=False)
    assert nxt3 is None and why3 == "draft_empty", (nxt3, why3)


@pytest.mark.asyncio
async def test_promote_draft_idempotent_close(sandbox, monkeypatch):
    """转正成功后再调 promote_draft：幂等收口（已是正稿）而不是「草稿为空」。"""
    wid, root, sub = await _seed(monkeypatch)
    cards = card_tools._collect_card_meta(wid)
    await card_tools.execute_tool(
        wid, sub, "edit_requirements",
        {"old_string": "", "new_string": "R1 支持导出（判据：pytest 全绿）"}, cards)
    cards = card_tools._collect_card_meta(wid)
    opened = await card_tools.execute_tool(
        wid, sub, "open_review",
        {"focus": "需求", "brief": "评审需求草稿"}, cards)
    assert opened.get("ok") is not False, opened
    rid = await review_store.ensure_review_card(wid, sub, "子卡")
    # [两轮评审 2026-11-14] 先过对齐批（总裁＝根卡一席）
    cards = card_tools._collect_card_meta(wid)
    r = await card_tools.execute_tool(
        wid, root, "approve", {"review_card_id": rid}, cards)
    assert r.get("ok") is not False, r
    await review_runner._run_step(wid, rid)
    members = await review_store.members_of(wid, rid)
    for m in members:
        cards = card_tools._collect_card_meta(wid)
        r = await card_tools.execute_tool(wid, m, "approve",
                                          {"review_card_id": rid}, cards)
        assert r.get("ok") is not False, (m, r)
    cards = card_tools._collect_card_meta(wid)
    first = await card_tools.execute_tool(
        wid, sub, "promote_draft", {"card_id": sub}, cards)
    assert first.get("ok") is not False, first

    # 撕裂重演：正稿已在、草稿已空、state 被写回 in_review（事故恢复会产生这种行）
    await card_store.update_card(wid, sub,
                                 {"requirements_state": "in_review"}, "模拟撕裂")
    cards = card_tools._collect_card_meta(wid)
    again = await card_tools.execute_tool(
        wid, sub, "promote_draft", {"card_id": sub}, cards)
    assert again.get("ok") is not False, again
    assert ((again.get("data") or {}).get("data") or {}).get(
        "already_promoted") is True, again
    meta = card_store._meta_of(wid, sub)
    assert meta.get("requirements_state") == "approved", \
        "幂等收口要把撕裂的 state 修回 approved"


# ---------------------------------------------------------------- T6

@pytest.mark.asyncio
async def test_worker_card_not_in_lifecycle(sandbox, monkeypatch):
    wid, root, sub = await _seed(monkeypatch)
    worker = (await card_store.create_card(wid, "worker 卡", "模型生成", parent=root,
                                          card_type="worker"))["meta"]["card_id"]
    names = _face(wid, worker)
    assert "edit_requirements" not in names, "worker 卡没有需求文档"
    # worker 卡本来就没有派工三件（无子树），这里只钉"它不受需求评审限制"
    assert card_store._meta_of(wid, worker).get("requirements_state") in (None, "")
