# -*- coding: utf-8 -*-
"""模型设置按项目/卡片覆盖（per-scope model override）。

覆盖四层：
1. 存储层：model_override 的 _clean 标准化、写/清空/读回。
2. 解析层：model_config.resolve / default_model 的优先序 card > work > global。
3. 校验层：validate_override 拒绝引用不存在模型的覆盖。
4. API 层：settings 的 model-overrides 端点（work/card 的 GET/PUT/DELETE、有效值、404/400）。

全部打 tmp 沙箱，不碰真实 works/ 与真实 models.yaml；gateway 换成确定性 stub，
使 model_names() / default 等与真实配置解耦。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.api import model_config, model_service, settings_api  # noqa: E402
from src.storage import model_override, work_store  # noqa: E402


@pytest.fixture()
def gw(monkeypatch):
    """确定性网关：models={exec-global,m1,m2,m3,fb}；execute 绑定 exec-global；默认 m1。"""
    cfg = {
        "models": {"exec-global": {}, "m1": {}, "m2": {}, "m3": {}},
        "bindings": {"execute": "exec-global"},
        "system": {"default_model": "m1"},
    }
    monkeypatch.setattr(model_service, "_gateway", SimpleNamespace(config=cfg))
    return cfg


@pytest.fixture()
def ws(monkeypatch, tmp_path):
    root = tmp_path / "works"
    wd = root / "work_100"
    wd.mkdir(parents=True)
    (wd / "work.json").write_text(
        '{"work_id":"work_100","title":"Test","work_card_id":"card_001","created_at":"x"}',
        encoding="utf-8")
    monkeypatch.setattr(work_store, "WORKS_DIR", root)
    return root


# ---------------------------------------------------------------- 存储层


def test_clean_drops_empty_and_normalizes(ws):
    out = model_override._clean({
        "default_model": "m1", "fallback_model": "",
        "bindings": {"execute": "m2", "think": "", "viewpoint": ["m1", "m2"],
                     "gone": None, "empty_list": []},
    })
    assert out == {"default_model": "m1",
                   "bindings": {"execute": "m2", "viewpoint": ["m1", "m2"]}}


def test_row_put_get_clear_roundtrip(ws):
    """表是结果：写一行 / 读一行 / 删一行（删了下次访问按策略重填）。"""
    model_override.put_row("work_100", "card_002", {"model": "m2"})
    row = model_override.get_row("work_100", "card_002")
    assert row["model"] == "m2" and row["src"] == "manual"

    model_override.put_row("work_100", "card_002",
                           {"model": "m3", "bindings": {"viewpoint": ["m1", "m2"]}})
    row = model_override.get_row("work_100", "card_002")
    assert row["model"] == "m3"
    assert row["bindings"]["viewpoint"] == ["m1", "m2"]

    model_override.clear_card("work_100", "card_002")
    assert model_override.get_row("work_100", "card_002") is None
    model_override.clear_work("work_100")
    assert model_override.load("work_100")["cards"] == {}

def test_table_is_the_only_truth(ws, gw):
    """运行时**只读表**：没行就按策略填一行；改行立刻生效；策略不再参与。"""
    # 没有行 ⇒ 第一次取按默认策略填行（自愈）并落盘
    assert model_config.default_model(work_id="work_100", card_id="card_002") == "m1"
    row = model_override.get_row("work_100", "card_002")
    assert row and row["model"] == "m1" and row["src"] == "default"

    # 改行 ⇒ 立刻生效（不再有任何优先级仲裁）
    model_override.put_row("work_100", "card_002", {"model": "m3"})
    assert model_config.default_model(work_id="work_100", card_id="card_002") == "m3"
    # 同一行的角色查询也走它（行里没有该角色例外 ⇒ 用主模型）
    assert model_config.resolve("execute", work_id="work_100", card_id="card_002") == "m3"
    # 全局绑定不再参与（表里已有行）
    assert model_config.resolve("execute") == "exec-global"

def test_clear_card_falls_back_to_project_types(ws, gw, tmp_path, monkeypatch):
    """清掉卡片覆盖后回落项目 types[card_type]。"""
    from src.api import model_config
    tpl = tmp_path / "card_type_models.json"
    tpl.write_text('{"types": {"sub_project": "m2"}}', encoding="utf-8")
    monkeypatch.setattr(model_config, "CARD_TYPE_MODELS_PATH", tpl)
    monkeypatch.setattr(model_config, "_card_type_of", lambda wid, cid: "sub_project")

    model_override.seed_types("work_100", {"sub_project": "m3"})
    model_override.update_card("work_100", "card_002", {"default_model": "m2"})
    assert model_config.default_model(work_id="work_100", card_id="card_002") == "m2"
    model_override.clear_card("work_100", "card_002")
    assert model_config.default_model(work_id="work_100", card_id="card_002") == "m3"


def test_validate_override_rejects_unknown_models(gw):
    assert model_config.validate_override({"default_model": "nope"})
    assert model_config.validate_override({"bindings": {"execute": "nope"}})
    assert not model_config.validate_override(
        {"default_model": "m2", "bindings": {"execute": "m2"}})


# ---------------------------------------------------------------- API 层


@pytest.fixture()
def client(ws, gw, monkeypatch):
    from src.storage import card_store
    monkeypatch.setattr(card_store, "card_exists",
                        lambda wid, cid: cid == "card_002")
    app = FastAPI()
    app.include_router(settings_api.router)
    return TestClient(app)


def test_api_work_roundtrip_and_effective(client):
    """项目级改模型＝改表里所有（非手动）行；effective 反映表。"""
    model_override.put_row("work_100", "card_002", {"model": "m1"}, src="default")
    r = client.put("/api/settings/model-overrides/work_100",
                   json={"default_model": "m2"})
    assert r.status_code == 200, r.text
    assert r.json()["work"]["default_model"] == "m2"

    g = client.get("/api/settings/model-overrides/work_100").json()
    assert g["cards"]["card_002"]["default_model"] == "m2"

    eff = client.get("/api/settings/model-overrides/work_100/effective").json()
    assert eff["default_model"] == "m2"

    assert client.delete("/api/settings/model-overrides/work_100").status_code == 200
    assert client.get("/api/settings/model-overrides/work_100").json()["cards"] == {}


def test_api_work_does_not_touch_manual_rows(client):
    """项目级改模型不覆盖人手改过的那一行（手动权重最高）。"""
    model_override.put_row("work_100", "card_002", {"model": "m3"})            # manual
    model_override.put_row("work_100", "card_003", {"model": "m1"}, src="default")
    client.put("/api/settings/model-overrides/work_100", json={"default_model": "m2"})
    assert model_override.get_row("work_100", "card_002")["model"] == "m3"
    assert model_override.get_row("work_100", "card_003")["model"] == "m2"

def test_api_card_roundtrip(client):
    r = client.put("/api/settings/model-overrides/work_100/card/card_002",
                   json={"default_model": "m3"})
    assert r.status_code == 200, r.text
    g = client.get("/api/settings/model-overrides/work_100").json()
    assert g["cards"]["card_002"]["default_model"] == "m3"

    eff = client.get("/api/settings/model-overrides/work_100/effective?card_id=card_002").json()
    assert eff["default_model"] == "m3"

    client.delete("/api/settings/model-overrides/work_100/card/card_002")
    assert client.get("/api/settings/model-overrides/work_100").json()["cards"] == {}


def test_api_rejects_unknown_model(client):
    r = client.put("/api/settings/model-overrides/work_100", json={"default_model": "nope"})
    assert r.status_code == 400
    assert "nope" in r.json()["errors"][0]


def test_legacy_card_without_main_model_keeps_its_explicit_settings(ws, gw):
    work_id, card_id = "work_100", "card_002"
    model_override.put_row(work_id, card_id, {
        "exec_backend": "system",
        "bindings": {"execute": "m2"},
    })

    assert model_config.pick_one("execute", work_id=work_id, card_id=card_id) == "m2"
    assert "model" not in model_override.get_row(work_id, card_id)
    assert model_config.default_model(work_id=work_id, card_id=card_id) == "m1"
    row = model_override.get_row(work_id, card_id)
    assert row == {"model": "m1", "exec_backend": "system", "bindings": {"execute": "m2"}, "src": "manual"}


def test_card_model_and_role_keep_saved_values_when_registry_is_stale(client):
    work_id, card_id = "work_100", "card_002"
    model_override.put_row(work_id, card_id, {
        "model": "saved-main-seat",
        "bindings": {"default": "m2", "execute": "saved-execute-seat"},
    })
    before = model_override.path_for(work_id).read_bytes()

    assert model_config.pick("default", work_id=work_id, card_id=card_id) == "saved-main-seat"
    assert model_config.pick("execute", work_id=work_id, card_id=card_id) == "saved-execute-seat"
    response = client.get(f"/api/settings/model-overrides/{work_id}/effective?card_id={card_id}")
    assert response.status_code == 200
    assert response.json()["card_model"] == response.json()["default_model"] == "saved-main-seat"
    assert response.json()["bindings"]["execute"] == "saved-execute-seat"
    assert model_override.path_for(work_id).read_bytes() == before


@pytest.mark.asyncio
async def test_missing_card_model_reports_failure_without_sending_to_another_seat(work, monkeypatch):
    from src.api import message_runner, routes
    from src.model_gateway.gateway import build_gateway

    monkeypatch.setenv("MOCK_LLM", "1")
    gateway = build_gateway({
        "models": {"available-seat": {"model": "available-wire", "vendor": "zhipu"}},
        "system": {"default_model": "available-seat"},
    })
    monkeypatch.setattr(model_service, "_gateway", gateway)
    monkeypatch.setattr(message_runner, "thinkchain_enabled", lambda: False)
    outbound = []
    real_stream = gateway._runtime.stream

    def record_stream(options):
        outbound.append(options.model)
        return real_stream(options)

    monkeypatch.setattr(gateway._runtime, "stream", record_stream)
    work_id, card_id = work["work_id"], work["work_card_id"]
    chosen = "saved-seat-absent-from-live-registry"
    model_override.put_row(work_id, card_id, {"model": chosen, "fallbacks": ["available-seat"]})
    before = model_override.path_for(work_id).read_bytes()
    events = []
    monkeypatch.setattr(message_runner.event_stream, "emit",
                        lambda wid, sid, kind, data, **kwargs: events.append((kind, data)))

    result = await routes._run_message(work_id, card_id, "核对模型选择", source_kind="human")

    assert result.status_code >= 500
    assert chosen in result.body.decode("utf-8")
    assert outbound == []
    assert not any(kind == "model_resume" for kind, _ in events)
    assert model_override.path_for(work_id).read_bytes() == before
    error, = [data for kind, data in events if kind == "error"]
    assert error["error_type"] == "ModelError"
    assert chosen in error["error"]
    turn_end, = [data for kind, data in events if kind == "turn_end"]
    assert turn_end["outcome"] == "error"


def test_api_404_unknown_work(client):
    assert client.get("/api/settings/model-overrides/nope_work").status_code == 404


def test_api_404_unknown_card(client):
    r = client.put("/api/settings/model-overrides/work_100/card/nope_card",
                   json={"default_model": "m2"})
    assert r.status_code == 404


def test_api_list_marks_points(client):
    model_override.put_row("work_100", "card_002", {"model": "m2"})
    lst = client.get("/api/settings/model-overrides").json()["works"]
    hit = next((w for w in lst if w["work_id"] == "work_100"), None)
    assert hit is not None
    assert hit["has_work"] is True

def test_pick_step_model_uses_card_row(ws, gw):
    """主 agent 回合真正读表：改哪一行，这一步就用哪个模型。"""
    from src.api import message_runner
    from src.thinkchain import enabled as _tc_enabled

    if _tc_enabled():  # 若某测试把思维链开了，本断言前提不成立
        pytest.skip("thinkchain 已开启，跳过单模型口径断言")

    model_override.put_row("work_100", "card_002", {"model": "m3"})
    # 项目级改模型不会动这一行（manual）
    model_override.update_work("work_100", {"default_model": "m2"})

    state = message_runner.RunState(work_id="work_100", card_id="card_002", content="x")
    model = message_runner._pick_step_model(state)
    assert model == "m3", f"应取表里那一行 m3，实际 {model}"

def test_seed_types_copies_template_into_project(ws, tmp_path, monkeypatch):
    """新建项目种子化：全局模板整体拷进项目 types 表。"""
    from src.api import model_config
    tpl = tmp_path / "card_type_models.json"
    tpl.write_text('{"types": {"project": "m2", "sub_project": "m3"}}', encoding="utf-8")
    monkeypatch.setattr(model_config, "CARD_TYPE_MODELS_PATH", tpl)

    model_override.seed_types("work_100", model_config.card_type_models())
    assert model_override.load_types("work_100") == {"project": "m2", "sub_project": "m3"}


@pytest.mark.asyncio
async def test_main_pool_reuses_successful_route_per_session(ws, monkeypatch):
    from src.api import message_runner
    from src.model_gateway import gateway as gateway_module

    monkeypatch.setenv("MOCK_LLM", "1")
    cfg = {"models": {name: {"model": name, "vendor": "zhipu"}
                      for name in ("m1", "m2", "m3")}}
    gateway = gateway_module.build_gateway(cfg)
    monkeypatch.setattr(model_service, "_gateway", gateway)
    monkeypatch.setattr(model_config, "_card_depth", lambda *_: 2)
    monkeypatch.setattr(message_runner, "thinkchain_enabled", lambda: False)

    original_stream = gateway._stream_once

    async def stream_once(model, *args, **kwargs):
        if model == "m2" and not kwargs["caller"].endswith(":synthesize"):
            yield {"terminal_received": False}
            return
        async for event in original_stream(model, *args, **kwargs):
            yield event

    monkeypatch.setattr(gateway, "_stream_once", stream_once)
    work_id, card_id, session_id = "work_100", "card_002", "card_002"
    model_override.put_row(work_id, card_id, {"bindings": {"default": ["m1", "m2"]}})
    state = message_runner.RunState(work_id=work_id, card_id=card_id, content="first")

    async def run(seat, caller="turn:pair:r1"):
        return [ev async for ev in gateway.stream_call(
            seat, "S", "U", work_id=work_id, card_id=card_id, session_id=session_id,
            caller=caller)]

    assert (await run("m1"))[-1]["terminal_received"] is True
    # An unfinished attempt on a different seat cannot replace the successful one.
    await run("m2")
    assert (await run("m2", "turn:pair:synthesize"))[-1]["terminal_received"] is True
    gateway._rr = 0
    assert message_runner._pick_step_model(state) == "m1"

    state.session_id = "card_002@2"
    assert message_runner._pick_step_model(state) == "m2"
    state.session_id = session_id
    monkeypatch.setattr(gateway, "load_of", lambda seat: 1.0 if seat == "m1" else 0.0)
    assert message_runner._pick_step_model(state) == "m2"
    monkeypatch.setattr(gateway, "load_of", lambda seat: 0.0)

    gateway._rr = 0
    monkeypatch.setattr(gateway_module, "_SESSION_ROUTE_TTL", -1)
    assert message_runner._pick_step_model(state) == "m2"
    monkeypatch.setattr(gateway_module, "_SESSION_ROUTE_TTL", 600)
    model_override.put_row(work_id, card_id, {"model": "m3"}, src="manual")
    assert message_runner._pick_step_model(state) == "m3"


def test_seed_row_reads_policy_once(ws, gw, tmp_path, monkeypatch):
    """默认策略只在**填行那一刻**被读一次；之后改策略不影响已有行（表是结果）。"""
    from src.api import model_config
    tpl = tmp_path / "card_type_models.json"
    tpl.write_text('{"types": {}}', encoding="utf-8")
    monkeypatch.setattr(model_config, "CARD_TYPE_MODELS_PATH", tpl)
    monkeypatch.setattr(model_config, "_card_type_of", lambda wid, cid: "sub_project")

    # 首次取 ⇒ 按策略填行（此时模板空 ⇒ 全局默认 m1）
    assert model_config.default_model(work_id="work_100", card_id="card_002") == "m1"
    # 改策略（模板给 m2）⇒ 已有行不变
    tpl.write_text('{"types": {"sub_project": "m2"}}', encoding="utf-8")
    assert model_config.default_model(work_id="work_100", card_id="card_002") == "m1"
    # 删行 ⇒ 重新按策略填（此时 m2）
    model_override.clear_card("work_100", "card_002")
    assert model_config.default_model(work_id="work_100", card_id="card_002") == "m2"
    # 人手改行 ⇒ 覆盖策略
    model_override.put_row("work_100", "card_002", {"model": "m3"})
    assert model_config.default_model(work_id="work_100", card_id="card_002") == "m3"

def test_api_card_type_models_roundtrip(client, tmp_path, monkeypatch):
    """后台按卡类型模板的读/写/校验。"""
    from src.api import model_config
    tpl = tmp_path / "card_type_models.json"
    tpl.write_text('{"types": {}}', encoding="utf-8")
    monkeypatch.setattr(model_config, "CARD_TYPE_MODELS_PATH", tpl)

    g = client.get("/api/settings/card-type-models").json()
    assert "project" in g["card_types"]
    assert "types" in g

    r = client.put("/api/settings/card-type-models", json={"types": {"project": "m2", "tool": "nope"}})
    assert r.status_code == 400
    assert "nope" in r.json()["errors"][0]

    r = client.put("/api/settings/card-type-models", json={"types": {"project": "m2"}})
    assert r.status_code == 200, r.text
    assert model_config.card_type_models() == {"project": "m2"}
