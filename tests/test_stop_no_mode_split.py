# -*- coding: utf-8 -*-
"""停止通过执行开关生效，保留目标记录。"""
from __future__ import annotations

import asyncio

from src.api import control
from src.goal import service as goal_service
from src.goal.types import CreateGoalRequest
from src.storage import card_store


async def _mk(wid: str, title: str, parent: str) -> str:
    r = await card_store.create_card(wid, title=title, parent=parent,
                                     source="用户直接创建")
    assert "error" not in r, r
    return r["meta"]["card_id"]


async def test_stop_preserves_goal_of_manual_card(work):
    """手动卡停止后保留目标。"""
    wid, root = work["work_id"], work["work_card_id"]
    cid = await _mk(wid, "手动卡", root)

    gs = goal_service.get_service()
    await gs.create(wid, cid, CreateGoalRequest(objective="测试目标：停得下来"))

    # 明确切成手动（建卡继承可能是 0，显式写一次保证前提）
    await card_store.update_card(wid, cid, {"auto_mode": 0}, "切手动")
    assert card_store._meta_of(wid, cid)["auto_mode"] == 0

    g = await gs.get(wid, cid)
    assert g is not None and g.phase == "active", "本用例前提：目标处于 active"

    res = await control.stop_auto(wid, cid)

    assert res["paused"] == []
    assert await gs.get(wid, cid) == g


async def test_stop_disables_auto_without_replaying_goal(work, monkeypatch):
    """停止关闭自动模式，整个请求不读取目标事件。"""
    wid, root = work["work_id"], work["work_card_id"]
    cid = await _mk(wid, "自动卡", root)

    gs = goal_service.get_service()
    await gs.create(wid, cid, CreateGoalRequest(objective="自动卡目标"))
    await card_store.update_card(wid, cid, {"auto_mode": 1}, "开自动")

    from src.api.routes import post_work_stop
    from src.goal import driver
    from src.storage import event_log

    before = await gs.get(wid, cid)
    state = driver.state_of(wid, cid)
    state.attempt = driver.RoundAttempt(
        goal_id=before.id, revision=before.revision, round=1, content="", phase="admitted"
    )
    tasks_before = asyncio.all_tasks()

    def unexpected_replay(*args, **kwargs):
        raise AssertionError("手动停止读了历史")

    with monkeypatch.context() as patch:
        patch.setattr(event_log, "read", unexpected_replay)
        patch.setattr(control, "_rebuild_halted", unexpected_replay)
        res = await post_work_stop(wid, cid)
        driver.notify_idle(wid, cid, "aborted")
        await driver.drive(wid, cid)
        assert state.attempt is None
        assert not any(task.get_coro().__name__ in ("_pause_cancelled", "disarm")
                       for task in asyncio.all_tasks() - tasks_before)
    assert cid in res["paused"]
    assert card_store._meta_of(wid, cid)["auto_mode"] == 0
    assert await gs.get(wid, cid) == before


async def test_stop_without_goal_is_noop(work):
    """没有目标的卡：停止不制造目标、不报错、返回形状不变。"""
    wid, root = work["work_id"], work["work_card_id"]
    cid = await _mk(wid, "无目标卡", root)

    res = await control.stop_auto(wid, cid)
    assert res == {"paused": [], "lock_released": res["lock_released"]}
    g = await goal_service.get_service().get(wid, cid)
    assert g is None or g.phase != "active"
