"""Regression coverage for foreground isolation and inexpensive card activity."""
import asyncio
import json
import os
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace

import pytest

from src.api import context_assembler, progress, turn_io
from src.infra import observe
from src.storage import card_db, card_store, event_log


def _line(seq, kind, **data):
    return (json.dumps({"seq": seq, "type": kind, "data": data}) + "\n").encode()


def test_activity_reuses_checkpoint_after_restart_and_honors_revoke(tmp_path, monkeypatch):
    monkeypatch.setattr(event_log.session_store, "WORKS_DIR", tmp_path)
    monkeypatch.setattr(event_log, "_CHECKPOINT_MIN_BYTES", 1)
    path = event_log.event_path("work_x", "card_1")
    path.parent.mkdir(parents=True)
    path.write_bytes(_line(1, "run_start") + _line(2, "done", end_reason="completed",
                                                 payload="large " * 1_000_000))
    first = event_log.activity_tail("work_x", "card_1")
    assert first[-1]["data"] == {"end_reason": "completed"}
    assert event_log._checkpoint_path(path).exists()

    delta = _line(3, "revoke", from_seq=2) + _line(4, "error", error_type="test")
    with path.open("ab") as f:
        f.write(delta)
    event_log._SCAN_STATE.pop(str(path))
    event_log._activity_tail_cached.cache_clear()
    scanned = event_log.scan_stats()["bytes_scanned"]
    result = event_log.activity_tail("work_x", "card_1")
    assert event_log.scan_stats()["bytes_scanned"] - scanned == len(delta)
    assert [row["type"] for row in result] == ["run_start", "error"]
    assert result[-1]["data"] == {"error_type": "test"}

    # Atomic replacement must not inherit revocations from the old source.
    replacement = path.with_suffix(".tmp")
    replacement.write_bytes(_line(1, "run_start") + _line(2, "done", end_reason="new"))
    os.replace(replacement, path)
    assert event_log.activity_tail("work_x", "card_1")[-1]["data"] == {"end_reason": "new"}
    event_log.invalidate_scan_cache(path=path)
    assert not event_log._checkpoint_path(path).exists()


def test_card_index_reads_only_referenced_documents(monkeypatch):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE cards(card_id TEXT, title TEXT, parent TEXT, relations TEXT, "
                     "created_at TEXT, card_type TEXT, requirements TEXT)")
        conn.executemany("INSERT INTO cards VALUES (?, '', '', ?, '', '', ?)", [
            ("current", '[{"target":"dependency","kind":"depends_on"}]', "own"),
            ("dependency", "[]", "dependency edition"),
            ("parent", "[]", "parent edition"),
            ("unrelated", "[]", "never loaded"),
        ])
        queries = []
        conn.set_trace_callback(queries.append)
        monkeypatch.setattr(context_assembler.card_db, "read_sync",
                            lambda _work, read, _default: read(conn))
        result = context_assembler._load_cards_index("work_x", "current", {"parent"})
        docs = {card["card_id"]: card["requirements"] for card in result}
        assert docs == {"current": "", "dependency": "dependency edition",
                        "parent": "parent edition", "unrelated": ""}
        assert "requirements" not in next(q for q in queries if "ORDER BY card_id" in q)
        document_query = next(q for q in queries if "WHERE card_id IN" in q)
        assert "'dependency'" in document_query and "'parent'" in document_query
        assert "'unrelated'" not in document_query


def test_empty_inject_queue_does_not_take_write_lock(monkeypatch):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE cards(card_id TEXT, pending_inject TEXT)")
        conn.execute("INSERT INTO cards VALUES ('card_1', '[]')")
        monkeypatch.setattr(card_db, "read_sync", lambda _work, read: read(conn))
        writes = []

        def write(_work, run):
            writes.append(True)
            return run(conn)

        monkeypatch.setattr(card_db, "write_sync", write)
        assert card_store.take_pending_inject_sync("work_x", "card_1") == []
        assert writes == []
        conn.execute("UPDATE cards SET pending_inject=?", (json.dumps(["fact"]),))
        assert card_store.take_pending_inject_sync("work_x", "card_1") == ["fact"]
        assert card_store.take_pending_inject_sync("work_x", "card_1") == []
        assert writes == [True]


@pytest.mark.asyncio
async def test_automatic_context_and_search_cannot_fill_human_context_pool(monkeypatch):
    loop = asyncio.get_running_loop()
    both_automatic_started = asyncio.Event()
    both_searches_started = asyncio.Event()
    release = threading.Event()
    lock = threading.Lock()
    counts = {"auto": 0, "search": 0}
    history = []
    monkeypatch.setattr(observe, "log_assembly", lambda **entry: history.append(entry))

    def block(lane, started):
        with lock:
            counts[lane] += 1
            if counts[lane] == 2:
                loop.call_soon_threadsafe(started.set)
        assert release.wait(5)

    def state(kind, index):
        return SimpleNamespace(source_kind=kind, work_id="work_x",
                               card_id=f"card_{index}", pair_id=f"pair-{index}")

    automatic = asyncio.gather(*(
        turn_io.context(state("goal", i), "context_io:first", block,
                        "auto", both_automatic_started) for i in range(24)
    ))
    searches = asyncio.gather(*(
        turn_io.search(block, "search", both_searches_started) for _ in range(8)
    ))
    try:
        await asyncio.wait_for(both_automatic_started.wait(), 3)
        await asyncio.wait_for(both_searches_started.wait(), 3)
        assert await asyncio.wait_for(
            turn_io.context(state("human", 99), "context_io:first", lambda: "ready"), 1
        ) == "ready"
        assert counts == {"auto": 2, "search": 2}
    finally:
        release.set()
        await asyncio.gather(automatic, searches)
    assert len(history) == 25
    assert any(entry["lane"] == "auto" and entry["ms"]["queue"] > 0 for entry in history)


def test_model_phase_timings_are_local_to_attempt_and_terminal_stays_terminal(monkeypatch):
    rows = []
    monkeypatch.setattr(observe, "_write", rows.append)
    monkeypatch.setattr(progress, "_broadcast_running", lambda *_args: None)
    trace = "concurrency-test"
    observe.call_begin(trace, work_id="work_x", card_id="card_1", seat="seat")
    try:
        phases = ("model_queued", "model_sending", "model_wait", "model_streaming")
        progress.set_stage("work_x", "card_1", "started")
        for phase in phases:
            observe.call_phase(trace, phase, endpoint_group="group-x")
            progress.update_phase("work_x", "card_1", phase)
            assert progress.get_stage("work_x", "card_1")["stage"] == phase
        observe.log_model_call(trace_id=trace)
        assert {"seat_wait_ms", "transport_send_ms", "sent_to_first_frame_ms"} <= rows[-1].keys()
        assert observe.group_inflight([
            {"endpoint_group": "group-x", "seat": "a", "phase": "model_wait", "_runner": 0},
            {"endpoint_group": "group-x", "seat": "b", "phase": "model_queued", "_runner": 3},
        ]) == [{
            "endpoint_group": "group-x", "count": 2, "seats": ["a", "b"],
            "phases": {"model_wait": 1, "model_queued": 1},
        }]
        observe.reset_attempt_timings(trace)
        assert observe._model_phase_timings(trace) == {"endpoint_group": "group-x"}
        progress.set_stage("work_x", "card_1", "done")
        progress.update_phase("work_x", "card_1", "model_streaming")
        assert progress.get_stage("work_x", "card_1")["active"] is False
    finally:
        observe.call_end(trace)
