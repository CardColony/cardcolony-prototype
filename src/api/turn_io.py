"""Bound concurrent card context and filesystem reads within a runner."""
from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial

from ..infra import observe

_HUMAN_CONTEXT = ThreadPoolExecutor(max_workers=2, thread_name_prefix="context-human")
_AUTO_CONTEXT = ThreadPoolExecutor(max_workers=2, thread_name_prefix="context-auto")
_SEARCH = ThreadPoolExecutor(max_workers=2, thread_name_prefix="file-search")


async def context(state, phase, fn, *args):
    interactive = getattr(state, "source_kind", "") == "human"
    pool = _HUMAN_CONTEXT if interactive else _AUTO_CONTEXT
    queued = time.perf_counter()

    def perform():
        started = time.perf_counter()
        try:
            return fn(*args)
        finally:
            ended = time.perf_counter()
            observe.log_assembly(
                work_id=state.work_id, card_id=state.card_id, profile="main",
                phase=phase, pair_id=state.pair_id,
                ms={"queue": (started - queued) * 1000, "read": (ended - started) * 1000},
                lane="human" if interactive else "auto",
            )

    return await asyncio.get_running_loop().run_in_executor(pool, copy_context().run, perform)


async def search(fn, *args, **kwargs):
    return await asyncio.get_running_loop().run_in_executor(
        _SEARCH, copy_context().run, partial(fn, *args, **kwargs))
