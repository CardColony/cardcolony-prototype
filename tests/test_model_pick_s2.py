# -*- coding: utf-8 -*-
"""模型选择经 gateway.config 同源读取角色绑定与未绑定角色的默认值。

显式绑定始终保留原值，由调用入口报告不可用的模型。未绑定角色使用默认设置。
"""
from __future__ import annotations

from src.api import model_service
from src.thinkchain import model_pick


def _stub_gateway(monkeypatch, bindings: dict, models=("main", "backup"),
                  default: str = "main") -> None:
    """stub 全局 gateway 单例，models 键集 / bindings / default 由测试自控。"""

    class _Stub:
        def __init__(self):
            self.config = {
                "models": {k: {"model": k} for k in models},
                "bindings": bindings,
                "system": {"default_model": default},
            }

    monkeypatch.setattr(model_service, "_gateway", _Stub())


# ══════════════ resolve_model ══════════════

def test_resolve_model_legal(monkeypatch):
    _stub_gateway(monkeypatch, {"synthesize": "backup"})
    assert model_pick.resolve_model("synthesize") == "backup"


def test_resolve_model_keeps_binding_even_when_seat_is_missing(monkeypatch):
    """运行中的目录落后时仍按保存值调用，错误应指向这个座位。"""
    _stub_gateway(monkeypatch, {"synthesize": "no_such_seat"})
    assert model_pick.resolve_model("synthesize") == "no_such_seat"


def test_resolve_model_missing_falls_back(monkeypatch):
    _stub_gateway(monkeypatch, {})
    assert model_pick.resolve_model("synthesize") == "main"
    assert model_pick.resolve_model("triage") == "main"


def test_resolve_model_empty_falls_back(monkeypatch):
    _stub_gateway(monkeypatch, {"synthesize": ""})
    assert model_pick.resolve_model("synthesize") == "main"


def test_resolve_model_multi_takes_first(monkeypatch):
    _stub_gateway(monkeypatch, {"viewpoint": ["backup", "main"]})
    assert model_pick.resolve_model("viewpoint") == "backup"
