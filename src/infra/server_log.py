# -*- coding: utf-8 -*-
"""服务端日志**落盘**（2026-10-26）

## 为什么

服务端日志原先只进**启动它的那个控制台** ⇒ 用户看不到 ⇒「我不知道有没有日志」
⇒ 排障只能靠猜（本轮先后猜了释放策略、事件循环堵死、快照机制…）。

⇒ web 和单进程落盘到 ``logs/server.log``，runner 与凝练各自轮转（16MB × 2）：

    type logs\\server.log -Wait        （PowerShell 实时跟）
    tail -f logs/server.log           （bash 实时跟）

覆盖：root logger（我们自己的 logger）＋ uvicorn 的 access / error / asgi。
"""
from __future__ import annotations

import logging
import os
import queue
import threading
from logging.handlers import QueueHandler, RotatingFileHandler
from pathlib import Path

#: 日志文件名（相对仓库根）。
LOG_NAME = "server.log"
#: 单文件上限 16MB，保留 2 份历史。
MAX_BYTES = 16 * 1024 * 1024
BACKUP_COUNT = 2
#: 要挂文件 handler 的 logger（"" ＝ root）。
_LOGGERS = ("", "uvicorn", "uvicorn.access", "uvicorn.error", "uvicorn.asgi")


_QUEUE_MAX = 1024


class _QueuedServerLog(QueueHandler):
    """Move file checks, writes and rotation off the serving thread."""

    def __init__(self, file_handler: RotatingFileHandler, console: list[logging.Handler]):
        super().__init__(queue.Queue(maxsize=_QUEUE_MAX))
        self.baseFilename = file_handler.baseFilename
        self.console = console
        self.dropped = 0
        self._closing = threading.Event()
        self._writer = threading.Thread(
            target=self._write, args=(file_handler,), name="server-log", daemon=True,
        )
        self._writer.start()

    def emit(self, record: logging.LogRecord) -> None:
        # QueueHandler's default error path can write to stderr on the caller.
        if self.queue.full() or self._closing.is_set():
            self.dropped += 1
            return
        try:
            self.enqueue(self.prepare(record))
        except Exception:
            self.dropped += 1

    def _write(self, file_handler: RotatingFileHandler) -> None:
        destinations = (file_handler, *self.console)
        try:
            while not self._closing.is_set() or not self.queue.empty():
                try:
                    record = self.queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                try:
                    for handler in destinations:
                        if record.levelno >= handler.level:
                            try:
                                handler.handle(record)
                            except Exception:
                                continue
                finally:
                    self.queue.task_done()
        finally:
            file_handler.close()

    def close(self) -> None:
        self._closing.set()
        self._writer.join(timeout=0.5)
        super().close()


def dropped_logs() -> int:
    handler = getattr(install_file_logging, "_handler", None)
    return handler.dropped if handler is not None else 0


def install_file_logging(repo_root: Path | str,
                         level: int = logging.INFO) -> Path | None:
    """安装本进程的轮转日志。Windows 上多个进程不能同时轮转同一文件。"""
    root = Path(repo_root)
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    role = (os.environ.get("ECO_ROLE") or "").strip().lower()
    if role == "runner":
        index = int(os.environ.get("ECO_RUNNER_INDEX") or "0")
        path = logs / f"server-runner{index}.log"
    elif role == "condense":
        path = logs / "server-condense.log"
    else:
        path = logs / LOG_NAME
    root_logger = logging.getLogger()
    existing = getattr(install_file_logging, "_handler", None)
    if existing in root_logger.handlers and existing.baseFilename == str(path):
        return path
    h = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT,
                           encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    console = [handler for handler in root_logger.handlers
               if type(handler) is logging.StreamHandler]
    if existing in root_logger.handlers:
        console.extend(existing.console)
        for name in _LOGGERS:
            logging.getLogger(name).removeHandler(existing)
        existing.close()
    for handler in console:
        root_logger.removeHandler(handler)
    queued = _QueuedServerLog(h, console)
    root_logger.addHandler(queued)
    root_logger.setLevel(level)
    for name in _LOGGERS[1:]:
        logger = logging.getLogger(name)
        if not logger.propagate:
            logger.addHandler(queued)
    install_file_logging._handler = queued
    return path
