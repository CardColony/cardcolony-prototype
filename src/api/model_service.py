# -*- coding: utf-8 -*-
"""模型网关单例与调用封装。

网关接口（src/model_gateway/gateway.py）：
- 构造：ModelGateway(config: dict)，config 是 models.yaml 经 model_config 编译后的平铺结构
  （gateway 内部访问 self.config["models"][model_name] 和 config["retry_grading"]）。
- call() 返回 {content, tool_calls, truncated_tool_call, truncated_reply,
  finish_reason, tokens_used, latency_ms}——不含所用模型名。
- **[模型设置 2026-10-19 产品裁定] 无降级模型**：请求指定哪个模型就用哪个，失败如实上抛。
- MOCK_LLM=1 时 build_gateway 返回 MockGateway（接口一致，离线可跑）。

Phase 7：call_main 增加 tools 参数透传给 gateway.call。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

import asyncio
import os
from typing import Any, Optional

from ..infra.errors import ModelError
from ..model_gateway.gateway import build_gateway, REASONING_PLACEHOLDER
from . import model_config

_gateway = None


def is_mock() -> bool:
    return os.environ.get("MOCK_LLM") == "1"


def get_gateway():
    """全局单例：经 model_config 读+编译配置初始化 gateway。"""
    global _gateway
    if _gateway is None:
        config = model_config.load()
        _gateway = build_gateway(config)
    return _gateway


def reload_gateway():
    """热重载：重读+重编译配置，重建 gateway 单例，一步换引用。

    在跑调用持旧对象跑完、新调用拿新对象——不重启、不打断、不杀任务。
    """
    global _gateway
    _gateway = build_gateway(model_config.reload())
    return _gateway


#: 此刻正在模型流里的卡（key=(work_id, card_id)）。
#:
#: 停止路径要用它做**信息判定**（不是时间判定）：在流里 ⇒ 停止信号立刻让流收口
#: （已产出的字保住），不需要 cancel；不在流里（卡在工具/装配）⇒ 信号没人等，
#: 必须直接 cancel，否则回合永不收口、互斥体永不释放（实测 card_031 卡 9 分钟）。
_IN_STREAM: dict[tuple[str, str], int] = {}


def in_stream(work_id: str, card_id: str) -> bool:
    """该卡此刻是否正在模型流里（停止路径的判据）。"""
    return _IN_STREAM.get((str(work_id), str(card_id)), 0) > 0


async def _stop_raced(agen: Any, stop_ev: Optional[asyncio.Event],
                      stream_key: Optional[tuple[str, str]] = None):
    """把「下一个 chunk」和「停止信号」一起等，谁先到算谁（无墙钟）。

    [取消墙钟 2026-10-23 · 用户令「整个机制全部通过信息反馈」]
    原来停止只在**帧边界**生效：模型一个字都不吐时边界永远不来，只能靠
    `_hard_cancel_after` 的 1.5 秒定时去猜「软停是不是没生效」。那是墙钟。
    现在停止本身是可 await 的信号 ⇒ 停止先到就直接收口（**已产出的字保留**，
    走调用方同一 `_stopped` 收口路径），不需要任何定时兜底。

    ``stop_ev`` 为 None（没有在途回合/非卡内调用）⇒ 退化为原样透传。
    """
    if stream_key is not None:
        _IN_STREAM[stream_key] = _IN_STREAM.get(stream_key, 0) + 1
    it = agen.__aiter__()
    nxt: Optional[asyncio.Future] = None
    try:
      while True:
        if nxt is None:
            nxt = asyncio.ensure_future(it.__anext__())
        if stop_ev is None:
            try:
                yield nxt.result() if nxt.done() else await nxt
            except StopAsyncIteration:
                return
            nxt = None
            continue
        stopper = asyncio.ensure_future(stop_ev.wait())
        try:
            done, _pending = await asyncio.wait(
                {nxt, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not stopper.done():
                stopper.cancel()
        if nxt in done:
            try:
                chunk = nxt.result()
            except StopAsyncIteration:
                return
            nxt = None
            yield chunk
            continue
        # 停止信号先到：取消挂起的取帧，交还调用方（它会把已产出的字收口）
        return
    finally:
        if nxt is not None:
            if not nxt.done():
                nxt.cancel()
            await asyncio.gather(nxt, return_exceptions=True)
        if stream_key is not None:
            _left = _IN_STREAM.get(stream_key, 0) - 1
            if _left > 0:
                _IN_STREAM[stream_key] = _left
            else:
                _IN_STREAM.pop(stream_key, None)


def _parse_text_tool_calls(text: str) -> list[dict[str, Any]]:
    """从正文里解析 `<tool_call>{"name":..,"arguments":..}</tool_call>` 块。

    [2026-10-29] 纯兼容层：只把**文本形态的调用**还原成结构化 tool_calls，
    不改变任何模型行为。名字/参数原样取，不做猜测性修补。
    """
    from .text_tool_rescue import parse_legacy_text_tool_calls

    return parse_legacy_text_tool_calls(text)


def _endpoint_protocol_of(model_name: str) -> str:
    """模型名 → 实际端点协议（网关单点判据；异常回落 native）。"""
    try:
        from . import tool_receipt  # noqa: PLC0415 延迟破环
        return tool_receipt.endpoint_protocol_of(model_name)
    except Exception:  # noqa: BLE001
        return "native"


def hop_attempt_limit(model_name: str) -> int:
    """[批五·同跳预算] 首选座 ``retry.max_attempts``——同跳预算额度
    （含首次），缺省 3 与网关 ``_retry_params`` 同口径。"""
    try:
        gw = get_gateway()
        mc = (gw.config.get("models") or {}).get(model_name) or {}
        rc = mc.get("retry") or {}
        return max(1, int(rc.get("max_attempts", 3)))
    except Exception:  # noqa: BLE001 读不了配置按缺省
        return 3


async def call_main(
    system_prompt: str,
    user_prompt: str,
    prior_messages: Optional[list[dict[str, Any]]] = None,
    tools: Optional[list[dict[str, Any]]] = None,
    model_name: Optional[str] = None,
    turn_tail: Optional[list[dict[str, Any]]] = None,
    turn_once: Optional[list[dict[str, Any]]] = None,
    fallbacks: Optional[list[str]] = None,
    *,
    on_chunk: Optional[Any] = None,
    on_transport: Optional[Any] = None,
    on_model_phase: Optional[Any] = None,
    trace_id: Optional[str] = None,
    caller: str = "",
    work_id: str = "",
    card_id: str = "",
    max_tokens: Optional[int] = None,
    before_send: Optional[Any] = None,
    hop_budget: Optional[Any] = None,
    gateway: Optional[Any] = None,
    ledger_task: Optional[dict] = None,
    session_id: str = "",
    stream_content: bool = True,
    tool_choice: str | None = None,
    allow_native_text_tools: bool = True,
) -> tuple[dict[str, Any], str]:
    """以指定模型名发起调用，返回 (gateway结果, 实际使用的模型名)。

    旧调用仍可传 fallbacks 参数，该参数不参与选路。

    Phase 7：tools 透传给 gateway.call（OpenAI function calling）。
    [凝练折叠开启 2026-10-07·任务5] 增 model_name 参数（缺省 None → 取当前默认模型，
    缺省行为逐字不变）；凝练线经 model_name=model_config.resolve("condense") 指定凝练模型。

    [信息流重出 Task4 · 2026-10-08] 主路径改走 ``gw.stream_call``（用户裁定：切
    stream_call）。改前 stream_call 是死代码——生产只经 ``call``，逐字流无处可出。
    三点保语义不变：
      1. 聚合 content / tool_calls / finish_reason 全部取自流末尾的终帧，
         与 call 同契约（含 truncated_tool_call 续写口）；
      2. 思考增量**不进** content（只作逐字流事件），故正文判定与续写不受污染（无降级，见 2026-10-19 裁定）。
    逐字流经 event_stream.emit_token 落到**独立** SSE（/tokens），
    归属卡经 contextvar 传入；无卡上下文时（凝练/归拢调用）自动不落逐字流。
    需在发布前查验正文的调用可传 stream_content=False，保留思考流和停止信号。

    [F8b/F22 · 2026-10-31 只加不改的五个形参]：
    - ``on_chunk``：每个 chunk 事件旁路（凝练 F8 静默判死的 chunk 计数依据）；
    - ``trace_id``/``caller``/``work_id``/``card_id``：观测因果链（observe JSONL 的
      model_call 行）——不传时网关自动生成 trace、caller 留空；
    - ``max_tokens``：显式输出帽（F8 computeOutputTokenCap 用）；None ⇒ 沿用模型配置
      （拆闸铁律不变：缺省不注入）。
    """
    if model_name is None:
        if work_id and card_id:
            model_name = model_config.default_model(work_id=work_id, card_id=card_id, session_id=session_id)
        else:
            model_name = model_config.default_model()
    gw = gateway if gateway is not None else get_gateway()
    cfg = (gw.config.get("models") or {}).get(model_name, {})
    events: list[dict[str, Any]] = []

    # 逐字流归属（无卡上下文则为 None → 不落逐字流）
    try:
        from . import event_stream as _es
        ctx = _es.current_stream_context()
    except Exception:  # noqa: BLE001
        ctx = None

    result: dict[str, Any] = {}
    # [模型层底座抄写 2026-10-16] DeepSeek 思考回传的「每条 assistant 必带
    # reasoning_content」规范化**已上移**到网关兼容壳（`gateway._ds_norm`，对
    # turn_tail/turn_once 生效）——此处的旧 `_ds_norm` 删除，避免两处重复。
    # 行为逐字不变（网关判定条件同旧：模型名/线名含 deepseek 或路由到 deepseek）。

    _reasoning_parts: list[str] = []
    # [直接停止 2026-10-15] 生成循环内查人停置位：命中即 break 断流，
    # 停止接收增量、不再等模型吐完（软断直停，正常收口不留半截轮）。
    # [直接停止·不丢字 2026-10-15 裁定] 断流**不等于丢字**：已收到的正文增量
    # 要照常交付（既有口径「不丢已产出的字」，test_slots_control 钉着）。
    # 故此处累计 content 增量，断流时用它合成终帧——与「立刻停」同时成立。
    _content_parts: list[str] = []
    # [内联思考剥除 2026-11-10 · 用户实踩「think 泄露了」]
    # 有的模型（MiniMax M 系全系实测）把思考以 <think>…</think> 标签**内联在
    # content delta 里**——字段类 reasoning_content 归 ①路，标签内联类原来在
    # 这条主路径**一个字都没剥**（只有三席 simple_service 剥过）⇒ 思考连标签
    # 原样进逐字流、终帧正文、会话块，卡面整段贴出内部推理。
    # 逐帧过 ThinkStreamSplitter（跨帧标签它能切）：思考增量归 reasoning 通道
    # （思考面板可见、按模型配置决定是否回传），正文增量归 content。
    from .think_strip import ThinkStreamSplitter, strip_inline_think
    _think_sp = ThinkStreamSplitter()
    _stopped = False
    _interruption: ModelError | None = None
    from . import control as _ctl

    # [取消墙钟 2026-10-23 · 用户令「整个机制全部通过信息反馈」]
    # 停止**不再**靠「等下一帧边界 + 1.5 秒硬取消兜底」：那是用钟去猜
    # 「软停有没有生效」。改成把停止做成信号，和「下一个 chunk」一起 await，
    # 谁先到算谁 —— 停止立即生效、已产出的字照旧保住（走下面同一 `_stopped` 收口）。
    # [停止失效修复 2026-10-23] 必须 stop_event_for（没有就建）：改前用 stop_event
    # （只取不建），而事件只在点停止时才创建 ⇒ 流启动时恒为 None ⇒ 不与信号赛跑
    # ⇒ 点停止后流照跑到底（用户实测「根本停不下来」）。
    _stop_ev = _ctl.stop_event_for(ctx[0], ctx[1]) if ctx else None
    _stream_key = (str(ctx[0]), str(ctx[1])) if ctx else None

    _stream = _stop_raced(
            gw.stream_call(
                model_name,
                system_prompt,
                user_prompt,
                # [kimi 文档口径 2026-11-10] temperature 显式 null ⇒ **不发该字段**
                # （k3.1-pro 官方文档：temperature 不可修改、请勿显式传入）；
                # 缺省 0.5、有值照常发——逐字不变。
                temperature=(None if cfg.get("temperature", 0.5) is None
                             else float(cfg.get("temperature", 0.5))),
                # [F8b] 显式输出帽优先（凝练 computeOutputTokenCap）；None ⇒ 沿用配置
                max_tokens=max_tokens if max_tokens is not None else cfg.get("max_tokens"),
                timeout=cfg.get("timeout"),
                on_status=events.append,
                tools=tools,
                **({"tool_choice": tool_choice} if tool_choice is not None else {}),
                prior_messages=prior_messages or None,
                # [当前轮注入消息事件 2026-10-14] 本轮注入消息（context_preamble/
                # context_injection 的投影）——追加在用户消息之后。默认 None ⇒ 既有
                # 全部调用方（三席/凝练/起草/卡间调起）消息构造逐字不变。
                turn_tail=turn_tail or None,
                # [判断协议改注入 2026-10-14] 「仅本次」下发消息（判断协议投影）——
                # 追加在用户消息之后，**不进轮槽、不固化**；默认 None ⇒ 逐字同旧。
                turn_once=turn_once or None,
                # [F8b/F22 · 2026-10-31] chunk 旁路＋观测因果链
                # [二轮审计] 卡位透给网关（在途台账与 model_call 行的「卡」位）
                on_chunk=on_chunk,
                on_transport=on_transport,
                **({"on_model_phase": on_model_phase} if on_model_phase is not None else {}),
                trace_id=trace_id,
                caller=caller or (f"card:{work_id}/{card_id}" if (work_id or card_id) else ""),
                work_id=work_id,
                card_id=card_id,
                # [批七·成本台账] 宿主给的可信任务身份（pair/session/跳次），
                # 网关 pop 它建本跳活账——不透传给适配器。
                ledger_task=ledger_task,
                # [批三返修②] 发送边界守卫：网关**每次**真实出站前
                # （含同座重试）调用——材料在网关内部重试
                # 边界一样要复核，不能只在进 call_main 前查一次。
                before_send=before_send,
                # [批五·同跳预算] 预算对象直通网关，限制本跳同模型重试的次数。
                hop_budget=hop_budget,
                **({"session_id": session_id} if session_id else {}),
            ),
            _stop_ev, _stream_key)
    try:
        async for ev in _stream:
            if "chunk_type" in ev:
                # 逐字流增量：reasoning 字段类本已是思考；content 类过分流器
                # 切内联标签——两条思考来源汇进同一条 reasoning 通道。
                if ev["chunk_type"] == "reasoning":
                    _tk_inc, _bd_inc = str(ev.get("text") or ""), ""
                else:
                    _tk_inc, _bd_inc = _think_sp.feed(ev.get("text") or "")
                if _tk_inc:
                    _reasoning_parts.append(_tk_inc)                # 攒起来供回传
                    if ctx:
                        _es.emit_token(ctx[0], ctx[1],
                                       "reasoning_chunk", _tk_inc)
                if _bd_inc:
                    _content_parts.append(_bd_inc)                  # 断流时合成终帧用
                    if ctx and stream_content:
                        _es.emit_token(ctx[0], ctx[1],
                                       "content_chunk", _bd_inc)
            elif "content" in ev:
                result = ev
            # [直接停止 2026-10-15] 停位检查放在**本帧处理之后**：这一帧已经收到、
            # 已经累计/已发流，就照收；从**下一帧**起不再接收 ⇒ 既立刻停、又不丢已产出的字。
            if ctx and _ctl.pending_stop(ctx[0], ctx[1]):
                _stopped = True
                break
    except ModelError as exc:
        if hop_budget is None or not getattr(exc, "emitted", False):
            raise
        _interruption = exc
    finally:
        # 消费者 break 出循环时生成器不会自动关闭 ⇒ 显式 aclose，
        # 否则 _stop_raced 的 finally 不跑、在流登记泄漏（停止判据永远为真）。
        await _stream.aclose()
    # 分流器收尾：帧尾可能留着半个标签的残片——按当前归属吐净，不吞字。
    _tk_tail, _bd_tail = _think_sp.flush()
    if _tk_tail:
        _reasoning_parts.append(_tk_tail)
        if ctx:
            _es.emit_token(ctx[0], ctx[1], "reasoning_chunk", _tk_tail)
    if _bd_tail:
        _content_parts.append(_bd_tail)
        if ctx and stream_content:
            _es.emit_token(ctx[0], ctx[1], "content_chunk", _bd_tail)
    if _stop_ev is not None and _stop_ev.is_set() and not result:
        # 停止信号先到（流还没吐终帧）⇒ 与「帧边界停止」同一收口路径
        _stopped = True
    if _interruption is not None and not _stopped:
        _interruption.partial_content = "".join(_content_parts)
        raise _interruption
    if not result and _stopped:
        # 人停断流：把已产出的正文照常交付（工具轮未走完 ⇒ 不产生 tool_calls）。
        # [B2返修·真实终帧] ``stopped`` 标记＝**无真实终帧的合成收口**——
        # 补救占位核销 delivered 必须凭真实终帧，此类结果只记 sent/unverified。
        result = {"content": "".join(_content_parts), "tool_calls": [],
                  "truncated_tool_call": None, "finish_reason": "stop",
                  "tokens_used": 0, "latency_ms": 0, "stopped": True,
                  # [调用来源 2026-11-19] 断流收口也带协议元数据（本轮零调用的
                  # 停止原因如实是 stop，不是协议失败）。
                  "protocol_meta": {
                      "endpoint_protocol": _endpoint_protocol_of(model_name),
                      "declared_text": _endpoint_protocol_of(model_name) == "declared_text",
                      "native_calls": 0, "native_dropped": 0,
                      "native_truncated": 0,
                      "native_finish_tool_calls": False,
                      "finish_reason": "stop"}}
    if not result:
        result = {"content": "", "tool_calls": [], "truncated_tool_call": None,
                  "finish_reason": "stop", "tokens_used": 0, "latency_ms": 0,
                  "stopped": True,
                  "protocol_meta": {
                      "endpoint_protocol": _endpoint_protocol_of(model_name),
                      "declared_text": _endpoint_protocol_of(model_name) == "declared_text",
                      "native_calls": 0, "native_dropped": 0,
                      "native_truncated": 0,
                      "native_finish_tool_calls": False,
                      "finish_reason": "stop"}}
    # result：正文片段明明已经攒进 `_content_parts`，终帧 content 为空时就被覆盖成空串
    # ⇒ 上层读到 chars=0，误判"模型没发言"（实测真模型：正文有、reasoning 也有，
    #   content 却是空的）。这里用**已经收到的正文片段**补回，不拿思考当回复。
    if not str(result.get("content") or "") and _content_parts:
        result = dict(result)
        result["content"] = "".join(_content_parts)
        logger.info("[model] 终帧 content 为空 ⇒ 用已收到的正文片段补回 %d 字",
                    len(result["content"]))
    # [内联思考剥除 2026-11-10] 终帧 content 是网关装配的**权威全文**——
    # 内联标签可能还在里面（分流器切的是 delta 流，终帧另是一路）⇒ 兜底剥净，
    # 保证交付正文/会话块永不见 <think>。
    _stripped = strip_inline_think(str(result.get("content") or ""))
    if _stripped != str(result.get("content") or ""):
        result = dict(result)
        result["content"] = _stripped
    # [DeepSeek 思考回传 2026-10-15] 本轮思考随 result 返回（调用方决定是否回传）。
    # 字段名用协议名 reasoning_content；无思考时为空串（与旧行为逐字兼容——
    # 旧 result 无此键，新增键不改变既有读取）。
    # [占位思考过滤 2026-11-05] echo_fill 端点的 wire 兜底占位串可能被端点/模型
    # 原样回吐成"思考"（历史里每条 assistant 都挂着它 ⇒ 模仿）。它是格式件不是
    # 思考——剥掉，否则它当真思考存进卡面、又当作真思考回注下一轮。
    result["reasoning_content"] = "".join(_reasoning_parts).replace(
        REASONING_PLACEHOLDER, "")
    if tool_choice == "required" and not result.get("stopped"):
        protocol = result.get("protocol_meta") or {}
        calls = result.get("tool_calls") or []
        allowed_tools = {str((tool.get("function") or tool).get("name") or "") for tool in tools or []}
        if (not result.get("terminal_received") or protocol.get("endpoint_protocol") != "native"
                or not protocol.get("native_calls") or not calls
                or any(call.get("name") not in allowed_tools for call in calls)):
            raise ModelError("REQUIRED_TOOL_CALL_MISSING", "端点未返回请求要求的有效原生工具调用。")
    # [2026-10-29 文本工具调用兼容] 有些模型（实弹：deepseek-v4-1-flash-economy）
    # 不用结构化 `tool_calls`，而是把调用写成正文：
    #     <tool_call>{"name": "...", "arguments": {...}}</tool_call>
    # 网关只认 delta.tool_calls ⇒ 这些调用**一个都不执行**，模型却以为改了，
    # 下一轮又挑同样问题（实弹里因此跑到第 23 版）。
    # 这里做兼容：结构化 tool_calls 为空时，把正文里的 tool_call 块解析出来，
    # 只接受**本回合确实给了的工具名**（不在 tools 里的当正文，不当调用）。
    # [调用来源与真实回执 2026-11-19] 这条流终帧解析链产出的调用**不是原生
    # 调用**——按实际端点协议打来源标（declared_text＝宿主声明协议端点的
    # 合法通道；pseudo_compat＝原生端点的正文伪调用），循环侧的派发台账与
    # 事件据此单列，不再冒充 native。
    if not result.get("stopped") and result.get("terminal_received", True) and not result.get("tool_calls"):
        _ep = (result.get("protocol_meta") or {}).get("endpoint_protocol")
        _ep = _ep or _endpoint_protocol_of(result.get("model_used") or model_name)
        if _ep == "declared_text" or allow_native_text_tools:
            parsed = _parse_text_tool_calls(str(result.get("content") or ""))
            allowed = {str(((t or {}).get("function") or t).get("name") or "")
                       for t in (tools or [])}
            parsed = [c for c in parsed if not allowed or c["name"] in allowed]
            _origin = "declared_text" if _ep == "declared_text" else "pseudo_compat"
            for _c in parsed:
                _c["_src_origin"] = _origin
            if parsed:
                result["tool_calls"] = parsed
                result["pseudo_stream_parsed"] = True
    if is_mock():
        model_used = "mock"
    else:
        # [层内兜底 2026-10-21] 实际所用由网关回报（切过人时 ≠ 请求指定的那个）。
        entry = (result.get("model_used") if isinstance(result, dict) else None) or model_name
        model_used = (gw.config.get("models") or {}).get(entry, {}).get("model", entry)
    return result, model_used
