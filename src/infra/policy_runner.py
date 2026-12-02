# -*- coding: utf-8 -*-
"""条件集的接线与投递：事件落盘 → 写数据集 → 喂值班员 → 谁凑够了就发提醒。

## 一条事件走完的路

    event_log.append 落盘成功
      └ policy_runner.feed(work, rec)
          ├ fact_store.ingest       写库（冷数据，0.29 ms）
          ├ policy_set.dispatch     喂关心它的值班员（热状态，内存）
          └ 有人凑够 ⇒ 后台投递（不阻塞主链路）

## 为什么写库要同步、投递要异步

- **写库同步**：0.29 ms/条，相对事件落盘本身的 fsync 不算什么；而且数据集必须
  立刻有这条事实，否则新建策略回溯时会漏掉刚发生的事。
- **投递异步**：投递要落会话块、发事件、必要时起一轮，都是 IO，绝不能在事件
  落盘的调用栈里做。

## 零阻断

任何一步失败只记 warning。投递失败不影响事件本身，也不影响别的策略。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, Optional

logger = logging.getLogger("infra.policy_runner")
SHADOW_NOTE_POLICY = "shadow_note_oversize_reminder"

#: 后台投递任务的强引用（防 GC 中途回收）
_PENDING: set[Any] = set()

#: 是否启用（``ECO_POLICY_OFF=1`` 整体关闭，便于排障）
import os  # noqa: E402


def _off() -> bool:
    return os.environ.get("ECO_POLICY_OFF") == "1"


def _record_error(work_id: str, *, stage: str, exc: Exception | None = None,
                  kind: str = "", policy_id: str = "", action_id: str = "",
                  card_id: str = "", key: str = "",
                  detail: Any = None) -> None:
    """链路失败入错误台账（自身失败只告警，不连环）。"""
    try:
        from . import intervention_store
        d = dict(detail or {})
        if exc is not None:
            d.setdefault("error", str(exc))
        intervention_store.store().record_error(
            work_id, stage=stage,
            kind=kind or (type(exc).__name__ if exc is not None else "fault"),
            policy_id=policy_id, action_id=action_id, card_id=card_id,
            key=key, detail=d)
    except Exception:  # noqa: BLE001
        pass


#: work_id → 已入过账的加载错误清单指纹（同一份错不重复计）
_CFG_ERR_DONE: dict[str, str] = {}


def _record_load_errors(work_id: str) -> None:
    """策略加载错误入错误台账：``dispatcher()`` 丢掉了 ``load()`` 的返回，
    这里在首个 feed 时按清单指纹补记一轮——同一份错不重复计。"""
    try:
        from . import intervention_store, policy_set
        errs = [str(e) for e in
                (getattr(policy_set.dispatcher(), "load_errors", None) or [])]
        fp = "|".join(errs)
        if not fp:
            _CFG_ERR_DONE.pop(work_id, None)
            return
        if _CFG_ERR_DONE.get(work_id) == fp:
            return
        _CFG_ERR_DONE[work_id] = fp
        st = intervention_store.store()
        for e in errs:
            pid = e.split(":", 1)[0].strip() if ":" in e else ""
            st.record_error(work_id, stage="config", kind="load_error",
                            policy_id=pid, key=e,
                            detail={"error": e})
    except Exception:  # noqa: BLE001
        pass


def feed(work_id: str, rec: dict[str, Any]) -> list[dict[str, Any]]:
    """事件落盘后调用：写数据集 + 喂条件集 +（有触发就）后台投递。

    返回触发记录（诊断/测试用）。同步执行，全程零阻断。
    """
    if _off() or not work_id or not isinstance(rec, dict):
        return []
    try:
        from . import fact_store, policy_set
    except Exception as exc:  # noqa: BLE001 模块都加载不了 ⇒ 什么都不做
        logger.warning("[policy_runner] 加载失败: %s", exc)
        return []

    fact: Optional[dict[str, Any]] = None
    try:
        fact = fact_store.store().ingest(work_id, rec)
    except Exception as exc:  # noqa: BLE001 写库失败不影响触发判断
        logger.warning("[policy_runner] 写数据集失败 work=%s: %s", work_id, exc)
        _record_error(work_id, stage="ingest", exc=exc,
                      card_id=str((rec or {}).get("card") or ""))

    if fact is None:
        return []

    try:
        fired = policy_set.dispatcher().dispatch(work_id, fact)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[policy_runner] 条件派发失败 work=%s: %s", work_id, exc)
        _record_error(work_id, stage="dispatch", exc=exc,
                      card_id=str(fact.get("card") or ""))
        return []
    _record_load_errors(work_id)

    # [干预台账] 命中先落账再投递：清小本子（内存）与记责（harness.db）只差
    # 这一段同步代码——崩溃即两头同失，重启回放会重新命中，不会静默丢义务。
    if fired:
        try:
            from . import intervention_runner
            intervention_runner.record_fired(work_id, fired)
        except Exception as exc:  # noqa: BLE001 台账失败不拦投递
            logger.warning("[policy_runner] 干预落账失败 work=%s: %s",
                           work_id, exc)
            _record_error(work_id, stage="record", exc=exc,
                          card_id=str(fact.get("card") or ""))
        _spawn(work_id, [f for f in fired
                         if (f.get("then") or {}).get("mode") != "turn_inject"])

    # [干预台账] 已开事项按新事实复核解除（内部按 check_on 门类过滤，开销小）。
    try:
        from . import intervention_runner
        intervention_runner.on_fact(work_id, fact)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[policy_runner] 事项复核失败 work=%s: %s", work_id, exc)
        _record_error(work_id, stage="check", exc=exc,
                      card_id=str(fact.get("card") or ""))
    return fired


def shadow_note_needs_cleanup(work_id: str, length: int) -> bool:
    """保存、收口和自然回合共用策略表里的字数判据。"""
    if _off():
        return False
    from . import harness_cond, policy_set

    policy = policy_set.dispatcher().policy(SHADOW_NOTE_POLICY)
    return bool(policy and policy.active and policy.work in ("", work_id)
                and harness_cond.eval_cond(
        policy.when, {"trigger_data": {"new_len": length}}))


def take_shadow_note_hint(work_id: str, card_id: str, length: int,
                          pair_id: str) -> str:
    """在自然回合领取整理提醒。存量笔记用装配时的长度走同一条规则。"""
    try:
        if not shadow_note_needs_cleanup(work_id, length):
            return ""
        from . import harness, intervention_runner, intervention_store, policy_set

        fact = {"type": "shadow_note_length", "card": card_id,
                "new_len": length, "ts": pair_id}
        fired = policy_set.dispatcher().dispatch(work_id, fact,
                                                 policy_id=SHADOW_NOTE_POLICY)
        intervention_runner.record_fired(work_id, fired)
        for match in fired:
            aid = (match.get("_actions") or {}).get(card_id)
            if not aid or intervention_runner.action_skip(work_id, aid):
                continue
            text = harness.render_message(match["then"], match["ctx"])
            claim = intervention_runner.claim_for_delivery(work_id, aid)
            if claim and intervention_store.store().mark_action(
                    work_id, aid, "delivered", claim_token=claim,
                    receipt={"kind": "attached_to_turn", "pair_id": pair_id,
                             "new_len": length}):
                return text
    except Exception as exc:  # noqa: BLE001 提醒失败不阻断本来就在跑的回合
        _record_error(work_id, stage="turn_inject", exc=exc,
                      policy_id=SHADOW_NOTE_POLICY, card_id=card_id)
    return ""


def _spawn(work_id: str, fired: list[dict[str, Any]]) -> None:
    """投递丢后台（无事件循环时放弃——同步上下文里不硬起线程）。

    [干预台账] 放弃投递不再丢义务：动作行已先一步落 ``harness.db``，
    重启 ``intervention_runner.resume`` 会复核后重投。

    [双循环 2026-11-04] 本函数经 ``emit → event_log.append → feed`` 链
    可能被**服务循环 B** 上的白名单读/SSE/订阅回调调到——原来
    ``get_running_loop().create_task`` 会把 ``deliver_fired``（→
    ``deliver_now``/``_run_message`` 整条跑卡链）生到 B 上：11-04 实测
    B 被跑卡域任务污染、快照把 B 冻死。⇒ 投递任务固定生到主循环 A。"""
    if not fired:
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("[policy_runner] 无事件循环 ⇒ 本次不投递（%d 条，"
                     "动作已落台账，重启接责）", len(fired))
        return

    def _mk() -> None:
        task = asyncio.get_running_loop().create_task(
            deliver_fired(work_id, fired))
        _PENDING.add(task)
        task.add_done_callback(_PENDING.discard)

    try:
        from . import loops as _loops
        if _loops.main_loop() is not None and running is not _loops.main_loop():
            _loops.run_sync_on_main(_mk)
            return
    except Exception:  # noqa: BLE001 桥自身不投递路径之外失败不拦
        pass
    _mk()


async def deliver_fired(work_id: str, fired: list[dict[str, Any]]) -> int:
    """把触发记录变成真的提醒（落会话块 + 事件留痕 + 可选唤醒）。

    投递本身复用 ``harness.deliver``——不另造一套通道。
    返回成功投递条数。
    """
    from . import harness

    n = 0
    for f in fired or []:
        then = f.get("then") or {}
        ctx = dict(f.get("ctx") or {})
        pid = str(f.get("policy") or "")
        if then.get("mode") == "turn_inject":
            continue
        if f.get("_matter_reused"):
            # [动作身份去重 2026-11-20 · 任务书批次A] 命中的是已开事项：
            # 动作沿用原 action_id（_actions 里已映射），本单不再投递——
            # 旧动作未送达的重投归台账 resume，不由新事实代发。
            logger.debug("[policy_runner] %s 复用事项动作，跳过投递", pid)
            continue
        try:
            ctx = await _enrich(work_id, ctx)
            # [干预台账] record_fired 已把目标与动作行一并落账，优先复用；
            # 台账缺席（旧调用方/落账失败）才当场重解。
            targets = list(f.get("_targets") or [])
            _where = ""
            if not targets:
                _dep = then.get("deploy")
                _where = str((_dep or {}).get("venue") or then.get("target")
                             or "self")
                targets = harness.resolve_targets(
                    _where, ctx, allow_self=isinstance(_dep, dict))
            if not targets:
                logger.warning("[policy_runner] %s 解析不出投递目标 scope=%s",
                               pid, f.get("scope"))
                _record_error(work_id, stage="resolve", kind="no_targets",
                              policy_id=pid,
                              card_id=str(ctx.get("card_id") or ""),
                              detail={"where": _where})
                continue
            actions = f.get("_actions") or {}
            # [台账完整性 2026-11-20 · 批次A返工] 本单过了 record_fired
            # 记账（_ledger）⇒ 每个目标必须有可核对 action_id 才准投递：
            # 动作登记失败 ⇒ 记错误台账并跳过，绝不产生"无动作编号"投递。
            if f.get("_ledger"):
                missing = [t for t in targets
                           if not str(actions.get(t) or "")]
                for t in missing:
                    _record_error(work_id, stage="deliver",
                                  kind="no_action_id", policy_id=pid,
                                  card_id=t,
                                  detail={"basis": f.get("basis") or {}})
                    logger.warning("[policy_runner] %s 目标 %s 缺 action_id"
                                   "（登记失败）——跳过投递", pid, t)
                if missing:
                    targets = [t for t in targets
                               if str(actions.get(t) or "")]
                    if not targets:
                        continue
            # [deploy 2026-11-01] 派差事：独立 dispatch——落差事账＋场唤起，
            # 不进送话管线。spec/mandate 从动作行取（台账缺席时才现解）。
            if isinstance(then.get("deploy"), dict):
                from . import intervention_runner, intervention_store
                from ..api import deploy_runner
                _st = intervention_store.store()
                for t in targets:
                    aid = str(actions.get(t) or "")
                    spec: dict[str, Any] = {}
                    mandate = ""
                    token = ""
                    if aid:
                        try:
                            if intervention_runner.action_skip(work_id, aid):
                                continue  # 已送过/事项已关 ⇒ 不重派
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("[policy_runner] 投前复核失败 %s: %s",
                                           aid, exc)
                            _record_error(work_id, stage="deliver",
                                          kind="skip_check_exc", exc=exc,
                                          policy_id=pid, action_id=aid)
                        # [并发领取 2026-11-20 · 批次A返工3/第三轮返工4]
                        # 发出前原子领取拿凭据——同 action_id 的第二个
                        # 投递者拿 None 跳过；写回须持本次 token。
                        token = intervention_runner.claim_for_delivery(
                                work_id, aid)
                        if not token:
                            continue
                        row = _st.get_action(work_id, aid) or {}
                        try:
                            spec = json.loads(str(row.get("spec") or "{}"))
                        except (TypeError, ValueError):
                            spec = {}
                        mandate = str(row.get("message") or "")
                    if not spec:
                        spec = {k: v for k, v in (then["deploy"] or {}).items()
                                if isinstance(v, (str, int, float, bool))}
                    async with intervention_runner.claim_lease(
                            work_id, aid, token):
                        res = await deploy_runner.execute(
                            work_id, spec=spec, venue=t, mandate=mandate,
                            action_id=aid, policy_id=pid)
                    if aid:
                        _st.mark_action(
                            work_id, aid,
                            "delivered" if res.get("ok") else "failed",
                            receipt=res, claim_token=token)
                    if res.get("ok"):
                        n += 1
                    else:
                        _record_error(work_id, stage="deliver",
                                      kind="deploy_failed", policy_id=pid,
                                      action_id=aid, detail=res)
                continue
            # [idle 自动归档 2026-11-12 · 用户令] 归档动作：与 deploy 同族的
            # 系统侧动作——直接调 card_store.archive_card 机械执行，不进送话
            # 管线。失败记台账（failed），静默事实下一波再触发即重试。
            if isinstance(then.get("archive"), dict):
                from . import intervention_runner, intervention_store
                from ..storage import card_store as _cs
                _st = intervention_store.store()
                spec_a = then.get("archive") or {}
                reason = harness.render_message(
                    {"message": spec_a.get("reason") or ""}, ctx) \
                    or "静默超阈值自动归档"
                for t in targets:
                    aid = str(actions.get(t) or "")
                    token = ""
                    if aid:
                        try:
                            if intervention_runner.action_skip(work_id, aid):
                                continue  # 已送过/事项已关 ⇒ 不重做
                        except Exception as exc:  # noqa: BLE001 查不了不拦投递
                            logger.warning("[policy_runner] 投前复核失败 %s: %s",
                                           aid, exc)
                            _record_error(work_id, stage="deliver",
                                          kind="skip_check_exc", exc=exc,
                                          policy_id=pid, action_id=aid)
                        token = intervention_runner.claim_for_delivery(
                                work_id, aid)
                        if not token:
                            continue  # 已被领取/在途 ⇒ 不重复归档
                    try:
                        async with intervention_runner.claim_lease(
                                work_id, aid, token):
                            res = await _cs.archive_card(
                                work_id, t, reason=reason,
                                by=f"harness:{pid}")
                    except Exception as exc:  # noqa: BLE001 抛当失败回执
                        res = {"error": str(exc)}
                    ok = bool((res or {}).get("ok"))
                    if aid:
                        _st.mark_action(
                            work_id, aid,
                            "delivered" if ok else "failed",
                            receipt=res, claim_token=token)
                    if ok:
                        n += 1
                    else:
                        _record_error(work_id, stage="deliver",
                                      kind="archive_failed", policy_id=pid,
                                      action_id=aid, detail=res)
                continue
            text = harness.render_message({"message": then.get("message") or ""}, ctx)
            wake = bool(then.get("wake", True))
            # [harness 三手段 2026-10-28] message＝进历史（永久）；inject＝只进下一轮
            mode = str(then.get("mode") or "message")
            for t in targets:
                aid = str(actions.get(t) or "")
                expect = None
                token = ""
                if aid:
                    from . import intervention_runner, intervention_store as _ist
                    try:
                        if intervention_runner.action_skip(work_id, aid):
                            continue  # 已送过/事项已关/目标自解 ⇒ 不重复投递
                    except Exception as exc:  # noqa: BLE001 查不了不拦投递
                        logger.warning("[policy_runner] 投前复核失败 %s: %s",
                                       aid, exc)
                        _record_error(work_id, stage="deliver",
                                      kind="skip_check_exc", exc=exc,
                                      policy_id=pid, action_id=aid)
                    _arow = _ist.store().get_action(work_id, aid) or {}
                    # [过期步骤销账 2026-11-20 · 批次A第三/四轮返工]
                    # 契约策略下无法确认身份的动作（旧格式事件缺 next、
                    # 或契约策略的旧账缺 step_json）只做诊断——零投递、
                    # 动作销账；当前状态由评审属主/resume 重读另行立案。
                    # 无 dedup_fields 契约的策略本无步骤身份概念，不拦。
                    _contract = intervention_runner.step_contract_of(then)
                    if intervention_runner.step_unverifiable(
                            _arow, contract=_contract):
                        _ist.store().mark_action(
                            work_id, aid, "stale",
                            receipt={"reason": "unverifiable_step"})
                        continue
                    # [并发领取 2026-11-20 · 批次A返工3/第三轮返工4]
                    # 发出前原子领取拿凭据——biz/fire 去重给的是同一
                    # action_id，并发第二个投递者拿 None 跳过，不会双发；
                    # 写回须持本次 claim_token。
                    token = intervention_runner.claim_for_delivery(
                            work_id, aid)
                    if not token:
                        continue
                    # [批五·落信边界复核] 领取到落信之间事项可能已关、
                    # 卡面可能已回阈值——复核不过销账，不落信不起轮。
                    if intervention_runner.oversize_delivery_stale(
                            work_id,
                            _ist.store().get_action(work_id, aid) or _arow):
                        _ist.store().mark_action(
                            work_id, aid, "stale",
                            receipt={"reason": "resolved_before_deliver"},
                            claim_token=token)
                        continue
                    # [批五·最新材料] 超限提醒领取成功后按**当前卡面**字数
                    # 重渲染——事件里的旧读数（首火 10,000）不得进会话；台账
                    # 材料已被后续编辑刷新到 13,000，投递照最新说。
                    if (intervention_runner._coalesce_on()
                            and pid == intervention_runner._OVERSIZE_PID):
                        _cur = intervention_runner._status_len(work_id, t)
                        if _cur is not None:
                            _ctx2 = dict(ctx)
                            _ctx2["trigger_data"] = {
                                **(ctx.get("trigger_data") or {}),
                                "new_len": _cur}
                            text = harness.render_message(
                                {"message": then.get("message") or ""},
                                _ctx2)
                    if mode == "continue":
                        expect = intervention_runner.step_expect(
                            _ist.store().get_action(work_id, aid) or _arow)
                # action_id 是台账回执通道——没有台账调用方（直调 deliver_fired
                # 的旧用法）就不传，保持 deliver 签名向后兼容。
                # [在途续约 2026-11-20 · 批次A第四轮返工] claim_lease
                # 让活发送者的 sending 行保鲜——超时≠退出，心跳停了才算。
                async with (intervention_runner.claim_lease(
                        work_id, aid, token) if aid and token
                        else contextlib.nullcontext()):
                    res = await harness.deliver(
                        work_id, t, text, rule_id=pid, wake=wake, mode=mode,
                        expect=expect,
                        **({"action_id": aid} if aid else {}))
                if aid:
                    intervention_runner.mark_receipt(
                        work_id, aid, res, claim_token=token)
                if harness.deliver_accepted(res):
                    n += 1
        except Exception as exc:  # noqa: BLE001 一条失败不拖垮其余
            logger.warning("[policy_runner] 投递失败 %s: %s", pid, exc)
            _record_error(work_id, stage="deliver", exc=exc, policy_id=pid,
                          card_id=str(ctx.get("card_id") or ""))
    return n


async def _enrich(work_id: str, ctx: dict[str, Any]) -> dict[str, Any]:
    """补上模板渲染要用的卡面字段（标题/类型）。取不到就留空。"""
    card_id = str(ctx.get("card_id") or "")
    if not card_id:
        return ctx
    try:
        from ..storage import card_store
        cur = await card_store.read_card(work_id, card_id)
        meta = (cur or {}).get("meta") or {}
        ctx.setdefault("card_title", str(meta.get("title") or ""))
        ctx.setdefault("card_type", str(meta.get("card_type") or ""))
    except Exception:  # noqa: BLE001 渲染缺字段比投递失败好
        pass
    return ctx


async def drain() -> int:
    """等所有在途投递（测试确定性用）。"""
    tasks = list(_PENDING)
    for t in tasks:
        try:
            await t
        except Exception:  # noqa: BLE001
            pass
    return len(tasks)


# ---------------------------------------------------------------- 启动/回溯
def bootstrap(work_id: str, *, since: float,
              events_dir: Any = None) -> dict[str, Any]:
    """给一个 work 建索引 + 补本子（启动或首次启用时调）。

    做三件事：
      ① 把事件账本最近 ``since`` 之后的部分灌进数据集（增量，已灌过的跳过）
      ② 从数据集回溯，把每条激活策略的本子补记好
      ③ 补完立刻判一次：此刻就已满足的，马上触发

    返回统计（诊断用）。
    """
    out: dict[str, Any] = {"facts": 0, "seeded": {}, "fired": 0}
    try:
        from . import fact_store, policy_set
    except Exception as exc:  # noqa: BLE001
        logger.warning("[policy_runner] bootstrap 加载失败: %s", exc)
        return out

    store = fact_store.store()
    if events_dir is None:
        from ..storage import card_store as _cs
        from pathlib import Path
        events_dir = Path(_cs.WORKS_DIR) / str(work_id) / "events"

    try:
        out["facts"] = fact_store.rebuild_work(store, work_id, events_dir, since=since)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[policy_runner] 重建数据集失败 work=%s: %s", work_id, exc)
        _record_error(work_id, stage="bootstrap", exc=exc,
                      detail={"phase": "rebuild"})

    pset = policy_set.dispatcher()
    longest = max([p.window_sec or 0 for p in pset.policies() if p.active] or [0])
    win = longest if longest > 0 else (time_now() - since)
    try:
        facts = store.query(work_id, since=time_now() - win)
        out["seeded"] = pset.seed(work_id, facts)
        fired = pset.check_all(work_id)
        # [超限合并 批五] 合并开关开时：启动本身不广播存量超限——
        # 只认「启动后的一次可信新编辑」立案；存量超限由事项复核
        # 或下一次编辑触发接管（无存量事项时静候新事实）。
        if fired:
            from . import intervention_runner as _ir
            if _ir._coalesce_on():
                fired = [f for f in fired
                         if str(f.get("policy") or "")
                         != _ir._OVERSIZE_PID]
        out["fired"] = len(fired)
        if fired:
            try:
                from . import intervention_runner
                intervention_runner.record_fired(work_id, fired)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[policy_runner] 回溯落账失败 work=%s: %s",
                               work_id, exc)
                _record_error(work_id, stage="bootstrap", exc=exc,
                              detail={"phase": "record"})
            _spawn(work_id, fired)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[policy_runner] 回溯建本子失败 work=%s: %s", work_id, exc)
        _record_error(work_id, stage="bootstrap", exc=exc,
                      detail={"phase": "seed"})
    return out


def time_now() -> float:
    import time
    return time.time()
