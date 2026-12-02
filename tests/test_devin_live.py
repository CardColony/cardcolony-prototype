"""Regression checks for Devin's live feed using a local SQLite fixture."""
import asyncio
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from src.api.wb_exec import devin_client, devin_live


def _make_db(path: Path, history: int = 0) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE message_nodes (row_id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "session_id TEXT, chat_message TEXT)"
        )
        if history:
            conn.execute(
                "WITH RECURSIVE history(n) AS (SELECT 1 UNION ALL "
                "SELECT n + 1 FROM history WHERE n < ?) "
                "INSERT INTO message_nodes(session_id, chat_message) "
                "SELECT 'past', '{\"role\":\"assistant\",\"content\":\"old\"}' FROM history",
                (history,),
            )


def _append(path: Path, *messages: tuple[str, dict]) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO message_nodes(session_id, chat_message) VALUES (?, ?)",
            [(sid, json.dumps(msg)) for sid, msg in messages],
        )


@pytest.mark.asyncio
async def test_concurrent_cli_reads_only_new_rows_off_runner_loop(monkeypatch, tmp_path):
    db = tmp_path / "sessions.db"
    old_rows = 125384
    _make_db(db, old_rows)
    monkeypatch.setattr(devin_client, "_sessions_db_path", lambda: str(db))
    monkeypatch.setattr(devin_live, "_POLL_SECONDS", 0.02)
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    read_started = asyncio.Event()
    allow_read = threading.Event()
    reads: list[tuple[int, int]] = []
    markers = set()
    received = [[] for _ in range(6)]
    delivered = [asyncio.Event() for _ in received]

    async def idle_tailer(_pid, _callback):
        await asyncio.Future()

    read_rows = devin_live._read_rows

    def blocked_read(path, after):
        reads.append((threading.get_ident(), after))
        loop.call_soon_threadsafe(read_started.set)
        assert allow_read.wait(3)
        return read_rows(path, after)

    class Proc:
        returncode = 0

        def __init__(self, index):
            self.index = index
            self.pid = 1000 + index

        async def communicate(self):
            await delivered[self.index].wait()
            return b"ok", b""

        async def wait(self):
            await delivered[self.index].wait()
            return 0

    async def spawn(*argv, **_kwargs):
        prompt_file = Path(argv[argv.index("--prompt-file") + 1])
        marker, segment, index = prompt_file.read_text(encoding="utf-8").splitlines()
        assert segment == "same task marker"
        assert marker.startswith("[devin-live:")
        markers.add(marker)
        sid = f"session-{index}"
        # The child writes before create_subprocess_exec returns. The marked
        # prompt and first tool must both be visible to the later subscription.
        _append(db, ("foreign", {"role": "user", "content": f"quoted: {marker}"}),
                ("foreign", {"role": "assistant", "content": "other user's work"}),
                (sid, {"role": "user", "content": f"{marker}\n{segment}\n{index}"}),
                (sid, {"role": "assistant", "tool_calls": [{"id": sid, "name": "read"}]}),
                (sid, {"role": "tool", "tool_call_id": sid, "content": f"result-{index}"}))
        return Proc(int(index))

    def receive(index, kind, payload):
        assert threading.get_ident() == loop_thread
        received[index].append((kind, payload["id"]))
        if kind == "tool_result":
            delivered[index].set()

    monkeypatch.setattr(devin_client.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(devin_client, "_tail_devin_log", idle_tailer)
    monkeypatch.setattr(devin_live, "_read_rows", blocked_read)
    runner = devin_client.DevinRunner("fake-devin", timeout=5)
    run = asyncio.gather(*(
        runner.run(f"same task marker\n{i}", str(tmp_path), marker="same task marker",
                   on_event=lambda kind, payload, i=i: receive(i, kind, payload))
        for i in range(6)
    ))
    try:
        await asyncio.wait_for(read_started.wait(), 3)
        # A model callback on this loop must run while SQLite is still held.
        ordinary_model_frame = asyncio.Event()
        loop.call_soon(ordinary_model_frame.set)
        await asyncio.wait_for(ordinary_model_frame.wait(), 0.5)
        assert not allow_read.is_set() and not run.done()
    finally:
        allow_read.set()
        results = await asyncio.wait_for(run, 5)

    assert all(res["ok"] for res in results)
    assert len(markers) == 6
    assert len({thread for thread, _ in reads}) == 1
    assert all(after >= old_rows for _, after in reads)
    for i, events in enumerate(received):
        sid = f"session-{i}"
        assert events == [("tool_call", sid), ("tool_result", sid)]


@pytest.mark.asyncio
async def test_missing_db_and_replacement_keep_watermarks_isolated(monkeypatch, tmp_path):
    db = tmp_path / "sessions.db"
    monkeypatch.setattr(devin_live, "_POLL_SECONDS", 0.02)
    # Windows won't replace a DB file during an open SQLite read. Arrange the
    # replacement between reads while the old watcher is still registered.
    read_gate = threading.Lock()
    read_rows = devin_live._read_rows

    def read(path, after):
        with read_gate:
            return read_rows(path, after)

    monkeypatch.setattr(devin_live, "_read_rows", read)
    first_mark = devin_live.capture_watermark(db)
    assert first_mark == devin_live.Watermark(None)
    old_events = []
    ready = asyncio.Event()

    def collect(kind, payload):
        old_events.append((kind, payload["text"]))
        ready.set()

    original = asyncio.create_task(devin_live.listen(db, first_mark, "old", collect))
    try:
        _make_db(db)
        _append(db, ("s1", {"role": "user", "content": "old\nprompt"}),
                ("s1", {"role": "assistant", "content": "first"}))
        await asyncio.wait_for(ready.wait(), 3)

        replacement = tmp_path / "replacement.db"
        _make_db(replacement, 10)
        _append(replacement, ("foreign", {"role": "user", "content": "old"}),
                ("s1", {"role": "assistant", "content": "wrong generation"}))
        with read_gate:
            os.replace(replacement, db)
        mark = devin_live.capture_watermark(db)
        assert mark is not None and mark.row_id == 12
        fresh_ready = asyncio.Event()
        fresh_events = []

        def collect_fresh(kind, payload):
            fresh_events.append((kind, payload["text"]))
            fresh_ready.set()

        fresh = asyncio.create_task(devin_live.listen(db, mark, "fresh", collect_fresh))
        try:
            _append(db, ("s2", {"role": "user", "content": "fresh\nprompt"}),
                    ("s2", {"role": "assistant", "content": "second"}))
            await asyncio.wait_for(fresh_ready.wait(), 3)
            assert old_events == [("text", "first")]
            assert fresh_events == [("text", "second")]
        finally:
            fresh.cancel()
            await asyncio.gather(fresh, return_exceptions=True)
    finally:
        original.cancel()
        await asyncio.gather(original, return_exceptions=True)


def test_log_tail_waits_for_complete_line_and_keeps_position(tmp_path):
    path = tmp_path / "devin_log_10.log"
    part = b"toolbox::tools::grep: Searching for pattern: 'abc' in: D:\\"
    path.write_bytes(b"Permission decision for tool grep\n" + part)
    offset, pending, events, _ = devin_client._read_devin_log(path, 0, ("", 0.0))
    assert events == [] and pending[0] == "grep"
    with path.open("ab") as fh:
        fh.write(b"project\n")
    offset, pending, events, _ = devin_client._read_devin_log(path, offset, pending)
    assert events == [{"id": "", "name": "grep", "live": "log", "trace_id": str(offset),
                       "input": {"pattern": "abc", "path": "D:\\project"}}]
    assert devin_client._read_devin_log(path, offset, pending)[2] == []
