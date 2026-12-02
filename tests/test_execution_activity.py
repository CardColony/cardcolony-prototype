from __future__ import annotations

import asyncio
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.api import card_tools
from src.api.wb_exec import bridge, cc_client, devin_live
from src.api.wb_exec.acp_client import AcpNotification
from src.api.wb_exec.config import Candidate
from src.api.wb_exec.picker import Picker
from src.infra import execution_activity as activity


class _Runner:
    def __init__(self, feed):
        self.feed = feed

    async def run(self, *args, on_event, **kwargs):
        await self.feed(on_event)
        return {"ok": True, "kind": "ok", "rc": 0, "text": "done", "session_id": "native"}


def _run(work_id, card, source="wb-oc"):
    state = SimpleNamespace(work_id=work_id, card_id=card, rounds=1, pair_id=f"run-{work_id}-{card}")
    return bridge._Exec(state, SimpleNamespace(), Picker(()), executor_id=source, session_id="native")


async def _feed(ex, status: str, *, tool="edit", call_id="edit-1", path="a.txt", changed=True):
    async def note(on_event):
        source = ex.executor_id
        if source == "wb-cc":
            seq = [dict(type="tool_queued", toolCallId=call_id, toolName=tool, input={"file_path": path})]
            if status != "queued":
                seq.append(dict(type="tool_running", toolCallId=call_id))
                terminal = "tool_errored" if status == "error" else "tool_completed"
                event = dict(type=terminal, toolCallId=call_id, result=[])
                if call_id != "real":
                    event["metadata"] = {"filePath": path, "changed": changed}
                seq.append(event)
            tools, errors, texts, state = [], [], [], {"session_id": "native"}
            for ev in seq:
                await cc_client._handle_event({"event": ev}, tools, errors, texts, on_event, state)
        elif source == "wb-devin":
            messages = [{"role": "assistant", "tool_calls": [
                {"id": call_id, "name": tool, "arguments": {"file_path": path}}]}]
            if status != "queued":
                messages.append({"role": "tool", "tool_call_id": call_id, "is_error": status == "error",
                                 "content": f"The file {path} has been updated." if changed else "no change"})
            for msg in messages:
                for kind, payload in devin_live._message_events(msg):
                    on_event(kind, {**payload, "session_id": "native"})

    candidate = Candidate(executor=ex.executor_id, model="offline", weight=1)
    if ex.executor_id in {"wb-cc", "wb-devin"}:
        runner = _Runner(note)
        registry = SimpleNamespace(cc_runner=lambda _: runner, devin_runner=lambda _: runner,
                                   cc_sem=lambda _: asyncio.Semaphore(1),
                                   devin_sem=lambda _: asyncio.Semaphore(1))
        run = bridge._run_cc if ex.executor_id == "wb-cc" else bridge._run_devin
        await run(ex.state, ex.cfg, ex, candidate, ".", registry)
    elif ex.executor_id == "wb-oc":
        for phase in (["pending"] if status == "queued" else ["running", status]):
            bridge._emit_oc_part(ex.state, ex, {"type": "tool", "callID": call_id, "tool": tool,
                "state": {"status": phase, "metadata": {"filePath": path, "changed": changed}}})
    else:
        def acp(kind, **params):
            bridge._on_notification(ex, AcpNotification("session/update", {
                "sessionId": "native", "update": {"sessionUpdate": kind, "toolCallId": call_id, **params},
            }))

        acp("tool_call", title=tool, status="pending")
        acp("tool_call_update", status="", content=[{"type": "diff", "path": "draft.txt",
                                                       "oldText": "old", "newText": "draft"}])
        if status != "queued":
            acp("tool_call_update", status="in_progress")
            content = [{"type": "diff", "path": path, "oldText": "before",
                        "newText": "after" if changed else "before"}] if tool == "edit" else []
            acp("tool_call_update", status=status, content=content)


@pytest.fixture
def bridge_offline(monkeypatch):
    async def task(*args, **kwargs):
        return "offline"

    monkeypatch.setattr(bridge, "_build_task_text", task)
    monkeypatch.setattr(bridge, "_cleanup_session", task)
    monkeypatch.setattr(bridge, "_restore_quota", lambda *_: None)
    monkeypatch.setattr(bridge, "_emit", lambda *_: None)
    monkeypatch.setattr(bridge, "_segment_marker", lambda *_: "offline")


@pytest.mark.parametrize("source", ["wb-cn", "wb-intl", "wb-cc", "wb-devin", "wb-oc"])
async def test_native_receipt_requires_real_terminal_change(source, bridge_offline, monkeypatch):
    facts = {}
    monkeypatch.setattr(activity, "publish", lambda w, c, slot, receipt: facts.update({slot: receipt}))
    ex = _run("work_001", "card_007", source)
    await _feed(ex, "queued", call_id="queued")
    assert not facts
    await _feed(ex, "error", call_id="failed")
    assert "last_file_edit" not in facts
    await _feed(ex, "completed", call_id="noop", changed=False)
    assert "last_file_edit" not in facts
    await _feed(ex, "completed", call_id="shell", tool="exec")
    assert facts["last_tool"]["tool"] == "exec" and "last_file_edit" not in facts
    await _feed(ex, "completed", call_id="real")
    fact = facts["last_file_edit"]
    assert (fact["executor"], fact["paths"], fact["tool_call_id"]) == (source, ["a.txt"], "real")
    await _feed(ex, "completed", call_id="real")
    assert facts["last_file_edit"] is fact


