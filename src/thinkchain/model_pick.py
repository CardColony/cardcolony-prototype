# -*- coding: utf-8 -*-
"""思维链模型选择统一使用卡片及角色的模型配置。"""
from __future__ import annotations

from typing import Optional

from ..api import model_config


def pick_model(role: str = "default", *, work_id: Optional[str] = None,
               card_id: Optional[str] = None, session_id: str = "") -> str:
    """读取选定的模型。模型是否可用由实际调用入口检查。"""
    if role == "default":
        if session_id:
            return model_config.default_model(work_id=work_id, card_id=card_id, session_id=session_id)
        return model_config.default_model(work_id=work_id, card_id=card_id)
    # [模型选择底座 2026-10-21] 必须走 pick_one：分层池是 list，直接 str(hit)
    # 会得到 "['kimi-k3', ...]" 这种假模型名（改前 resolve 内部已选好单值，
    # 现在池的选取归底座，消费点不能再假设 resolve 返 str）。
    if session_id:
        return model_config.pick_one(role, work_id=work_id, card_id=card_id, session_id=session_id)
    return model_config.pick_one(role, work_id=work_id, card_id=card_id)


def resolve_model(role: str, *, work_id: Optional[str] = None,
                  card_id: Optional[str] = None) -> str:
    """兼容调用名，保留角色绑定的原模型。"""
    return pick_model(role, work_id=work_id, card_id=card_id)
