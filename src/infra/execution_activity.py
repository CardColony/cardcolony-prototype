"""Two recent execution receipts per card. Disk writes belong to a child process."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import logging
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any

from ..storage.works_root import BASE_DIR


logger = logging.getLogger(__name__)
_SLOTS = ("last_tool", "last_file_edit")
_LIMIT = 2048
_SCHEMA = """
CREATE TABLE IF NOT EXISTS activity (
    card TEXT NOT NULL, slot TEXT NOT NULL, ts REAL NOT NULL, receipt TEXT NOT NULL,
    PRIMARY KEY (card, slot)
)
"""
_UPSERT = """
INSERT INTO activity VALUES (?, ?, ?, ?)
ON CONFLICT(card, slot) DO UPDATE SET ts=excluded.ts, receipt=excluded.receipt
WHERE excluded.ts > activity.ts
"""


def _db(root: Path, work: str) -> Path:
    if not re.fullmatch(r"work_[A-Za-z0-9_-]+", work):
        raise ValueError("invalid work id")
    return root / work / "execution_activity.sqlite3"


def _save(root: Path, rows: list[dict[str, Any]]) -> list[str]:
    by_work: dict[str, list[tuple]] = {}
    for row in rows:
        work = row["work"]
        by_work.setdefault(work, []).append((row["card"], row["slot"], row["ts"],
                                             json.dumps(row["receipt"], ensure_ascii=True)))
    failed = []
    for work, values in by_work.items():
        path = _db(root, work)
        if not path.parent.is_dir():
            # The work may have been deleted while the batch was queued.
            continue
        try:
            conn = sqlite3.connect(path, timeout=0.15)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                with conn:
                    conn.execute(_SCHEMA)
                    conn.executemany(_UPSERT, values)
            finally:
                conn.close()
        except (OSError, sqlite3.Error):
            failed.append(work)
    return failed


def _writer(root: Path) -> None:
    for line in sys.stdin.buffer:
        failed = _save(root, json.loads(line))
        sys.stdout.buffer.write(json.dumps(failed).encode("ascii") + b"\n")
        sys.stdout.buffer.flush()


class ActivitySink:
    """Coalesce by work/card/slot. The model loop never waits for the pipe or disk."""

    def __init__(self, root: Path):
        self.root = root
        self.pending: OrderedDict[tuple[str, str, str], dict] = OrderedDict()
        self.recent: OrderedDict[tuple[str, str, str], dict] = OrderedDict()
        self.task: asyncio.Task | None = None
        self.child: subprocess.Popen | None = None
        self.last_failure = 0.0

    def publish(self, work: str, card: str, slot: str, receipt: dict) -> None:
        if slot not in _SLOTS or not card or not re.fullmatch(r"work_[A-Za-z0-9_-]+", work):
            return
        key = work, card, slot
        ts = receipt["timestamp"]
        if key in self.recent and self.recent[key]["timestamp"] >= ts:
            return
        self.recent[key] = receipt
        self.recent.move_to_end(key)
        if len(self.recent) > _LIMIT:
            self.recent.popitem(last=False)
        self.pending[key] = {"work": work, "card": card, "slot": slot, "ts": ts,
                             "receipt": receipt}
        self.pending.move_to_end(key)
        if len(self.pending) > _LIMIT:
            self.pending.popitem(last=False)
        if self.task is None or self.task.done():
            self.task = asyncio.get_running_loop().create_task(self._drain())

    async def _drain(self) -> None:
        while self.pending:
            await asyncio.sleep(0.12)
            batch = dict(list(self.pending.items())[:64])
            try:
                failed = await asyncio.to_thread(self._exchange, list(batch.values()))
            except (OSError, ValueError) as exc:
                logger.warning("execution activity pipe unavailable: %s", exc)
                await asyncio.sleep(1)
                continue
            for key, row in batch.items():
                if self.pending.get(key) is row:
                    if key[0] in failed:
                        self.pending.move_to_end(key)
                    else:
                        del self.pending[key]
            now = asyncio.get_running_loop().time()
            if failed and now - self.last_failure > 10:
                self.last_failure = now
                logger.warning("execution activity disk pending for %s", sorted(failed))

    def _exchange(self, batch: list[dict]) -> set[str]:
        if self.child is None or self.child.poll() is not None:
            self.child = subprocess.Popen(
                [sys.executable, "-m", "src.infra.execution_activity", str(self.root)],
                cwd=BASE_DIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        payload = json.dumps(batch, ensure_ascii=True).encode("ascii")
        self.child.stdin.write(payload + b"\n")
        self.child.stdin.flush()
        return set(json.loads(self.child.stdout.readline()))

    async def close(self) -> None:
        if self.task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 2)
            except TimeoutError:
                return
        if self.child is not None:
            await asyncio.to_thread(self.child.communicate, timeout=2)


_sink: ActivitySink | None = None
_reads: set[asyncio.Task] = set()


def _root() -> Path:
    from ..storage.work_store import WORKS_DIR
    return Path(WORKS_DIR)


def publish(work: str, card: str, slot: str, receipt: dict) -> None:
    global _sink
    root = _root()
    if _sink is None or _sink.root != root:
        _sink = ActivitySink(root)
    _sink.publish(work, card, slot, receipt)


def _read(root: Path, work: str, card: str) -> dict[str, dict]:
    path = _db(root, work)
    if not path.is_file():
        return {}
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.08)
    try:
        return {slot: json.loads(receipt) for slot, receipt in conn.execute(
            "SELECT slot,receipt FROM activity WHERE card=?", (card,))}
    except sqlite3.OperationalError as exc:
        # A new file can be visible before the writer commits its first batch.
        if str(exc) != "no such table: activity":
            raise
        return {}
    finally:
        conn.close()


async def read(work: str, card: str) -> dict:
    """Read at most two indexed rows, with bounded work even if the disk stalls."""
    rows: dict[str, dict] = {}
    status = "available"
    root = _root()
    if len(_reads) < 4:
        query = asyncio.create_task(asyncio.to_thread(_read, root, work, card))
        _reads.add(query)

        def finished(task: asyncio.Task) -> None:
            _reads.discard(task)
            if not task.cancelled():
                task.exception()

        query.add_done_callback(finished)
        try:
            rows = await asyncio.wait_for(asyncio.shield(query), 0.12)
        except (OSError, ValueError, sqlite3.Error, TimeoutError):
            status = "unavailable"
    else:
        status = "unavailable"
    if _sink is not None and _sink.root == root:
        for slot in _SLOTS:
            recent = _sink.recent.get((work, card, slot))
            if recent and recent["timestamp"] > rows.get(slot, {}).get("timestamp", 0):
                rows[slot] = recent
    now = time.time()
    return {"status": status, **{
        slot: {**rows[slot], "age_seconds": max(0, int(now - rows[slot]["timestamp"]))}
        if slot in rows else None for slot in _SLOTS
    }}


if __name__ == "__main__":
    _writer(Path(sys.argv[1]))
