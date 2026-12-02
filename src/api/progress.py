# -*- coding: utf-8 -*-
"""调用进度跟踪（实时反馈用，纯展示层）。

单进程 uvicorn 内存态：key=(work_id, card_id)。
只上报状态，不拦截、不限制、不进任何模型输入——不是闸。
"""
from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple

_store: Dict[Tuple[str, str], Dict[str, Any]] = {}

# 终止态：进程侧已收尾（红线的「活跃判定加固」要区分「还在跑」与「早就跑完了」）
_TERMINAL_STAGES = frozenset({"done", "error", "idle"})
_VISIBLE_PHASES = {
    "assembling": "装配上下文",
    "model_queued": "等待模型席位",
    "model_sending": "连接并发送模型请求",
    "model_wait": "已发送，等待模型首帧",
    "model_streaming": "正在接收模型输出",
    "tool_running": "执行工具",
    "external_queued": "等待外部执行体",
    "external_running": "外部执行体在途",
}


def set_stage(work_id: str, card_id: str, stage: str, detail: str = "") -> None:
    key = (work_id, card_id)
    prev = _store.get(key)
    was_active = bool(prev and prev.get("active"))
    active = stage not in _TERMINAL_STAGES
    _store[key] = {
        "stage": stage,
        "detail": detail,
        "ts": time.time(),
        # [信息流重出 Task4] 显式活跃位：此前前端只能靠阶段白名单反推「还在跑」，
        # 于是超长请求若阶段不变/进程已死，两种情况长得一样 → 刷新后要么误报进行中、
        # 要么误判收尾。现在由写点自己声明。
        "active": active,
    }
    # [推送优先 2026-10-25] **活跃位翻转**时广播一帧工作级事件。
    # 为什么：左栏「谁在跑」原来靠 **10 秒轮询** /api/nav/running ⇒
    #   ① 实时性差（转圈最多晚 10 秒才亮）；② **服务一关就变成报错机**
    #      （实测：服务关掉 120 秒内 47 个请求/30 个失败）。
    # ⇒ 改成推送：active 翻转（开始跑 / 收口）时立刻广播，前端零轮询即知。
    # heartbeat 只刷时间戳不改 active ⇒ 不广播（否则逐字流每帧都广播＝刷屏）。
    if active != was_active:
        _broadcast_running(work_id, card_id, stage, detail, active)


def update_phase(work_id: str, card_id: str, stage: str) -> None:
    cur = _store.get((work_id, card_id))
    if cur and cur.get("active"):
        set_stage(work_id, card_id, stage, _VISIBLE_PHASES[stage])


def _broadcast_running(work_id: str, card_id: str, stage: str, detail: str,
                       active: bool) -> None:
    """广播工作级 `card_running` 帧。零阻断（展示层绝不影响主流程）。"""
    try:
        from . import event_stream
        event_stream.emit_work(work_id, "card_running", {
            "card_id": card_id,
            "stage": stage,
            "detail": detail,
            "active": active,
            "ts": time.time(),
        })
    except Exception:  # noqa: BLE001 零阻断：广播失败不影响运行
        pass


def heartbeat(work_id: str, card_id: str, stage: str = "streaming") -> None:
    """只刷新活跃时间戳，不改语义阶段。

    逐字流每帧调用：仍在吐字的超长请求因此持续被判定为「仍在推进」，
    刷新后 /progress 仍能补出「进行中」（V-T4-1）。终止态不被心跳复活。
    """
    key = (work_id, card_id)
    cur = _store.get(key)
    if cur is None:
        _store[key] = {"stage": stage, "detail": "", "ts": time.time(), "active": True}
        # [推送优先 2026-10-25] 首次心跳＝这张卡开始跑 ⇒ 广播（否则前端要等 10 秒轮询）
        _broadcast_running(work_id, card_id, stage, "", True)
        return
    if not cur.get("active"):
        return          # done/error 之后不再复活，避免收尾后又被拉回进行中
    cur["ts"] = time.time()


def get_stage(work_id: str, card_id: str) -> Optional[Dict[str, Any]]:
    return _store.get((work_id, card_id))


def iter_active() -> list:
    """[左栏接线 步1] 列举当前处于活跃调用中的卡（「谁在跑」总览）。

    此前只有 get_stage 单点问法（/cards/{cid}/progress），前端要标出「哪些卡在跑」
    只能逐张问——左栏一屏几十张卡不可能逐张轮询，故增此只读列举口。
    判据复用写点声明的 active 位（set_stage/heartbeat 维护，终止态不复活），
    前端不再靠阶段白名单反推（与 [信息流重出 Task4] 同一防漂移口径）。
    纯读 _store，不写不改、不拦截不限制——与本模块「纯展示层」定位一致。
    进程重启后 _store 清空＝无运行中，如实反映（不伪造历史）。
    """
    out = []
    for (work_id, card_id), rec in _store.items():
        if rec.get("active"):
            out.append({
                "work_id": work_id,
                "card_id": card_id,
                "stage": rec.get("stage", ""),
                "detail": rec.get("detail", ""),
                # [画布 2026-10-19] 起始/最近心跳时间（epoch 秒）。画布要显示
                # "已跑 2 分 13 秒"——没有它只能显示一个静态"运行中"，看不出
                # 是刚起步还是卡死了。纯增量键，旧调用方不读即不受影响。
                "ts": rec.get("ts", 0),
            })
    return out
