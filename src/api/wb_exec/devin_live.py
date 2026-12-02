"""Read Devin's live session rows once per process and dispatch on the card's loop."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..think_strip import strip_inline_think

logger = logging.getLogger("api.wb_exec.devin")
Event = tuple[str, dict[str, Any]]
FileIdentity = tuple[int, int, int]
_MAX_ROWS = 128
_MAX_BATCH_CHARS = 4 * 1024 * 1024
_POLL_SECONDS = 0.5


@dataclass(frozen=True)
class Watermark:
    identity: FileIdentity | None
    row_id: int = 0


def _file_identity(db: Path) -> FileIdentity:
    st = db.stat()
    return st.st_dev, st.st_ino, st.st_ctime_ns if os.name == "nt" else 0


def _connect(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.25)


def capture_watermark(db: Path) -> Watermark | None:
    """Take the high-water mark before spawning the CLI. None disables the DB feed."""
    try:
        identity = _file_identity(db)
    except FileNotFoundError:
        return Watermark(None)
    except OSError:
        return None
    try:
        with closing(_connect(db)) as conn:
            row_id, = conn.execute("SELECT COALESCE(MAX(row_id), 0) FROM message_nodes").fetchone()
        if _file_identity(db) == identity:
            return Watermark(identity, int(row_id))
    except (OSError, sqlite3.Error):
        logger.debug("[devin] 无法取得实时会话水位，使用日志和 ATIF 兜底", exc_info=True)
    return None


def _read_rows(db: Path, after: int) -> tuple[list[tuple[int, str, str]], bool]:
    rows = []
    chars = 0
    with closing(_connect(db)) as conn:
        for row_id, sid, raw in conn.execute(
            "SELECT row_id, session_id, chat_message FROM message_nodes "
            "WHERE row_id > ? ORDER BY row_id LIMIT ?", (after, _MAX_ROWS)
        ):
            rows.append((row_id, sid, raw or ""))
            chars += len(raw or "")
            if chars >= _MAX_BATCH_CHARS or len(rows) >= _MAX_ROWS:
                return rows, True
    return rows, False


def _message_events(msg: dict[str, Any]) -> list[Event]:
    role = msg.get("role")
    content = str(msg.get("content") or "")
    if role == "tool":
        return [("tool_result", {"id": str(msg.get("tool_call_id") or ""),
                                 "name": "", "ok": not bool(msg.get("is_error") or msg.get("isError")),
                                 "timestamp": msg.get("timestamp"), "summary": content})]
    if role != "assistant":
        return []
    events: list[Event] = []
    thinking = msg.get("thinking")
    if isinstance(thinking, dict) and thinking.get("thinking"):
        events.append(("thinking", {"text": str(thinking["thinking"])}))
    if content.strip():
        events.append(("text", {"text": strip_inline_think(content)}))
    calls = msg.get("tool_calls")
    for call in calls if isinstance(calls, list) else []:
        if isinstance(call, dict):
            events.append(("tool_call", {"id": str(call.get("id") or ""),
                                         "name": str(call.get("name") or ""),
                                         "timestamp": msg.get("timestamp"),
                                         "input": call.get("arguments") or {}}))
    return events


@dataclass(eq=False)
class _Watcher:
    mark: Watermark
    marker: str
    loop: asyncio.AbstractEventLoop
    callback: Callable[[str, dict], None]
    sid: str = ""
    busy: bool = False


class _Feed:
    def __init__(self, db: Path) -> None:
        self.db = db
        self._condition = threading.Condition()
        self._watchers: set[_Watcher] = set()
        self._thread: threading.Thread | None = None

    def subscribe(self, watcher: _Watcher) -> None:
        with self._condition:
            self._watchers.add(watcher)
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="devin-live", daemon=True)
                self._thread.start()
            self._condition.notify()

    def unsubscribe(self, watcher: _Watcher) -> None:
        with self._condition:
            self._watchers.discard(watcher)
            self._condition.notify()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: not self._watchers or any(not w.busy for w in self._watchers))
                if not self._watchers:
                    self._thread = None
                    return
                ready = [w for w in self._watchers if not w.busy]
            try:
                if self._poll(ready):
                    continue
            except FileNotFoundError:
                pass
            except Exception:
                logger.debug("[devin] 实时会话读取失败", exc_info=True)
            with self._condition:
                self._condition.wait_for(lambda: not self._watchers, timeout=_POLL_SECONDS)

    def _poll(self, watchers: list[_Watcher]) -> bool:
        identity = _file_identity(self.db)
        current = []
        for watcher in watchers:
            if watcher.mark.identity in (None, identity):
                current.append(watcher)
            else:
                # Old subscribers must not replay rows from a replacement database.
                self.unsubscribe(watcher)
        if not current:
            return False
        rows, more = _read_rows(self.db, min(w.mark.row_id for w in current))
        if _file_identity(self.db) != identity:
            return False

        batches: dict[_Watcher, list[Event]] = {w: [] for w in current}
        for row_id, sid, raw in rows:
            eligible = [w for w in current if row_id > w.mark.row_id and w.sid in ("", sid)]
            if not eligible or not sid:
                continue
            try:
                msg = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "user":
                first_line = str(msg.get("content") or "").partition("\n")[0].rstrip("\r")
                for watcher in eligible:
                    if not watcher.sid and first_line == watcher.marker:
                        watcher.sid = sid
                        logger.info("[devin] 认领会话 %s（增量实时事件）", sid)
                continue
            owners = [w for w in eligible if w.sid]
            if owners:
                events = _message_events(msg)
                for watcher in owners:
                    batches[watcher].extend((kind, {**payload, "session_id": sid})
                                            for kind, payload in events)

        for watcher, events in batches.items():
            last = max(watcher.mark.row_id, rows[-1][0]) if rows else watcher.mark.row_id
            watcher.mark = Watermark(identity, last)
            if not events:
                continue
            with self._condition:
                if watcher not in self._watchers:
                    continue
                # At most one queued batch per watcher. Others can keep progressing.
                watcher.busy = True
            try:
                watcher.loop.call_soon_threadsafe(self._deliver, watcher, events)
            except RuntimeError:
                self.unsubscribe(watcher)
        return more

    def _deliver(self, watcher: _Watcher, events: list[Event]) -> None:
        try:
            with self._condition:
                active = watcher in self._watchers
            if active:
                for kind, payload in events:
                    try:
                        watcher.callback(kind, payload)
                    except Exception:
                        logger.debug("[devin] 事件回调失败 %s", kind, exc_info=True)
        finally:
            with self._condition:
                watcher.busy = False
                self._condition.notify()


_feeds: dict[Path, _Feed] = {}
_feeds_lock = threading.Lock()


async def listen(db: Path, watermark: Watermark | None, marker: str,
                 callback: Callable[[str, dict], None]) -> None:
    if watermark is None:
        return
    with _feeds_lock:
        feed = _feeds.get(db)
        if feed is None:
            feed = _feeds[db] = _Feed(db)
    watcher = _Watcher(watermark, marker, asyncio.get_running_loop(), callback)
    feed.subscribe(watcher)
    try:
        await asyncio.Future()
    finally:
        feed.unsubscribe(watcher)
