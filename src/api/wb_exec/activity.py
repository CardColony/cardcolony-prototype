"""Translate executor tool receipts into facts a supervising card can read."""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime
import math
import ntpath
import re
import time
from typing import Any

from ...infra import execution_activity


_WRITERS = {"edit", "write", "edit_file", "write_file", "apply_patch", "multiedit",
            "replace_in_file", "str_replace_editor"}


def source_time(value: Any) -> float | None:
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            value = parsed.timestamp() if parsed.tzinfo is not None else None
        if type(value) in (int, float):
            if value > 1e12:
                value /= 1000
            if math.isfinite(value) and 946684800 < value <= time.time() + 60:
                return value
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _field(obj: Any, *keys: str) -> str:
    if isinstance(obj, dict):
        for key in keys:
            if isinstance(value := obj.get(key), str) and value:
                return value
    return ""


def _target(args: Any) -> str:
    return _field(args, "filePath", "file_path", "filepath", "path")


def _diff_changed(diff: Any) -> bool:
    if not isinstance(diff, str):
        return False
    # Git/unified diff headers alone do not represent a change.
    return re.search(r"(?m)^[+-](?![+-]{2} )", diff[:16384]) is not None


def _different(obj: dict) -> bool:
    for before, after in (("oldText", "newText"), ("before", "after")):
        if before in obj and after in obj:
            old, new = obj[before], obj[after]
            return ((old is None or isinstance(old, str))
                    and (new is None or isinstance(new, str)) and old != new)
    return False


def _changed_paths(meta: Any) -> list[str]:
    if not isinstance(meta, dict) or meta.get("changed") is False:
        return []
    entries = meta.get("files") or meta.get("changes") or [meta.get("filediff") or meta]
    if not isinstance(entries, list):
        return []
    paths = []
    for item in entries[:32]:
        if not isinstance(item, dict) or item.get("changed") is False:
            continue
        path = _target(item) or _field(item, "file")
        if path and (item.get("changed") is True or _different(item)
                     or _diff_changed(item.get("patch") or item.get("diff"))
                     or any(type(item.get(k)) is int and item[k] > 0
                            for k in ("additions", "deletions"))
                     or item.get("status") in ("added", "deleted", "renamed")):
            paths.append(path)
    return paths


def opencode_paths(tool: str, state: dict) -> list[str]:
    if state.get("status") != "completed" or tool not in _WRITERS:
        return []
    meta = state.get("metadata")
    paths = _changed_paths(meta)
    if paths or not isinstance(meta, dict):
        return paths
    path = _target(meta) or _target(state.get("input"))
    output = str(state.get("output") or "")[:256].lstrip()
    written = (tool == "write" and meta.get("changed") is not False
               and (meta.get("exists") is False
                    or (meta.get("exists") is True and output.startswith("Wrote file successfully."))))
    if path and (_diff_changed(meta.get("diff")) or written):
        return [path]
    return []


def acp_paths(update: dict) -> list[str]:
    output = update.get("rawOutput")
    if isinstance(output, dict) and (output.get("isError") is True or output.get("ok") is False
                                     or output.get("changed") is False):
        return []
    paths = _changed_paths(output)
    content = update.get("content")
    if isinstance(content, list):
        paths.extend(_target(item) for item in content[:32] if isinstance(item, dict)
                     and item.get("type") == "diff" and _different(item))
    return paths


def cc_paths(tool: str, payload: dict) -> list[str]:
    if tool not in _WRITERS or payload.get("status") != "completed" or payload.get("is_error"):
        return []
    change = payload.get("change")
    paths = _changed_paths(change)
    if paths or (isinstance(change, dict) and change.get("changed") is False):
        return paths
    # These built-ins emit tool_completed after the write. tool_errored is separate.
    # The correlated native input supplies the target when no diff was attached.
    path = _target(payload.get("input"))
    if tool in ("write", "edit") and payload.get("native_completion") and path:
        output = str(payload.get("output") or "")[:256].strip().lower()
        if not output.startswith(("no change", "no edit", "unchanged", "error", "failed")):
            return [path]
    return []


def devin_paths(tool: str, args: Any, result: str) -> list[str]:
    """Recognize Devin's built-in edit/write receipt, including the echoed path."""
    path = _target(args)
    if not path or tool not in {"edit", "write"} or not result:
        return []
    first = result[:4096].partition("\n")[0].strip()
    match = re.fullmatch(r"The file (.+?) has been updated\.(?: Here's .*)?", first)
    if match is None and tool == "write":
        match = re.fullmatch(r"File created successfully at: (.+)", first)
    if match and ntpath.normpath(match[1]) == ntpath.normpath(path):
        return [path]
    return []


class ToolActivity:
    """A single delegated run. Transition a source call at most once per slot."""

    def __init__(self) -> None:
        self.calls: OrderedDict[tuple[str, str, str], dict] = OrderedDict()

    def call(self, source: str, session: str, call_id: str, name: str = "",
             args: Any = None, at: Any = None) -> dict | None:
        if not source or not session or not call_id:
            return None
        key = source, session, call_id
        if key not in self.calls:
            if not name:
                return None
            self.calls[key] = {"tool": name, "input": {"file_path": _target(args)[:1024]}, "time": at,
                               "received_at": time.time()}
            if len(self.calls) > 1024:
                self.calls.popitem(last=False)
        return self.calls[key]

    def record(self, state: Any, source: str, session: str, call_id: str, slot: str,
               at: Any = None, *, paths: list[str] | None = None, historical: bool = False,
               evidence: str = "", observed_at: float | None = None) -> dict | None:
        call = self.call(source, session, call_id)
        run_id = getattr(state, "pair_id", "")
        if call is None or not run_id or slot in call:
            return None
        if paths is not None:
            paths = list(dict.fromkeys(p for p in paths if p and len(p) <= 1024
                                       and not any(c in p for c in "\r\n\x00")))[:8]
            if not paths:
                return None
        recorded_at = source_time(at)
        if historical and recorded_at is None:
            return None
        receipt = {"timestamp": recorded_at or observed_at or time.time(),
                   "clock": "source" if recorded_at else "observed",
                   "run_id": run_id, "round": state.rounds, "executor": source,
                   "session_id": session[:256], "tool_call_id": call_id[:256],
                   "tool": call["tool"][:160], "evidence": evidence, "historical": historical}
        if paths is not None:
            receipt["paths"] = paths
        execution_activity.publish(state.work_id, state.card_id, slot, receipt)
        call[slot] = receipt
        # Large submitted patches and command output never enter the snapshot.
        if slot == "last_file_edit":
            call["input"] = None
        return receipt