@pytest.mark.asyncio
async def test_parallel_receipts_survive_slow_disk_and_land_on_the_right_card(
        tmp_path, monkeypatch, bridge_offline):
    root = tmp_path / "works"
    monkeypatch.setattr(activity, "_root", lambda: root)
    assert root != Path.cwd() / "works"
    a, b = "work_001", "work_002"
    card, peer = "card_007", "card_008"
    for work in (a, b):
        (root / work).mkdir(parents=True)
    with sqlite3.connect(activity._db(root, b)) as initializing:
        initializing.execute("PRAGMA user_version=1")
        assert activity._read(root, b, card) == {}
    initializing.close()
    sink = activity.ActivitySink(root)
    monkeypatch.setattr(activity, "_sink", sink)
    writer, reader = _run(a, card, "wb-oc"), _run(a, peer, "wb-devin")
    other_work = _run(b, card, "wb-oc")
    await _feed(writer, "completed", tool="read", call_id="warm")
    await asyncio.wait_for(asyncio.shield(sink.task), 8)
    assert sink.child.pid > 0

    locked = sqlite3.connect(activity._db(root, a))
    locked.execute("BEGIN IMMEDIATE")
    try:
        async def real_file_tool(ex, path):
            # Two independent subprocesses touch only their own test work.
            program = ("from pathlib import Path; import sys; p=Path(sys.argv[1]); "
                       + ("p.write_text('changed')" if ex is writer else "p.read_text()"))
            proc = await asyncio.create_subprocess_exec(sys.executable, "-c", program, str(path))
            assert await proc.wait() == 0
            await _feed(ex, "completed", tool="edit" if ex is writer else "read", path=path.name)

        unchanged = root / a / "read.txt"
        unchanged.write_text("unchanged", encoding="utf-8")
        changed = root / a / "write.txt"
        await asyncio.gather(real_file_tool(writer, changed), real_file_tool(reader, unchanged))
        assert changed.read_text() == "changed" and unchanged.read_text() == "unchanged"
        await _feed(other_work, "completed", tool="read", call_id="other-work")

        async def stream_frames():
            for _ in range(12):
                await asyncio.sleep(0.02)

        await asyncio.wait_for(stream_frames(), 1.5)
        start = time.monotonic()
        while not activity._read(root, b, card):
            assert time.monotonic() - start < 6
            await asyncio.sleep(0.025)
        assert "last_file_edit" not in activity._read(root, a, card)
        assert (await activity.read(a, card))["last_file_edit"]["paths"] == ["write.txt"]
        other = await activity.read(a, peer)
        assert other["last_tool"]["tool"] == "read" and other["last_file_edit"] is None
    finally:
        locked.close()
        await sink.close()
    assert not sink.pending

    # Same card number in another work stays isolated even when no local cache exists.
    monkeypatch.setattr(activity, "_sink", None)
    assert (await activity.read(a, card))["last_file_edit"]["paths"] == ["write.txt"]
    assert (await activity.read(a, peer))["last_tool"]["tool"] == "read"
    assert (await activity.read(a, peer))["last_file_edit"] is None
    assert (await activity.read(b, card))["last_file_edit"] is None

    live = (await activity.read(a, card))["last_file_edit"]
    replay = activity.ActivitySink(root)
    replay.publish(a, card, "last_file_edit", {**live, "timestamp": live["timestamp"] - 30,
                                              "historical": True, "paths": ["older.txt"]})
    await replay.close()
    assert not replay.pending
    assert (await activity.read(a, card))["last_file_edit"]["paths"] == ["write.txt"]


@pytest.mark.asyncio
async def test_authorized_card_reads_project_execution_receipts(monkeypatch):
    root = {"card_type": "project", "title": "root", "parent": ""}
    target = {"card_type": "worker", "title": "worker", "parent": "card_001"}
    cards = {"card_001": root, "card_007": target, "card_009": {"card_type": "worker"}}

    async def read_card(*_):
        return {"meta": target, "body": {"status_block": "running"}}

    receipt = {"status": "available", "last_tool": {"tool": "edit"}, "last_file_edit": None}

    async def read_activity(wid, cid):
        assert (wid, cid) == ("work_001", "card_007")
        return receipt

    monkeypatch.setattr(card_tools.card_store, "read_card", read_card)
    monkeypatch.setattr(card_tools, "_card_activity", lambda *args: "running")
    monkeypatch.setattr(activity, "read", read_activity)

    for kwargs in ({}, {"block": "现状"}):
        reply = await card_tools._h_read_card("work_001", "card_001", {"card_id": "card_007", **kwargs}, cards)
        assert reply["执行活性"] is receipt

    monkeypatch.setattr(card_tools, "_line_between", lambda *_: "relation")
    reply = await card_tools._h_read_card("work_001", "card_009", {"card_id": "card_007"}, cards)
    assert "执行活性" not in reply
