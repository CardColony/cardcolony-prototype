"""Harness 提醒所用的真实工具与派工事实。"""
from __future__ import annotations

from typing import Any

_DISPATCH_ACCEPTED = {
    "create_worker_card": "started",
    "create_ui_card": "started",
    "continue_task": "ignited",
    "direct": "delivered",
}
DISPATCH_TOOLS = frozenset(_DISPATCH_ACCEPTED)


def dispatch_target(tool: str, data: dict, cards: dict) -> str:
    """只认已接纳的执行派工，建卡、落信或失败各自有独立含义。"""
    target = str(data.get("card_id") or "")
    flag = _DISPATCH_ACCEPTED.get(tool)
    if not flag or data.get(flag) is not True:
        return ""
    if tool == "direct" and (cards.get(target) or {}).get("card_type") not in ("worker", "ui"):
        return ""
    return target


def validate(spec: Any, path: str) -> list[str]:
    if not isinstance(spec, dict) or spec.get("pattern") not in (
            "investigation", "execution_polling"):
        return [f"{path}: pattern 须为 investigation 或 execution_polling"]
    rounds = spec.get("rounds")
    if type(rounds) is not int or rounds < 2:
        return [f"{path}: rounds 至少为 2"]
    if spec["pattern"] == "investigation":
        tools = spec.get("tools")
        if not isinstance(tools, list) or not tools or not all(
                isinstance(tool, str) and tool for tool in tools):
            return [f"{path}: tools 须为非空工具名列表"]
    return []


def _tools(hop: dict) -> list[str]:
    tools = hop.get("executed_tools")
    if (not isinstance(tools, list) or hop.get("aborted") or hop.get("failed")
            or hop.get("executor_attempts") != len(tools)):
        return []
    return tools


def _poll_target(hop: dict) -> str:
    tools = _tools(hop)
    reads = hop.get("status_reads") or []
    if (not tools or not isinstance(reads, list) or len(reads) != len(tools)
            or set(tools) != {"read_card"} or len(set(reads)) != 1):
        return ""
    return str(reads[0])


def _has_report(store: Any, work_id: str, card: str, target: str,
                dispatch: dict) -> bool:
    started = dispatch.get("started_at") or dispatch["_t"]
    reports = store.query(
        work_id, types=("worker_done", "msg_report"), card=card,
        from_=target, since=started)
    task_id = str(dispatch.get("task_id") or "")
    for fact in reports:
        linked = str(fact.get("dispatch_task_id") or fact.get("reply_to") or "")
        if task_id and linked and task_id != linked:
            continue
        if (fact["type"] == "worker_done" or fact.get("kind") in ("done", "completed")
                or fact.get("task_outcome") in ("completed", "blocked", "failed")):
            return True
    return False


def match(spec: dict, ctx: dict) -> dict[str, Any]:
    """从持久事实取最近的模型回合。启动补账没有当轮触发，不发送提醒。"""
    trigger = ctx.get("trigger_data") or {}
    if trigger.get("type") != "hop_accounting":
        return {}
    tools = _tools(trigger)
    identity = (trigger.get("pair_id"), trigger.get("round"))
    if not tools or not identity[0] or not isinstance(identity[1], int) or identity[1] < 1:
        return {}
    investigation = spec["pattern"] == "investigation"
    allowed = set(spec.get("tools") or [])
    target = "" if investigation else _poll_target(trigger)
    if not (set(tools) <= allowed if investigation else target):
        return {}

    from . import fact_store

    store = fact_store.store()
    work_id, card = ctx["work_id"], ctx["card_id"]
    count = spec["rounds"]
    # 一次自然回合通常有「读取 + 空手收口」两跳。收口本身不会打断查状态。
    limit = count + 1 if investigation else 2 * (count + 1)
    hops = store.query(work_id, types=("hop_accounting",), card=card,
                       newest_first=True, limit=limit)
    if not hops or hops[0]["seq"] != trigger["seq"]:
        return {}
    previous = set()
    streak = []
    for hop in hops:
        key = (hop.get("pair_id"), hop.get("round"))
        if not all(key):
            break
        if key in previous:
            continue
        previous.add(key)
        if investigation:
            observed = _tools(hop)
            if (key != (identity[0], identity[1] - len(streak))
                    or not observed or not set(observed) <= allowed):
                break
        else:
            if (hop.get("executor_attempts") == 0 and hop.get("executed_tools") == []
                    and not hop.get("aborted") and not hop.get("failed")):
                continue
            if _poll_target(hop) != target:
                break
        streak.append(hop)
        if len(streak) > count:
            break
    if len(streak) < count:
        return {}
    if investigation:
        return {"activity_rounds": count} if len(streak) == count else {}

    dispatches = store.query(
        work_id, types=("execution_dispatched",), card=card,
        where={"target": target}, limit=1)
    if not dispatches:
        return {}
    dispatch = dispatches[0]
    if (dispatch["_t"] is None or sum(h["seq"] > dispatch["seq"] for h in streak) != count
            or _has_report(store, work_id, card, target, dispatch)):
        return {}
    if not dispatch.get("dispatch_ref"):
        return {}
    return {"execution_card": target, "dispatch_identity": dispatch["dispatch_ref"]}
