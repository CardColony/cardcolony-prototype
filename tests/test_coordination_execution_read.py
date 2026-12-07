import json

from src.api import coordination_runner, prompt_log
from src.api.wb_exec import bridge, config, switch
from src.infra import execution_activity
from src.storage import card_store, event_log, session_facade
from test_coordination import _mk_card, _seeded_work


async def read_execution(work, card, allowed):
    return await coordination_runner._exec_coord_read(
        work, "coord_read_card", {"card_id": card, "block": "execution"}, allowed, project=True)


async def test_scope_and_configuration_do_not_claim_a_live_executor(sandbox, monkeypatch):
    wid, cards, _ = await _seeded_work(monkeypatch)
    parent = await _mk_card(wid, "目标卡")
    async def child(title):
        result = await card_store.create_card(wid, title, "模型生成", card_type="worker",
                                              parent=parent, skip_kick=True)
        return result["meta"]["card_id"]
    visible, hidden = await child("可见执行卡"), await child("授权外执行卡")
    gids = {parent, visible, *cards}
    gids.discard(hidden)
    log = prompt_log.LOGS_DIR / prompt_log.PERM_LOG_FILENAME
    before = log.read_bytes() if log.exists() else b""
    text = await read_execution(wid, parent, gids)
    assert hidden not in text and "授权外执行卡" not in text
    info = json.loads(text)["execution"]
    assert [row["card_id"] for row in info["existing_executors"]] == [visible]
    assert isinstance(info["configured_tools"], list) and info["available_tools"] is None
    assert info["last_observed_outbound"] is None
    assert (log.read_bytes() if log.exists() else b"") == before
    assert "被拒" in await read_execution(wid, hidden, gids)

    monkeypatch.setattr(config, "load", lambda: config.WbExecConfig(enabled=True, candidates=("test",)))
    monkeypatch.setattr(switch, "is_enabled", lambda: True)
    monkeypatch.setattr(bridge, "exec_backend_raw_of", lambda *args: None)
    async def receipt_for(work, card):
        assert (work, card) == (wid, visible)
        return {"status": "available", "last_file_edit": {"timestamp": 123, "run_id": "old",
                "tool": "edit", "paths": ["private/path"], "evidence": "tool_completed"}}
    monkeypatch.setattr(execution_activity, "read", receipt_for)
    external = json.loads(await read_execution(wid, visible, gids))["execution"]
    assert external["route"] == "external_candidate" and external["available_tools"] is None
    assert external["configured_tools"] is None and external["delegation_tools"] is None
    last = external["recent_external_receipts"]["last_file_edit"]
    assert last["tool"] == "edit" and last["run_id"] == "old" and "paths" not in last


async def test_confirmed_offer_expires_on_next_request_or_turn(sandbox, monkeypatch):
    wid, cards, _ = await _seeded_work(monkeypatch)
    cid = await _mk_card(wid, "核对当前工具")
    allowed = {cid, *cards}
    async def info():
        return json.loads(await read_execution(wid, cid, allowed))["execution"]
    initial = await info()
    tool = initial["configured_tools"][0]
    owner = "turn:first"
    assert session_facade.turn_try_acquire(wid, cid, owner)
    try:
        record = event_log.append_sync(wid, cid, {"type": "hop_accounting", "data": {
            "pair_id": "request", "round": 1, "transport": "http", "offer_holder": owner,
            "offered_tools": [tool, "formerly_available"]}})
        current = await info()
        assert current["available_tools"] == [tool]
        assert current["last_observed_outbound"]["event"] == f"event:{wid}:{cid}:{record['seq']}"
        event_log.append_sync(wid, cid, {"type": "round_start", "data": {"round": 2}})
        assert (await info())["available_tools"] is None
        event_log.append_sync(wid, cid, {"type": "hop_accounting", "data": {
            "round": 2, "pair_id": "request", "transport": "http"}})
        assert (await info())["available_tools"] is None
        event_log.append_sync(wid, cid, {"type": "hop_accounting", "data": {
            "round": 3, "pair_id": "request", "transport": "http", "offered_tools_unchanged": True}})
        assert (await info())["available_tools"] == [tool]
    finally:
        session_facade.turn_release(wid, cid, owner)
    assert (await info())["available_tools"] is None  # e.g. querying from another runner
    assert session_facade.turn_try_acquire(wid, cid, "turn:another")
    try:
        detached = await info()
        assert detached["available_tools"] is None and tool in detached["last_observed_outbound"]["tools"]
    finally:
        session_facade.turn_release(wid, cid, "turn:another")
