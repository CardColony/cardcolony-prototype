"""续轮驱动 —— 对应 ``goal-round-driver/src/index.ts``（445 行，逐条移植）。

**这是"自动模式会不断唤醒"的机制本体。** 原版的核心不是"回合尾部的顺序调用"，
而是：

    ctx.on('agent/status', ({status}) => { if (status === 'idle') requestDrive(state) })

任何一次回到空闲（正常收口 / 出错 / 被取消）都会重新评估"要不要再起一轮"。
我们这里把"回合结束"映射成 ``notify_idle(work, card, outcome)``，由
``routes._run_message`` 在 **finally 里、互斥体释放之后** 调用——三条路径全覆盖。

逐条对应：
- ``drive``：active + armed + 有轮次预算 ⇒ 预留 round = roundsStarted+1
- 轮次耗尽 ⇒ ``block(code='round-limit')``
- 排队失败 ⇒ ``block(code='queue-failed')``
- 回合出错 ⇒ ``disarm``
- 回合被取消：attempt 已 claim/admitted ⇒ **pause**（不能自动重启），否则 disarm
- 人插话 ⇒ ``competing_queued``，自动轮让位；该回合 idle 时清掉
- 装载时不继承任何自动权威 ⇒ 全部 disarmed（activation 本来就不落盘）
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .prompt import render_goal_round_prompt
from .runtime import GoalError
from .service import get_service
from .types import GoalMessageSource

logger = logging.getLogger(__name__)


@dataclass
class RoundAttempt:
    """一次已预留、可能还在队列里的续轮（原版 ``RoundAttempt``）。"""

    goal_id: str
    revision: int
    round: int
    content: str
    phase: str = "queued"       # queued | claimed | admitted
    cancelled: bool = False
    stale: bool = False
    wait_ids: tuple[str, ...] = ()
    model_started: bool = False

    def matches(self, source: dict[str, Any]) -> bool:
        return (source.get("goalId"), source.get("revision"), source.get("round")) == (
            self.goal_id, self.revision, self.round)


@dataclass
class DriverState:
    """单个 (work, card) 的进程内调度状态（原版 ``DriverState``）。"""

    attempt: Optional[RoundAttempt] = None
    competing_queued: bool = False
    needs_checkpoint: bool = False
    requested: bool = False
    run: Optional[asyncio.Task] = None
    stopping: bool = False
    wait_timer: asyncio.TimerHandle | None = None


_states: dict[tuple[str, str], DriverState] = {}


def _state_for(work_id: str, card_id: str) -> DriverState:
    key = (work_id, card_id)
    st = _states.get(key)
    if st is None:
        st = DriverState()
        _states[key] = st
    return st


def state_of(work_id: str, card_id: str) -> DriverState:
    return _state_for(work_id, card_id)


# ---------------------------------------------------------------- 取消 / 出错
def disarm(work_id: str, card_id: str) -> None:
    """撤掉本卡的进程内续轮权威（原版 ``disarm``，不改 durable phase）。"""
    st = _state_for(work_id, card_id)
    st.attempt = None
    st.requested = False
    if st.wait_timer is not None:
        st.wait_timer.cancel()
        st.wait_timer = None
    try:
        asyncio.get_running_loop().create_task(get_service().disarm(work_id, card_id))
    except RuntimeError:
        pass


def notify_human_input(work_id: str, card_id: str) -> None:
    """人类消息进入 ⇒ 自动轮让位（原版 ``agent/inbox/inserted`` 的 competingQueued）。"""
    st = _state_for(work_id, card_id)
    st.competing_queued = True
    if st.attempt is not None and st.attempt.phase == "queued":
        st.attempt.stale = True


# ---------------------------------------------------------------- 回合结束（idle 事件）
def notify_idle(work_id: str, card_id: str, outcome: str = "ok", *,
                source: Optional[dict[str, Any]] = None) -> None:
    """**回合结束事件**：成功/出错/取消三条路径都走这里。

    ``outcome``：``ok`` / ``error`` / ``aborted`` / ``max-tokens``。
    """
    st = _state_for(work_id, card_id)
    st.competing_queued = False
    if outcome in ("aborted", "error", "max-tokens"):
        from ..api import control
        if control.is_halted(work_id, card_id) is not None:
            st.attempt = None
            st.requested = False
            if st.wait_timer is not None:
                st.wait_timer.cancel()
                st.wait_timer = None
            return
    if outcome in ("error", "max-tokens"):
        # 原版：agent/error 与 turn/end(max-tokens) 都 ⇒ disarm（异常结果不自动重试）
        logger.warning("[goal] 回合异常/截断，撤销续轮 card=%s outcome=%s", card_id, outcome)
        disarm(work_id, card_id)
        from . import shadow_eval
        shadow_eval.note(work_id, card_id, "disarm:outcome", outcome=outcome)
        return
    if outcome == "aborted":
        attempt = st.attempt
        if attempt is not None and attempt.phase in ("claimed", "admitted"):
            attempt.cancelled = True
            asyncio.get_running_loop().create_task(_pause_cancelled(work_id, card_id))
            from . import shadow_eval
            shadow_eval.note(work_id, card_id, "pause:aborted", outcome=outcome)
        else:
            disarm(work_id, card_id)
            from . import shadow_eval
            shadow_eval.note(work_id, card_id, "disarm:aborted", outcome=outcome)
        return
    from . import wait_store
    if wait_store.enabled(work_id) and st.attempt is not None and (
            st.attempt.stale or st.attempt.matches(source or {})):
        st.attempt = None
    request_drive(work_id, card_id)


async def _pause_cancelled(work_id: str, card_id: str) -> None:
    """取消的那一轮 ⇒ pause 目标，防止它被自动重启（原版 idle 检查点里的 pause）。"""
    st = _state_for(work_id, card_id)
    attempt = st.attempt
    st.attempt = None
    service = get_service()
    try:
        goal = await service.get(work_id, card_id)
        if goal is None or goal.phase != "active":
            return
        if attempt is not None and (goal.id != attempt.goal_id or goal.revision != attempt.revision):
            return
        await service.pause(work_id, card_id, goal.ref())
        logger.info("[goal] 取消后已 pause card=%s round=%s", card_id, attempt.round if attempt else "?")
    except GoalError as exc:
        logger.warning("[goal] 取消后 pause 失败（改为 disarm）card=%s: %s", card_id, exc)
        await service.disarm(work_id, card_id)


# ---------------------------------------------------------------- 驱动
def request_drive(work_id: str, card_id: str) -> None:
    """合并触发：同一卡同一时刻只跑一个驱动协程（原版 ``requestDrive``）。"""
    st = _state_for(work_id, card_id)
    if st.stopping:
        return
    st.requested = True
    if st.run is not None and not st.run.done():
        return
    try:
        st.run = asyncio.get_running_loop().create_task(_run_loop(work_id, card_id, st))
    except RuntimeError:
        st.run = None


async def _run_loop(work_id: str, card_id: str, st: DriverState) -> None:
    try:
        while st.requested and not st.stopping:
            st.requested = False
            try:
                await drive(work_id, card_id, st)
            except Exception as exc:  # noqa: BLE001 驱动失败 ⇒ disarm（原版同）
                logger.warning("[goal] 驱动异常，撤销续轮 card=%s: %s", card_id, exc)
                await get_service().disarm(work_id, card_id)
    finally:
        st.run = None
        if st.requested and not st.stopping:
            request_drive(work_id, card_id)


def _yield_to_children(work_id: str, card_id: str,
                       skip: frozenset[str] = frozenset()) -> bool:
    """**我们的层，不在原版 goal 包里**：有未终止子卡 ⇒ 父卡让位。

    原版用 subagent family 表达父子（子 agent 在一次工具调用里阻塞返回），
    我们的卡树是"建完子卡就结束回合、等回报"，所以必须在这里显式让位；
    否则父卡的 goal 是 active+armed，驱动会一直给它续轮，与子卡抢。

    [independent 豁免 2026-11-20 · 验收修] ``skip`` 里是被「独立等待」覆盖
    的子卡——模型声明过「它的回执我不拦着等，我还有独立活」⇒ 该子卡在跑
    不再让位（没豁免的子卡照旧，串行约束一条不松）。
    """
    try:
        from ..api import auto_driver
        return any(c not in skip
                   for c in auto_driver.active_children(work_id, card_id))
    except Exception:  # noqa: BLE001 判不出来就不让位（宁可按原版跑）
        return False


def _auto_enabled(work_id: str, card_id: str) -> bool:
    """该卡此刻是否开着自动模式（``cards.auto_mode``，**用户开关**）。

    [停止失效修复 2026-10-24 · 用户实测「开了自动模式就停不下来，切回手动也停不住」]
    迁到 goal 包时丢了这道闸：原 ``auto_driver.will_continue`` 第一句就是
    ``if not is_auto(meta): return False``，而 ``goal.driver.drive`` 只看
    ``goal.phase`` / ``goal.activation``——**完全不看 auto_mode**。
    于是用户把开关关掉，goal 仍是 active+armed，驱动照旧续轮，再也停不下来。

    读不到 meta ⇒ 返回 False（**宁停不停不住**）：停不下来的代价远大于少续一轮。
    """
    try:
        from ..storage import card_store
        return bool((card_store._meta_of(work_id, card_id) or {}).get("auto_mode"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[goal] 读 auto_mode 失败，按关闭处理 card=%s: %s", card_id, exc)
        return False


async def drive(work_id: str, card_id: str, st: Optional[DriverState] = None) -> None:
    """空闲检查点：有 active+armed 目标且还有预算 ⇒ 预留下一轮。"""
    st = st or _state_for(work_id, card_id)
    if st.stopping or st.competing_queued:
        return
    # [旁路对照 2026-11-20] 每个决策出口落一条影子记录（现行决定＋候选
    # 判断＋现场签名）——只记结果，不改任何行为。
    from . import shadow_eval, wait_store
    if st.wait_timer is not None:
        st.wait_timer.cancel()
        st.wait_timer = None
    # [停止失效修复 2026-10-24] 用户开关优先：auto_mode 关掉就不驱动。
    # 位置在 goal 判定**之前**——开关关掉时连 goal 都不用读。
    if not _auto_enabled(work_id, card_id):
        logger.debug("[goal] auto_mode 已关，不驱动 card=%s", card_id)
        shadow_eval.note(work_id, card_id, "skip:auto_off")
        return
    from ..api import control
    if control.is_halted(work_id, card_id) is not None:
        shadow_eval.note(work_id, card_id, "hold:halted")
        return
    service = get_service()
    goal = await service.get(work_id, card_id)
    if goal is None or goal.phase != "active" or goal.activation != "armed":
        logger.debug("[goal] drive 跳过 card=%s goal=%s", card_id,
                     None if goal is None else (goal.phase, goal.activation))
        shadow_eval.note(work_id, card_id, "skip:goal_inactive")
        return
    if goal.rounds_started >= goal.max_goal_rounds:
        await service.block(work_id, card_id, goal.ref(), "round-limit",
                            f"Goal reached its configured limit of {goal.max_goal_rounds} rounds.")
        shadow_eval.note(work_id, card_id, "block:round-limit", goal=goal)
        return
    eligible = []
    free_sources = frozenset()
    if wait_store.enabled(work_id):
        from ..api import serial_gate
        from ..storage import session_facade
        if st.attempt is not None or session_facade.turn_holder(work_id, card_id):
            return
        try:
            gate = wait_store.blocking_waits(work_id, card_id, goal_id=goal.id,
                                             revision=goal.revision)
        except Exception:
            logger.warning("[goal] 等待账读失败 card=%s", card_id, exc_info=True)
            shadow_eval.note(work_id, card_id, "hold:wait_store_unavailable", goal=goal)
            serial_gate.release(work_id, card_id)
            return
        eligible = gate["ready"] + [wait for wait in gate["waiting_but_free"]
                                    if not wait.get("independent_started")]
        free_sources = frozenset(str(wait["from"]) for wait in
                                 gate["ready"] + gate["waiting_but_free"])
        deadlines = [w["deadline_at"] for w in gate["held"]
                     if w.get("mode") == "dispatch" and w.get("deadline_at") is not None]
        if deadlines:
            st.wait_timer = asyncio.get_running_loop().call_later(
                max(0.0, min(deadlines) - time.time()), request_drive, work_id, card_id)
        if gate["held"] and not eligible:
            shadow_eval.note(work_id, card_id, "hold:waiting", goal=goal)
            serial_gate.release(work_id, card_id)
            return
        if gate["resumed"] and not eligible:
            shadow_eval.note(work_id, card_id, "hold:no_new_work", goal=goal)
            serial_gate.release(work_id, card_id)
            return
    if _yield_to_children(work_id, card_id, skip=free_sources):
        shadow_eval.note(work_id, card_id, "yield_children", goal=goal)
        return

    round_no = goal.rounds_started + 1
    # [goal 变卡面区域 2026-10-28 · 用户令] **只认卡面上那段文字为目标**：
    # 内容从卡的 goal 字段取（它就是卡面 goal 区），不再用 goal 域里 fold 出来的
    # 副本。两份并存时以卡面为准——否则"父卡/用户改了卡面目标，续轮还在念旧目标"。
    _obj = ""
    try:
        from ..storage import card_store
        _obj = str((card_store._meta_of(work_id, card_id) or {}).get("goal") or "").strip()
    except Exception as exc:  # noqa: BLE001 读不到卡面就退回 goal 域副本
        logger.warning("[goal] 读卡面目标失败 card=%s: %s", card_id, exc)
    # [goal 变卡面区域 2026-10-28] **卡面没目标 ⇒ 不驱动**。
    # 目标已经是卡面上的一块了，空着就是"没有目标"——此时续轮只会念一段空目标、
    # 白烧一轮。这条也顺手把「清空 goal 就等于停掉自动模式」变成结构事实，
    # 不需要再靠 pause/clear 去同步状态机。
    if not _obj:
        logger.debug("[goal] 卡面 goal 为空，不驱动 card=%s", card_id)
        shadow_eval.note(work_id, card_id, "skip:no_objective", goal=goal)
        return
    content = render_goal_round_prompt(goal, round_no, objective=_obj)
    for wait in eligible:
        if wait.get("mode") != "dispatch" or not wait.get("satisfied"):
            continue
        result = wait["satisfied"]
        outcome = {"completed": "子卡已交付，请验收", "blocked": "子任务已阻塞",
                   "failed": "子任务失败", "stalled": "子任务执行已停止",
                   "timeout": "等候到期，结果未确认"}[result["outcome"]]
        if wait.get("child_goal_id") and result["outcome"] == "completed" and not result.get("by_msg"):
            outcome = "子卡目标已结束，请查验产物"
        evidence = result.get("by_msg") or result.get("reason") or ""
        content += (f"\n\n〔系统等待回执〕{wait['from']} 的派工 {wait['task_id']}："
                    f"{outcome}。{evidence}")
    source = GoalMessageSource(goal_id=goal.id, revision=goal.revision, round=round_no)
    st.attempt = RoundAttempt(goal_id=goal.id, revision=goal.revision, round=round_no,
                              content=content, phase="queued",
                              wait_ids=tuple(wait["wait_id"] for wait in eligible))
    try:
        shadow_eval.note(work_id, card_id, "spawn", goal=goal,
                         detail=f"round={round_no}")
        await _spawn_goal_round(work_id, card_id, content, source)
    except Exception as exc:  # noqa: BLE001 排队失败 ⇒ block(queue-failed)
        st.attempt = None
        logger.warning("[goal] 续轮排队失败 card=%s round=%s: %s", card_id, round_no, exc)
        latest = await service.get(work_id, card_id)
        if latest is not None and latest.phase == "active" and latest.id == goal.id:
            await service.block(work_id, card_id, latest.ref(), "queue-failed",
                                f"Could not queue goal round {round_no}: {exc}")


async def _spawn_goal_round(work_id: str, card_id: str, content: str,
                            source: GoalMessageSource) -> None:
    """起一轮：与人类回合同一条链路，只多了 ``source``（原版 ``Agent.followup``）。"""
    from ..api import message_runner
    from ..api import routes as _routes
    from ..storage import event_log
    from . import wait_store

    # [轮次脱钩 2026-10-20] 先把这一轮记进事件流（几十字节），再起轮。
    # 会话里**一个字都不写**：目标/目标态/已跑轮次已由 system prompt 的
    # 「自动模式·目标」区每轮渲染，塞进会话只会逐轮累积同一份文案
    # （实测 card_005 41 轮 = 30KB 重复目标）。
    await event_log.append(work_id, card_id, {
        "run_id": "", "round": 0, "type": "goal_round",
        "data": {"goalId": source.goal_id, "revision": source.revision,
                 "round": source.round},
    })
    source_data = source.as_json()
    turn = _routes._run_message(
        work_id, card_id, content, None, append_user=False, source=source_data)
    if wait_store.enabled(work_id):
        owner_attempt = _state_for(work_id, card_id).attempt

        async def run_pilot_turn():
            try:
                return await turn
            finally:
                st = _state_for(work_id, card_id)
                if st.attempt is owner_attempt:
                    st.attempt = None
        message_runner._spawn_tracked(run_pilot_turn(), work_id=work_id, card_id=card_id)
    else:
        message_runner._spawn_tracked(turn)
    print(f"[goal] 续轮已排队 card={card_id} round={source.round}", flush=True)


# ---------------------------------------------------------------- 回合入口校验
def validate_reservation(work_id: str, card_id: str,
                         source: dict[str, Any]) -> tuple[bool, str]:
    """回合**进入模型之前**校验：这一轮还是不是当前那一轮（原版 pre-step）。

    返回 ``(ok, reason)``；``ok=False`` 时调用方必须**不调模型**、直接结束回合。
    """
    st = _state_for(work_id, card_id)
    attempt = st.attempt
    why = ""
    if attempt is None:
        why = "no reservation"
    elif attempt.phase not in ("queued", "claimed"):
        why = f"attempt phase {attempt.phase}"
    elif attempt.stale or attempt.cancelled:
        why = "stale or cancelled"
    elif not attempt.matches(source):
        why = "reservation mismatch"
    elif not _auto_enabled(work_id, card_id):
        why = "auto mode disabled"
    if why:
        # [意图与实际分账 2026-11-20] 预约没兑现成模型请求——与 spawn
        # 意图分开记（等待期新增模型请求=实际请求，不含被丢的意图）。
        from . import shadow_eval
        shadow_eval.note(work_id, card_id, "intent_dropped", detail=why)
        return False, why
    return True, ""


def mark_admitted(work_id: str, card_id: str, source: dict[str, Any]) -> None:
    """消息被接纳（已落 user_message 事件）⇒ attempt 进入 admitted。"""
    st = _state_for(work_id, card_id)
    attempt = st.attempt
    if attempt is not None and attempt.matches(source):
        attempt.phase = "admitted"


def accept_model_request(work_id: str, card_id: str, source: dict[str, Any]) -> None:
    """试点续轮在首个模型请求前消费本次选中的回执或独立待办。"""
    from . import wait_store
    if not wait_store.enabled(work_id) or source.get("kind") != "goal":
        return
    attempt = _state_for(work_id, card_id).attempt
    if attempt is None or not attempt.matches(source) or attempt.model_started:
        return
    if attempt.wait_ids:
        wait_store.consume_resume(work_id, card_id, attempt.goal_id,
                                  attempt.revision, attempt.wait_ids)
    attempt.model_started = True
    attempt.phase = "admitted"


def drop_attempt(work_id: str, card_id: str) -> None:
    st = _state_for(work_id, card_id)
    st.attempt = None


# ---------------------------------------------------------------- 父卡唤醒（我们的层）
def notify_parent_idle(work_id: str, card_id: str, *, waiting_only: bool = False) -> None:
    """子卡**终止**（complete/blocked/paused）时，叫父卡重新评估。

    原版没有这一步——父子由 subagent family 表达（子 agent 在工具调用里阻塞返回，
    父回合自然继续）。我们的卡树是"建完就走"，所以子卡收口必须显式叫醒父卡，
    否则父卡会一直让位等一个已经终止的子卡。**这是我们的层，不在 goal 包里。**
    """
    try:
        asyncio.get_running_loop().create_task(
            _notify_parent(work_id, card_id, waiting_only=waiting_only))
    except RuntimeError:
        pass


async def _notify_parent(work_id: str, card_id: str, *, waiting_only: bool = False) -> None:
    try:
        from ..api import control
        from ..storage import card_store
        meta = card_store._meta_of(work_id, card_id) or {}
        parent = str(meta.get("parent") or "")
        if not parent or parent == card_id:
            return
        if waiting_only:
            from . import wait_store

            if wait_store.has_dispatch_wait(work_id, parent, child=card_id):
                request_drive(work_id, parent)
            return
        if not meta.get("auto_mode") or control.is_halted(work_id, card_id) is not None:
            return
        goal = await get_service().get(work_id, card_id)
        if goal is not None and goal.phase == "active":
            return          # 本卡还没终止 ⇒ 父卡继续让位
        parent_meta = card_store._meta_of(work_id, parent) or {}
        if not parent_meta.get("auto_mode"):
            return
        request_drive(work_id, parent)
    except Exception as exc:  # noqa: BLE001 叫醒失败不阻断
        logger.warning("[goal] 叫醒父卡失败 card=%s: %s", card_id, exc)


# ---------------------------------------------------------------- 装载
_INSTALLED = False


def _on_goal_changed(work_id: str, card_id: str, change: Any) -> None:
    """``goal/changed`` ⇒ 重新评估续轮（原版 driver 的 goal/changed 监听）。

    没有这一条，`/goal resume` 只把 activation 置成 armed，却没有任何东西去点火
    ——因为此刻没有回合在跑，也就没有 idle 事件可等。
    """
    request_drive(work_id, card_id)
    from . import wait_store

    if wait_store.enabled(work_id) and change.operation in (
            "complete", "block", "pause", "clear", "edit", "create"):
        notify_parent_idle(work_id, card_id, waiting_only=True)


def install() -> None:
    """装载驱动：订阅 goal/changed。进程启动时调一次（原版 plugin apply）。"""
    global _INSTALLED
    if _INSTALLED:
        return
    get_service().on_changed(_on_goal_changed)
    _INSTALLED = True
    print("[goal] 续轮驱动已装载（goal/changed 监听已挂）", flush=True)


# ---------------------------------------------------------------- 重启恢复
async def rearm_active_goals(*, waiting_only: bool = False) -> int:
    """**重启后把还在跑的目标重新授上权**，返回恢复张数。

    [goal 重启恢复 2026-10-28 · 用户实测「goal 明明没完成却停下了」]
    原版设计「activation 永不落盘、启动一律 disarmed」——对一个要求"自动跑到完成"
    的系统是致命的：服务重启一次，所有 active 目标静默挂死，界面还显示在跑。

    恢复判据（三条都满足才授，缺一不授）：
      ① ``goal_state == "active"``（durable 相位还在跑）
      ② ``auto_mode == 1``（用户开关开着）
      ③ **卡面 goal 非空**（目标真的还在——内容已搬成卡面一块）
    恢复后逐张 ``request_drive``：有活就接着跑，没活就停在 idle。
    """
    from ..infra import procs
    from ..storage import card_store
    from . import wait_store

    n = 0
    try:
        root = card_store.WORKS_DIR
        works = (sorted(wait_store.enabled_works()) if waiting_only
                 else [p.name for p in sorted(root.iterdir()) if p.is_dir()])
    except Exception as exc:  # noqa: BLE001 目录读不了就什么都不做
        logger.warning("[goal] 重启恢复：扫 works 失败 %s", exc)
        return 0

    svc = get_service()
    for wid in works:
        try:
            # [事件循环冻结 2026-11-25] 全表读移出循环线程
            metas = await asyncio.to_thread(
                card_store.iter_card_metas, wid) or {}
        except Exception:  # noqa: BLE001 某个 work 坏了不拖垮其余
            continue
        for cid, m in metas.items():
            if str((m or {}).get("goal_state") or "") != "active":
                continue
            if not bool((m or {}).get("auto_mode")):
                continue
            if not str((m or {}).get("goal") or "").strip():
                continue
            dispatch_wait = wait_store.enabled(wid) and wait_store.has_dispatch_wait(
                wid, cid, goal=(m.get("goal_id"), m.get("goal_revision")))
            if waiting_only and not dispatch_wait:
                continue
            if (dispatch_wait and procs.is_runner()
                    and procs.owner_index_of(wid, cid) != procs.runner_index()):
                continue
            try:
                view = await svc.arm(wid, cid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[goal] 重启恢复失败 %s/%s: %s", wid, cid, exc)
                continue
            if view is None:
                continue
            n += 1
            request_drive(wid, cid)
    if n:
        print(f"[goal] 重启恢复：{n} 张卡的目标重新授上续轮权", flush=True)
    return n
