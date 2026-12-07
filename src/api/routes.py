# -*- coding: utf-8 -*-
"""HTTP API 路由。

错误约定：CardNotFoundError→404；CardLockedError→423；请求体校验失败→400；
模型调用失败→502。错误响应 {"error": "说明"}。

Phase 7：
- 新增 /api/works 全套路由（多剧本）。
- messages 主链路：context_assembler 组装 → prompts.build_system_prompt →
  带工具的工具循环（不设轮次封顶）→ parse_proposals → apply_proposals → tool_events。
- 旧路由 /api/canvas、/api/cards... 保留，内部固定转发 work_001（兼容层）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from ..storage import (
    activity, canvas_store, card_db, card_store, event_log, function_store,
    manuscript_store, memory_store, rule_store, session_facade, session_ops,
    session_store, work_store,
)
from ..storage.card_store import CardLockedError, CardNotFoundError
from ..storage.card_store import CardDeleteDeniedError
from ..storage.hash_utils import parse_front_matter, split_body_sections
from ..storage.manuscript_store import ChapterNotFoundError
from . import auto_driver, card_msg, card_proposal, card_tools, control, context_assembler, context_regions, event_stream, message_runner, model_service, progress, prompt_log, prompts, role_room, serial_gate, simple_service, steer, text_tool_rescue, tool_fold, tool_receipt

logger = logging.getLogger("api.routes")

router = APIRouter(prefix="/api")

DEFAULT_WORK_ID = "work_001"  # 兼容层固定转发目标

# [卡片信息结构改造 S2-8] 白名单全集。新键 mission/status_block/requirements 为当前口径；
# 旧键 charter/conclusion/rejections 保留（存量前端与脚本照旧可用，存储层内归一）。
# 两个校验点（新版 PATCH :423 ＋ 兼容层 PATCH :623）共用本集合——改一处即两处同步。
# [权限底座重做 2026-10-12 · 裁定 2] card_type 已移出白名单：类型建卡时定死、
# 运行时不可变，API 层就该拒（早于存储层拒），不再让非法键过白名单后才被存储层拦。
# project_class 从来不在本集合（建卡时随 project 写入），无需处理。
ALLOWED_UPDATE_KEYS = {
    # [依赖关联线 2026-10-16] links＝通信线（原 relations 改名）；relations＝依赖
    # 关联线（新线）——两键并存，PATCH 两条通道共用本集合。
    "title", "tags", "links", "relations", "session_ref",
    "mission", "status_block", "requirements",  # 正文三块·新键
    "conclusion", "rejections", "charter",  # 正文三块·旧键（兼容保留）
    "parent",
    # [自动模式 2026-10-17 · 阶段2冒烟实测补漏] auto_mode 是**用户开关**（U1：
    # 任何卡随时可切），前端 toggleAutoMode 经 PATCH {updates:{auto_mode}} 落库。
    # 本集合漏了它 ⇒ 点击开关被 400「updates 含不允许的键」，开关整体不可用
    # （移植自 Cardlo 时漏抄，冒烟抓到）。
    "auto_mode",
    # [goal 变卡面区域 2026-10-28 · 用户令] goal 内容**给用户直改通道**。
    # 改前这里明确排除 goal（「目标由消息/update_goal 设，不给用户直改通道」），
    # 但用户口径已变：goal 是卡面上的一个区域，用户和父卡都能直接改它。
    # 注意只放 **goal 内容**；goal_state / goal_rounds / goal_id / goal_revision
    # 仍不放——那是目标的状态机，改了会让 fold 与落库对不上。
    "goal",
}
# [phase8.3] status 二态已废除：PATCH 带 status 一律忽略（不报错）

# [卡片编辑机制改造 2026-10-12 · 块1] 读侧块集判据：rd_project → 需求文档
# （requirements），其余（research_project 及未分类存量）→ 需求文档（requirements）。
# card_store.read_card 返回的 body 恒含 requirements 键；此处按根卡 project_class
# 过滤——rd 卡不外露 requirements、换 requirements；其他卡不外露 requirements。
# 存量研发卡的需求文档块内容在 rd 卡上以 requirements 呈现（第三块语义随树类走），
# 零数据删除、零迁移；缺失块返回空串不报错。
def _apply_block_set(result: dict, work_id: str) -> dict:
    """按本树 project_class 过滤 read_card 返回的 body 块键（读侧，纯展示层）。"""
    try:
        pc = card_store._root_project_class(work_id)
    except Exception:  # noqa: BLE001
        pc = ""
    if pc != "rd_project":
        return result  # 非研发卡：body 原样（requirements 已在；requirements 不外露）
    body = result.get("body") or {}
    # [卡片存储迁移 SQLite 2026-10-14] 第三块在库内是**一列**（body["requirements"]）——
    # 研发树的语义名是「需求文档」，读侧外露为 requirements；存储键/列名仍是
    # requirements（「叫什么名」由本树 project_class 决定，盘上不再有区头可判）。
    req = (body.get("requirements") or "").strip()
    result = dict(result)
    result["body"] = {
        "mission": body.get("mission", ""),
        "status_block": body.get("status_block", ""),
        # [goal 变卡面区域 2026-10-28] 本函数是**重建** body，漏一个键就丢一块——
        # goal 与研发树的块集无关（它不随 project_class 改名），原样带上。
        "goal": body.get("goal", ""),
        "requirements": req,
        "history": body.get("history", []),
    }
    return result


# [无闸改造 2026-10-02] MAX_TOOL_ROUNDS 已删除：工具循环不设封顶


def _err(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": message})


# ============================================================
# Request models
# ============================================================

class CreateWorkRequest(BaseModel):
    title: str = Field(min_length=1)


class UpdateWorkRequest(BaseModel):
    title: Optional[str] = None
    ending_derived: Optional[bool] = None


class PatchPositionsRequest(BaseModel):
    positions: dict[str, dict[str, Any]]


class CreateCardRequest(BaseModel):
    title: str = Field(min_length=1)
    source: str
    # [底座收口 T5.b] 缺省"线索"→""：空值由 create_card 按树词表映射
    # （rd→sub_project / research→topic）；「线索」已退役，旧缺省会让
    # 前端 UI 建卡全被闸1 拒。
    card_type: str = ""
    parent: Optional[str] = None
    charter: str = ""
    conclusion: str = ""
    # [自动模式 2026-10-17 · 回灌 5700 G1（019a0f0）] goal＝本卡目标文本。
    # 存储层 create_card 早有 goal 形参，但本模型未声明该字段 ⇒ Pydantic 静默
    # 丢弃 ⇒ HTTP 建的 auto 子卡继承到 auto_mode=1 却 goal 为空、永不点火
    # （只有模型侧 create_card(goal=...) 那条路通——前端/用户建卡断链）。
    # 缺省空串 ⇒ 行为与改造前逐字一致（非 auto 卡、不带 goal 的建卡零变化）。
    goal: str = ""


class PatchCardRequest(BaseModel):
    updates: dict[str, Any] = Field(default_factory=dict)
    history_note: str


# [多进程拆分 2026-11-06] runner 间执行转发入口——卡不归本片时
# _run_message/deliver_now 自查后 POST 到这里，属主进程替调用方跑。
# 只经 runner 直连（runner→runner 打属主端口），不经 web（web 无卡路径
# 会转 0 号，0 号收到后再自查转发也收敛）。
class CtlRunMessageRequest(BaseModel):
    work_id: str
    card_id: str
    content: str = ""
    client_pair_id: Optional[str] = None
    append_user: bool = True
    op: str = ""
    source: Optional[dict[str, Any]] = None
    source_kind: str = "internal"
    act_as: str = ""
    act_meta: Optional[dict[str, Any]] = None
    ctx_card: str = ""
    tool_allow: Optional[list] = None
    profile: str = ""
    prior_extra: Optional[list] = None
    # [批二·按任务缩量 2026-11-20] 本轮可信任务绑定（跨片转发不能丢）。
    task_binding: Optional[dict[str, Any]] = None


class CtlDeliverRequest(BaseModel):
    work_id: str
    card_id: str
    text: str = ""
    steer_text: str = ""
    source_kind: str = "internal"
    source: Optional[dict[str, Any]] = None
    msg_type: str = ""


class CtlReviewStepRequest(BaseModel):
    work_id: str
    review_id: str
    hint: str = ""
    # [步骤身份 2026-11-20 · 批次A第四轮返工] 台账登记的 {batch,draft,
    # next}——跨 runner 转发必须带到属主，执行前复核过期销账。
    expect: Optional[dict] = None


class CtlReviewSnapshotRequest(BaseModel):
    work_id: str
    review_id: str
    caller: str = ""


class CtlReviewResumeRequest(BaseModel):
    work_id: str
    target_id: str
    seat: str = ""
    spawn: bool = True
    source: str = "tool"


class CtlReviewOpenBatchRequest(BaseModel):
    work_id: str
    review_id: str
    focus: str
    members: Optional[list[str]] = None
    target: str = ""
    brief: str = ""
    batch_type: str = "requirements"
    next_members: Optional[list[str]] = None
    expect_batch: str = ""


class CtlAlignKickRequest(BaseModel):
    work_id: str
    align_card_id: str


class PostMessageRequest(BaseModel):
    content: str = Field(min_length=1)
    # [T10-3-3] 重发去重：前端重发时携带被重发那条提问的原 pair_id；正常提问缺省 None。
    pair_id: Optional[str] = None
    # [更新现状按钮改造 2026-10-16] 本轮操作标记（专用通道的入口标记）。
    # 缺省 None/"" ⇒ 普通回合，行为逐字不变；"update_status" ⇒ 「更新现状」专用回合
    # （轮首注入专用任务 + 工具面临时追加 propose_status）。
    op: Optional[str] = None
    # [席位会话 2026-11-18] 目标会话键（card@N）；缺省＝主会话。
    session: Optional[str] = None
    # [可信任务入口 2026-11-20 · B2返修] 明确提交记录的任务绑定：
    # {task_id, rev, text, action, target, accept}——服务端据它对账
    # 「交办动作有没有真派发」。缺省 None ⇒ 普通聊天（不入绑定账）。
    # target 为本卡时可显式给 scope="jurisdiction"，按本卡管辖范围选材。
    task: Optional[dict] = None


# [wb_exec 2026-10-23] 执行体选择（谁干活：WorkBuddy 还是系统自己的模型）
class SetExecBackendRequest(BaseModel):
    backend: str = Field(min_length=1)   # auto | system | wb:<版本>:<模型>


# [wb_exec 2026-10-23 16:20] 执行体**总开关**（手动、运行时生效，不用重启）
class SetWbExecSwitchRequest(BaseModel):
    enabled: bool


# [卡片编辑机制改造 2026-10-12 · 块2] draft/commit 请求体
class DraftRequest(BaseModel):
    kind: str = Field(min_length=1)  # requirements | status（mission 不可经此口）
    feedback: Optional[str] = None
    prev_draft: Optional[str] = None


class CommitRequest(BaseModel):
    kind: str = Field(min_length=1)
    draft: str = ""
    base_hash: str = Field(min_length=1)
    feedback_rounds: int = 0


# [规则卡 2026-10-15] 规则面板/审批通道请求体
class PatchRuleSectionRequest(BaseModel):
    content: str = ""
    base_hash: str = Field(min_length=0, default="")


class RuleCommitSection(BaseModel):
    section: str = Field(min_length=1)
    content: str = ""
    base_hash: str = Field(min_length=0, default="")


class RuleCommitRequest(BaseModel):
    # [2026-11-01 多区起草] sections 数组为规范形（draft_rule_edit 多区草案
    # 一次审批一次落盘）；section/content/base_hash 单区简形保留兼容。
    section: str = ""
    content: str = ""
    base_hash: str = Field(min_length=0, default="")
    sections: list[RuleCommitSection] | None = None
    # [2026-11-14 待决草案表] 批准的是哪条草案——落盘成功即从待决表删（不删
    # 它就一直当待审批弹）。不带＝直发 commit 的兼容调用，没有草案可清。
    draft_id: str = ""


class RuleDismissRequest(BaseModel):
    # [2026-11-14 待决草案表] 新口径 draft_id：处置＝从待决表删（起草卡、
    # 区名从表内记录取，前端不用回传）。card_id:seq 旧口径保留兼容——
    # pending 表建立前的旧草案没有 draft_id，驳回表挡重弹。
    # notify=true ⇒ 给起草卡留一封驳回回执（**只落信不唤起**，用户令「通知不唤起」）。
    draft_id: str = ""
    card_id: str = ""
    seq: int = 0
    notify: bool = True
    sections: list[str] | None = None


# [无内容预设改造 2026-10-02] PatchMethodologyRequest 已删除（方法论库停用）


# ============================================================
# Works 路由
# ============================================================

@router.get("/observe/calls")
async def observe_calls():
    """[2026-10-31 · 用户问「模型调用的状态有监控吗」] 在途模型调用台账（只读）。

    纯事实查询面：此刻哪些调用在跑、谁（caller/卡/席）、多老、多久没吐帧。
    「是不是停了，看状态就知道」——状态在这里。台账不做任何裁决。
    """
    from ..infra import observe as _obs
    calls = _obs.inflight()
    return {"inflight": calls, "endpoint_groups": _obs.group_inflight(calls),
            "pid": os.getpid()}


@router.get("/works")
async def list_works():
    return {"works": work_store.list_works()}


@router.post("/works")
async def create_work(req: CreateWorkRequest):
    result = await work_store.create_work(req.title)
    if "error" in result:
        return _err(400, result["error"])
    # [预设职能 2026-10-24] 建项目即按目录播种(总裁落根卡+其余职能建卡)。
    # fail-open:目录未启用/播种失败不挡建项目,只留痕。
    try:
        from . import function_room as _function_room
        seeded = await _function_room.seed_work(str(result.get("work_id") or ""))
        result["functions_seeded"] = seeded
    except Exception as exc:  # noqa: BLE001
        logger.warning("[works] 职能播种失败(不阻断建项目): %s", exc)
        result["functions_seeded"] = {"error": str(exc)}
    # [规则=项目基建 2026-10-25] 建项目即播种默认规则(通用工作流)。
    try:
        await ensure_rules(str(result.get("work_id") or ""))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[works] 规则播种失败(不阻断): %s", exc)
    return JSONResponse(status_code=201, content=result)


@router.post("/works/{work_id}/functions/seed")
async def seed_work_functions(work_id: str):
    """[预设职能 2026-10-24] 给**存量** work 手动播种目录职能(幂等:
    按 jurisdiction.catalog_code 去重,已播种的条目跳过)。不动 work_025 之类的
    历史数据——播种与否由人显式决定。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    from . import function_room as _function_room
    return await _function_room.seed_work(work_id)


# ============================================================
# [T17-B4] 跨项目导航树（一次请求拿全，避免 N+1）
# ============================================================

#: [左栏标记 2026-11-05 · 用户令] 执行卡家族——静默折叠与「完工未上报」
#: 蓝点的共同适用范围（与 nav_render.js 的 FOLD_QUIET_TYPES 同一份名单）。
_EXEC_CARD_TYPES = frozenset({"worker", "ui", "qa_card", "pm_card"})
#: 「已上报」的判定源＝**事件流**里的回执事件：worker 自动回执 worker_done
#: （历史名 coder_done）、report_up／差事回执 → msg_report。
#: ⚠ 不能读 messages 表——inbox 2026-10-27 已停用（card_tools.py:6148
#: 注释），之后一切卡间消息落成「收件卡的会话事件」（works/{wid}/events/
#: {收件卡}.jsonl，from= 写在 data.content 的 [[card-msg …]] 头里）。
_REPORT_EVENT_TYPES = frozenset({"worker_done", "coder_done", "msg_report"})
_REPORT_FROM_RE = re.compile(r"\bfrom=([^\s\]]+)")
#: 回执与「完工/末次活跃」的时序宽限：自动回执在完工翻转后毫秒级发出、
#: report_up 本身就是卡的最后动作——回执落在活跃前 N 秒内算「本轮已报」。
#: 这个窗也给「续跑刷新」留了机械口：续跑重完工⇒完工时戳翻新，旧回执
#: 落在窗之前 ⇒ 重新亮点（用户令「续跑的卡也要刷新状态」）。
_REPORT_GRACE_MS = 120_000
#: [左栏标记·存量豁免 2026-11-05 · 用户令「存量的卡不要生效，只对未来的卡」]
#: 特征上线时刻＝分界线：**此前**已完工/已被堵的存量卡不亮（用户自己心里有数，
#: 亮一片只会增加管理成本）。统一按 epoch 毫秒比较（_to_ms 归一）。
_MARK_SINCE_ISO = "2026-11-05T16:30:00"
_MARK_SINCE_MS = 1793867400000  # = 2026-11-05T16:30:00+08:00


def _ts_ms(v) -> int:
    """epoch 毫秒容错解析（nav 是关键路径，一个坏值不许炸全表）。"""
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _to_ms(v) -> float:
    """统一时戳→epoch 毫秒：ISO 串／epoch 秒浮点串／epoch 毫秒整数。失败 0。"""
    try:
        if v is None or v == "":
            return 0.0
        if isinstance(v, (int, float)):
            f = float(v)
            return f if f > 1e12 else f * 1000
        s = str(v).strip()
        if not s:
            return 0.0
        try:
            f = float(s)
            return f if f > 1e12 else f * 1000
        except ValueError:
            pass
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return dt.timestamp() * 1000
    except Exception:
        return 0.0


#: 事件流增量扫的状态：每文件一个字节偏移量（事件只 append），只读
#: 「上次扫后新追加」的部分。首扫尾取 64MB——覆盖分界线以来的全部追加；
#: 更早的回执对 post-cutoff 完工没有抵扣力，不值得全量扫（最大文件 365MB）。
_REPORT_TAIL_BYTES = 64 * 1024 * 1024
_report_offsets: dict[str, int] = {}
_report_latest: dict[str, dict[str, float]] = {}   # wid → {from_card: 最新回执ms}
_report_locks: dict[str, threading.Lock] = {}


def _scan_report_events(work_id: str) -> dict[str, float]:
    """扫 works/{wid}/events/*.jsonl 新追加字节里的回执事件，
    返回 {from_card: 最新回执时刻(ms)}（进程内累计，nav 每次构建增量续扫）。"""
    lock = _report_locks.setdefault(work_id, threading.Lock())
    with lock:
        return _scan_report_events_locked(work_id).copy()


def _scan_report_events_locked(work_id: str) -> dict[str, float]:
    latest = _report_latest.setdefault(work_id, {})
    ev_dir = card_store.WORKS_DIR / work_id / "events"
    if not ev_dir.is_dir():
        return latest
    for p in ev_dir.glob("*.jsonl"):
        try:
            st = p.stat()
            size = st.st_size
        except OSError:
            continue
        key = str(p)
        if key not in _report_offsets and st.st_mtime * 1000 < _MARK_SINCE_MS:
            # mtime 早于分界线 ⇒ 不可能有抵扣得动的回执，记满偏移永不再扫
            _report_offsets[key] = size
            continue
        off = _report_offsets.get(key)
        if off is None or size < off:     # 首扫／文件被截断重建 ⇒ 尾取窗口
            off = max(0, size - _REPORT_TAIL_BYTES)
        if size == off:
            continue
        try:
            with open(p, "rb") as f:
                f.seek(off)
                while off < size:
                    raw = f.readline(size - off)
                    if not raw or not raw.endswith(b"\n"):
                        break   # 写入中的行由下一轮扫描接着读
                    off += len(raw)
                    _record_report_time(raw, latest)
                _report_offsets[key] = off
        except OSError:
            continue
    return latest


def _record_report_time(raw: bytes, latest: dict[str, float]) -> None:
    if b"msg_report" not in raw and b"worker_done" not in raw and b"coder_done" not in raw:
        return
    try:
        ev = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return
    if not isinstance(ev, dict) or str(ev.get("type") or "") not in _REPORT_EVENT_TYPES:
        return
    data = ev.get("data")
    if not isinstance(data, dict):
        return
    ts_ms = _to_ms(ev.get("ts") or ev.get("timestamp"))
    frm = _REPORT_FROM_RE.search(str(data.get("content") or ""))
    if frm and ts_ms > latest.get(frm.group(1), 0):
        latest[frm.group(1)] = ts_ms


def _deploy_done_map(work_id: str) -> dict[str, bool]:
    """场卡→差事已正常关账。收口顺序是「先回执后关账」⇒ done 账即报过；
    无账（「无在派差事直置完工」那条路）＝没人报过。"""
    out: dict[str, bool] = {}
    try:
        for d in function_store.deployment_history(work_id, limit=500):
            if str(d.get("venue_kind") or "") == "deploy":
                out[str(d.get("venue_ref") or "")] = True
    except Exception:
        pass
    return out


def _card_obj(m: dict, act: dict, child_count: int, wid: str,
              rep_ms: dict | None = None,
              dep_done: dict | None = None) -> dict:
    """[S1·R-05] 卡对象构造（/api/nav 与 /api/nav/children 共用，一套防漂移）。

    字段集合定格 9 项（S1·R-02 原 8 项 + [左栏接线 步1] card_type）：
    card_id/title/parent/child_count/last_active_at/branch_active_at/
    work_id/state/card_type——克制判据＝每个字段都有已设计的消费方
    （契约文档：docs/exploration/左侧边栏-S1契约-nav接口-20261011.md）。
    work_id＝归属由提供方声明（S1·R-01，前端禁止自行反查推断）；
    state＝生命周期（S1·R-04），存量卡无此字段返回空串（前端按无状态容错）；
    card_type＝卡片类型（左栏定稿「工具卡不进侧栏」的消费方——此前接口不送类型，
    前端无从过滤；存量卡无此字段同样返回空串，前端按未知类型容错）。
    """
    cid = m.get("card_id", "")
    ct = str(m.get("card_type") or "")
    state_s = str(m.get("state") or "")
    rts = float((rep_ms or {}).get(cid) or 0)
    upd_ms = _to_ms(m.get("updated_at"))
    goal_ms = _to_ms(m.get("goal_updated_at"))
    own_ms = _to_ms(act.get(cid, {}).get("own", ""))
    # [左栏标记·蓝点 2026-11-05 · 用户令] 完工/干过活但没向上交差 ⇒ 转圈位
    # 蓝点＋不折叠＋点开即消。三类各一条判据：
    #   worker：completed 且完工时戳≥分界线，且没有晚于完工的回执事件
    #           （续跑重完工⇒完工时戳翻新，旧回执落在宽限窗外 ⇒ 重亮）；
    #   ui    ：无完工态——「会话活跃晚于卡面更新」＝真跑过活，活跃≥分界
    #           线且没交差（report_up 是它的完工宣告）；
    #   qa/pm ：场卡完工必经「先回执后关账」⇒ 有 done 差事账即报过；
    #           完工但没 done 账（无在派差事直置完工）＝没人报过。
    if ct in ("qa_card", "pm_card"):
        unrep = (state_s == "completed" and upd_ms >= _MARK_SINCE_MS
                 and not (dep_done or {}).get(cid))
    elif ct == "worker":
        comp = goal_ms or upd_ms
        unrep = (state_s == "completed" and comp >= _MARK_SINCE_MS
                 and rts < comp - _REPORT_GRACE_MS)
    elif ct == "ui":
        unrep = (own_ms >= _MARK_SINCE_MS and own_ms > upd_ms
                 and rts < own_ms - _REPORT_GRACE_MS)
    else:
        unrep = False
    return {
        "card_id": cid,
        "title": m.get("title", ""),
        "parent": m.get("parent", ""),
        "child_count": child_count,
        "last_active_at": act.get(cid, {}).get("own", ""),
        # [主界面优化 E2] 分支活跃（该卡及其全部子孙最近活跃）现算增列
        "branch_active_at": act.get(cid, {}).get("branch", ""),
        "work_id": wid,
        "state": m.get("state", ""),
        "card_type": m.get("card_type", ""),
        "unreported_done": unrep,
        # [左栏标记·橘红点 2026-11-05 · 用户令] 断连/失败任务＝goal_state
        # =blocked（驱动器放弃位，断连/跑挂都收敛到这；原因在
        # goal_blocked_code/message）。同机制：亮橘红点＋不折叠＋点开即消。
        # 存量豁免：goal_updated_at 在 _MARK_SINCE 之前的 blocked 不亮。
        "goal_blocked": (
            str(m.get("goal_state") or "") == "blocked"
            and _ts_ms(m.get("goal_updated_at")) >= _MARK_SINCE_MS),
    }


#: [nav 缓存 2026-11-04] /api/nav 全量构建 ≈2~13s（每 work 逐卡会话尾扫），
#: 且**每次切页/轮询都重算**——实测连续几发 nav 把服务 loop 独占几十秒，
#: 整页切卡 20~26s。⇒ TTL 5s ＋ single-flight：窗口内直接回缓存（左栏
#: 活跃/未读徽章滞后 ≤5s 可接受——前端本来就 60s 才探一次版本），并发
#: miss 共享同一次构建。env: ECO_NAV_TTL_S。
#: [nav 快照常驻 2026-11-09 · 用户令] 旧实现 miss 仍在请求内同步等 4~6s 全量
#: 重建——首屏必等、过期必卡，与「响应只给快照、重建在后台」的既定口径相悖。
#: ⇒ stale-while-revalidate：过期即后台异步重建（在途任务去重），请求**立刻**
#: 回上一份快照；唯一会等的路径是「服务起后第一份快照还没建好」。
_NAV_TTL_S = float(os.environ.get("ECO_NAV_TTL_S") or 30)
#: [风暴节流 2026-11-25] 重建**间隔下限**：work_073 库已 8.9GB，单轮全量
#: 重建实测 ~195s；TTL 过期 + 前端高频轮询会让重建**背靠背连跑** ⇒
#: web 线程池/GIL 持续饱和 ⇒ 事件循环间歇失声 ⇒ 浏览器 Failed to fetch
#: 突发 ⇒ 可达性闩反复掉。上次完成不满 60s ⇒ 不再开新轮，照旧回旧快照
#: （SWR 语义不变；env: ECO_NAV_MIN_REBUILD_S）。
_NAV_MIN_REBUILD_S = float(os.environ.get("ECO_NAV_MIN_REBUILD_S") or 60)
_nav_cache: dict = {"at": 0.0, "payload": None}
_nav_tasks: dict = {}
_nav_last_done: dict = {}   # loop → 上次重建完成时刻（monotonic）
_nav_preview_tasks: dict = {}


def _nav_rebuild() -> "asyncio.Task":
    """取当前 loop 上的在途 nav 重建任务；没有在跑就起一个。"""
    lp = asyncio.get_running_loop()
    t = _nav_tasks.get(lp)
    if t is not None and not t.done():
        return t
    if time.monotonic() - _nav_last_done.get(lp, 0.0) < _NAV_MIN_REBUILD_S:
        async def _noop():
            return None
        return asyncio.create_task(_noop())

    async def _rebuild():
        try:
            payload = await _build_nav()
            _nav_cache["at"] = time.monotonic()
            _nav_cache["payload"] = payload
            _nav_cache.pop("preview", None)
        except Exception:  # noqa: BLE001 重建失败保旧快照，下次请求再试
            logger.exception("[nav] 后台重建失败（快照保留旧值）")
        finally:
            _nav_last_done[lp] = time.monotonic()

    t = asyncio.create_task(_rebuild())
    _nav_tasks[lp] = t
    return t


@router.get("/nav")
async def get_nav(view: str = ""):
    hit = _nav_cache["payload"]
    if hit is not None and time.monotonic() - _nav_cache["at"] < _NAV_TTL_S:
        return hit
    if hit is None and view == "bootstrap":
        loop = asyncio.get_running_loop()
        preview = _nav_cache.get("preview")
        if preview is None:
            task = _nav_preview_tasks.get(loop)
            if task is None or task.done():
                task = loop.run_in_executor(_NAV_IO, _build_nav_preview)
                _nav_preview_tasks[loop] = task
            preview = await asyncio.shield(task)
            hit = _nav_cache["payload"]
            if hit is not None:
                return hit
            _nav_cache["preview"] = preview
        _nav_rebuild()
        return preview
    t = _nav_rebuild()
    if hit is not None:
        return hit                       # 过期：旧快照先回，新快照后台建
    await asyncio.shield(t)               # 一个浏览器退订时，其他请求仍共享此构建
    return _nav_cache["payload"] or {"projects": []}


def _nav_cards(wid, root_id, metas, act, rep_ms=None, dep_done=None):
    child_count: dict[str, int] = {}
    for meta in metas:
        parent = meta.get("parent")
        if parent:
            child_count[parent] = child_count.get(parent, 0) + 1
    cards = [_card_obj(m, act, child_count.get(m["card_id"], 0), wid, rep_ms, dep_done)
             for m in metas if m["card_id"] != root_id
             and m.get("card_type") not in {"function", "review"}]
    cards.sort(key=lambda c: c["card_id"])
    cards.sort(key=lambda c: c["last_active_at"] or "", reverse=True)
    cards.sort(key=lambda c: c["card_type"] == "role")
    return cards


def _nav_project_header(work, metas, act):
    root_id = work.get("work_card_id", "")
    root_title = next((str(m.get("title") or "").strip() for m in metas
                       if m["card_id"] == root_id), "")
    return {
        "work_id": work["work_id"], "work_card_id": root_id,
        "title": root_title or work.get("title", ""),
        "last_active_at": max([work.get("created_at") or ""]
                              + [a["own"] for a in act.values()]),
        "card_count": len(metas),
    }


def _build_nav_preview():
    """先交付可导航的卡树，活动细节随完整快照补齐。"""
    projects = []
    for work in work_store.list_work_headers():
        wid = work["work_id"]
        root = work.get("work_card_id", "")
        metas = activity.nav_card_metas(wid)
        act = {m["card_id"]: {"own": m.get("updated_at") or ""} for m in metas}
        projects.append({
            **_nav_project_header(work, metas, act),
            "cards": _nav_cards(wid, root, metas, act),
        })
    projects.sort(key=lambda w: w["last_active_at"], reverse=True)
    return {"projects": projects, "nav_pending": True}


async def _build_nav():
    """返回 {"projects": [...]}，供工作区左栏对话导航渲染。

    排序契约（方案 §4.3，服务端负责、前端不重排）：
    - projects 按 last_active_at 降序（list_works 已排好）；
    - 每项目 cards 按 last_active_at 降序，无时间者排末位，
      并列以 card_id 升序稳定收尾（刷新不跳序）；
    - 卡清单从卡文件真身现读（activity.iter_card_metas），活跃度请求时现算、
      不入盘（RD-06）；根卡作为分组头不重复列树（方案 §3.2）；
    - 孤儿卡（parent 指向已删卡）不丢弃：parent 原样返回，前端挂该项目根层末尾。
    既有端点返回结构零改动；/api/works 仅按 B-3 附 last_active_at 并改排序。
    """
    projects = []
    loop = asyncio.get_running_loop()
    for w in await loop.run_in_executor(_NAV_IO, work_store.list_work_headers):
        wid = w.get("work_id", "")
        metas, act, rep_ms, dep_done, open_alarms = await loop.run_in_executor(
            _NAV_IO, _nav_project_facts, wid)
        root_id = w.get("work_card_id", "")
        cards = _nav_cards(wid, root_id, metas, act, rep_ms, dep_done)
        # 职能在独立段展示，归档职能与根卡职能从这段略去。
        try:
            _functions = [
                {
                    "function_id": p.get("function_id", ""),
                    "function_name": p.get("function_name", ""),
                    "duty": (p.get("duty") or {}).get("state") or "active",
                    "watch": list(((p.get("watch") or {}).get("cards")) or []),
                }
                for p in await asyncio.to_thread(function_store.list_profiles, wid)
                if p.get("function_id")
                # [总裁=根卡 2026-10-24 · 用户令「不需要单独的总裁卡,两者一体」]
                # 总裁档案落在根卡上——根卡已在卡列表里(其抽屉有总裁台账面板),
                # 职能段**不再重复列出**总裁,否则看起来像多出一张卡。
                and p.get("function_id") != root_id
                # [旧职能清理 2026-10-24] 归档(撤岗)的不再显示——旧职能已全部
                # 归档,台账与判词留痕在库,不销毁,可复活。
                and (p.get("duty") or {}).get("state") != "archived"
            ]
        except Exception as exc:  # noqa: BLE001
            logger.warning("[nav] 读职能失败 work=%s: %s", wid, exc)
            _functions = []
        # [评审入口 2026-10-29 · 用户令「左侧列表页临时出入口」]
        # 只列**有进行中批次**的评审卡：收口即消失，不留常驻入口。
        # 评审卡不进 cards 列表（离树），所以这里单独一段给前端渲染。
        _reviews: list[dict[str, Any]] = []
        try:
            from ..storage import review_store as _rv
            for _r in await _rv.list_active(wid):
                _rid = str(_r.get("review_card_id") or "")
                if not _rid:
                    continue
                _st = await _rv.status(wid, _rid)
                _tgt = str(_r.get("target") or "")
                # metas 是 list（activity.iter_card_metas 的返回值），不是 dict
                _tgt_title = ""
                for _m in metas:
                    if str(_m.get("card_id") or "") == _tgt:
                        _tgt_title = str(_m.get("title") or "")
                        break
                _reviews.append({
                    "review_card_id": _rid,
                    "target": _tgt,
                    "target_title": _tgt_title or _tgt,
                    "batch": str(_r.get("batch") or ""),
                    "draft": int(_r.get("draft") or 1),
                    "passed": len(_st.get("passed") or []),
                    "total": len(_st.get("members") or []),
                    "all_passed": bool(_st.get("all_passed")),
                })
        except Exception as exc:  # noqa: BLE001 评审入口读不到不影响左栏
            logger.warning("[nav] 读评审入口失败 work=%s: %s", wid, exc)
            _reviews = []
        # [对齐场入口 2026-11-11 · 用户令「对齐卡要在左侧列表，职能卡上方」]
        # 开着的对齐场——散场即消失（一次性场）。成员名带出去，左栏一眼看到谁在对齐。
        _aligns: list[dict[str, Any]] = []
        try:
            from ..storage import align_store as _al
            _meta_by_id = {str(m.get("card_id") or ""): m for m in metas}
            for _a in await _al.list_active(wid):
                _aid = str(_a.get("align_card_id") or "")
                if not _aid:
                    continue
                _parts = []
                for _pid in (_a.get("participants") or []):
                    _pm = _meta_by_id.get(_pid) or {}
                    _parts.append({
                        "card_id": _pid,
                        "title": str(_pm.get("title") or _pid),
                        "ended": _pid in (_a.get("ended") or []),
                    })
                _aligns.append({
                    "align_card_id": _aid,
                    "topic": str(_a.get("topic") or ""),
                    "participants": _parts,
                    "ended": len(_a.get("ended") or []),
                    "total": len(_a.get("participants") or []),
                    "initiator": str(_a.get("initiator") or ""),
                })
        except Exception as exc:  # noqa: BLE001 对齐入口读不到不影响左栏
            logger.warning("[nav] 读对齐入口失败 work=%s: %s", wid, exc)
            _aligns = []
        projects.append({
            **_nav_project_header(w, metas, act),
            "open_alarms": open_alarms,
            "cards": cards,
            # [职能入口 2026-10-22] 职能清单（不在 cards 表里）
            "functions": _functions,
            # [评审入口 2026-10-29] 有进行中批次的评审卡（临时入口）
            "reviews": _reviews,
            # [对齐场入口 2026-11-11] 开着的对齐场（临时入口，职能上方）
            "aligns": _aligns,
        })
    projects.sort(key=lambda w: w["last_active_at"], reverse=True)
    return {"projects": projects}


_NAV_IO = ThreadPoolExecutor(max_workers=2, thread_name_prefix="nav-scan")


def _nav_project_facts(work_id: str):
    # 同一份卡元数据和活跃度既供项目排序，也供卡树。
    metas = activity.nav_card_metas(work_id)
    return (metas, activity.compute_card_activity(work_id, metas),
            _scan_report_events(work_id), _deploy_done_map(work_id),
            len(role_room.list_alarms(work_id, "open")))


@router.get("/nav/children")
async def get_nav_children(work_id: str = "", parent: str = ""):
    """[S1·R-05] 单层直系子卡端点（S2 异步加载：展开才拉，省传输与解析）。

    与 /api/nav 并存（旧前端继续吃全量，S3 前不切换）；cards 复用 _card_obj
    同一套契约（含 work_id/state）。parent 空串＝第一层，实现为**根卡直系**
    （根卡是分组头、其 parent 虽为空串但不进树——与 /api/nav 同口径排除
    根卡本体；显式 parent=根卡 等价同层）。child_count 照算（展开箭头依赖）。
    work_id 不存在→404、parent 非空且不存在→404（与既有「剧本/卡片不存在」
    404 语义对齐）。只答一层直系、无越层参数——防退化成全量遍历。
    孤儿卡（parent 指向已删卡）不出现在 children 任一层，其「挂根层末尾」
    展示仍由 /api/nav 全量承担（与 nav 孤儿契约一致，前端根层兜底）。
    """
    w = work_store.read_work(work_id)
    if w is None:
        return _err(404, f"剧本不存在: {work_id}")
    root_id = w.get("work_card_id", "")
    if parent and not card_store.card_exists(work_id, parent):
        return _err(404, f"卡片不存在: {parent}")
    metas = await asyncio.to_thread(activity.nav_card_metas, work_id)
    child_count: dict[str, int] = {}
    for m in metas:
        p = m.get("parent", "")
        if p:
            child_count[p] = child_count.get(p, 0) + 1
    act = await asyncio.to_thread(activity.compute_card_activity, work_id, metas)
    # [左栏标记·蓝点 2026-11-05] 与 /api/nav 同口径：事件流扫＋差事账。
    rep_ms = await asyncio.to_thread(_scan_report_events, work_id)
    dep_done = await asyncio.to_thread(_deploy_done_map, work_id)
    eff_parent = parent or root_id
    cards = [
        _card_obj(m, act, child_count.get(m.get("card_id", ""), 0), work_id,
                  rep_ms, dep_done)
        for m in metas
        if m.get("parent", "") == eff_parent
        # [职能实体化 A 案 2026-10-22] 职能不进卡树（它们走 functions 段）
        and str(m.get("card_type") or "") not in ("function", "review")
    ]
    # [角色机制 5710] 角色卡 parent=""，不属于任何一层的子卡；根层展开时
    # 一并带上（排最后），否则异步灌段会把左栏的角色行冲掉。
    if not parent:
        cards.extend(
            _card_obj(m, act, 0, work_id, rep_ms, dep_done) for m in metas
            if str(m.get("card_type") or "") == "role"
        )
    # 与 /api/nav 同款两段稳定排序（card_id 升序收尾→活跃降序，刷新不跳序）
    cards.sort(key=lambda c: c["card_id"])
    cards.sort(key=lambda c: c["last_active_at"] or "", reverse=True)
    if not parent:
        cards.sort(key=lambda c: 0 if c.get("card_type") == "role" else -1)
    return {"work_id": work_id, "parent": parent, "cards": cards}


@router.get("/live")
async def get_liveness():
    """只检查服务循环能否处理请求。导航和存储有各自的业务状态。"""
    return {"ok": True}


@router.get("/health")
async def get_health(request: Request):
    """[服务自报 2026-10-25] 这个服务跑的是**哪份代码**？

    改了后端要重启才生效，而「重启了没」全靠人猜 ⇒ 这里把**启动那一刻**
    关键源文件的 mtime 与 git HEAD 报出来：拿它和盘上文件 mtime 一比，
    盘上更新 ⇒ **服务跑的是旧代码，该重启**。

    另外顺带报三样运维要的数：keep-alive 超时、日志目录、当前访问日志行数。
    """
    from . import access_log
    from ..infra import server_log

    stamp = {}
    try:
        stamp = dict(getattr(request.app.state, "build_stamp", {}) or {})
    except Exception:  # noqa: BLE001 取不到就如实报空
        stamp = {}
    logs = card_store.WORKS_DIR.parent / "logs"
    n_access = 0
    try:
        p = logs / "access_log.jsonl"
        if p.exists():
            n_access = sum(1 for _ in p.open("r", encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    lag = None
    lag_serving = None
    try:
        from ..infra import loops as _loops
        lag = round(_loops.loop_lag_ms(), 1)
        # [2026-11-19 返工] 服务循环 B 的迟滞读数——SSE 占满/大流量场景
        # 定责用（A 是跑卡域主循环，web 进程的请求面在 B 上）。
        lag_serving = round(_loops.serving_loop_lag_ms(), 1)
    except Exception:  # noqa: BLE001 仪表没装就如实缺省
        lag = None
        lag_serving = None
    return {
        "ok": True,
        "build": stamp,
        "logs_dir": str(logs),
        "access_log_lines": n_access,
        "access_log_dropped": access_log.dropped_logs(),
        "server_log_dropped": server_log.dropped_logs(),
        "loop_lag_ms": lag,
        "serving_loop_lag_ms": lag_serving,
        "now": time.time(),
    }


@router.get("/nav/running")
async def get_nav_running():
    """[左栏接线 步1] 「谁在跑」总览：当前处于活跃调用中的卡清单。

    左栏定稿要在行尾亮「运行中」转圈（所有 agent 通态——模型每轮可能走很久）。
    此前只有单点问法 /cards/{cid}/progress，一屏几十张卡不可能逐张轮询，故增此口。
    判据＝progress 写点声明的 active 位（终止态 done/error/idle 不复活），
    前端不再靠阶段白名单反推。纯读内存 _store，零写盘、不拦截（RD-02 同口径）。
    进程重启后为空＝当前无运行中，如实反映。
    """
    return {"running": progress.iter_active()}


@router.get("/works/{work_id}/pulse")
async def get_work_pulse(work_id: str, limit: int = 20):
    """画布「活态」：谁在跑 + 最近发生了什么（一次到手）。

    [画布 2026-10-19 · 实时状况] 为什么必须单开一口：
      ① 运行态只在 `progress` 的内存里（**不是**卡片字段），投影（canvas.json）
         是缓存、不能装它——装了就会把"某次运行"冻进缓存，进程重启后还在说"在跑"。
      ② 一屏几十上百张卡，逐张问 `/cards/{cid}/progress` 在 232 卡时是 232 个请求，
         而这里 1 个。
      ③ 活动流要的是"最近发生了什么"，与投影同源（card_history，已滤两类噪音），
         但投影只在 reloadCanvas 时重建；这里每次现读，能反映刚刚的改动。

    返回：
      running: [{card_id, stage, detail, ts}]   —— ts 为 epoch 秒（前端算已跑时长）
      recent:  [{card_id, title, ts, detail}]   —— 最近 limit 条工作事件（时间倒序）
      ts:      服务端当前 epoch 秒
    纯读：不写盘、不拦截、不进模型输入。
    """
    running = [
        r for r in progress.iter_active()
        if str(r.get("work_id") or "") == work_id
    ]
    return {
        "work_id": work_id,
        "running": running,
        "recent": canvas_store.recent_activity(work_id, max(1, min(60, int(limit)))),
        "ts": time.time(),
    }


#: 指纹计算的**专用**线程池（2026-10-25）。
#: 为什么不用默认池：35 个指纹任务（每个都要开一次 SQLite 库、可能等写锁）
#: 会把默认线程池占满 ⇒ **业务自己的** to_thread 工作排队
#: ⇒ 实测一次客户端错误上报被拖到 **6333ms**（访问日志实测）。
#: 专用池有界（8 个）：既拿到并发提速，又不会抢业务的池子。
_FP_EXECUTOR: Optional[ThreadPoolExecutor] = None


def _fp_executor() -> ThreadPoolExecutor:
    """指纹计算的专用线程池（懒建；进程内单例）。"""
    global _FP_EXECUTOR
    if _FP_EXECUTOR is None:
        _FP_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="nav-fp")
    return _FP_EXECUTOR


def _work_fingerprint_sync(wid: str) -> str:
    """[S1·R-06] 单 work 变化指纹：work.json、sessions/*.md 的「路径+大小+mtime」
    全列表哈希，**＋库内 cards.rev**（只读遍历，不侵入任何写路径）。

    〔5715 · 治「切卡卡死」〕改成**同步函数**：调用方（get_nav_version）用
    ``asyncio.to_thread`` 把它挪出事件循环——它是**扫盘**（每 work 扫 work.json ＋
    sessions/*.md ＋ 读 cards.rev）⇒ 放在 async 端点里直接跑会**堵住整个事件循环**
    （前端每 60s 探一次版本 ⇒ 那 60s 里所有请求排队 ⇒ 页面像死了）。

    [卡片存储迁移 SQLite 2026-10-14] 卡片侧改读库内 ``meta.rev``（每次写 +1）——
    理由（方案 §7.1.1）：SQLite 默认 WAL 把写入落在 ``cards.db-wal``，主库文件
    ``cards.db`` 的 mtime 可能不变，靠文件 stat 算指纹会**漏报**「卡片变了」，
    前端就不刷新。rev 不依赖文件系统语义。

    实现层修订两笔（对任务书 T6「mtime 取 max」，如实记录）：
    ① max→列表哈希：纯 max 探测不到删卡——删掉非最新文件 max 不变，S2
      侧栏会挂幽灵卡；仿仓内既有 data_snapshot._fingerprint 同法升级，
      增删改全捕捉；响应契约 {"version","by_work"} 不变。
    ② glob+stat→os.scandir：Windows 下 scandir 的 entry.stat() 直接取
      目录枚举自带数据、免二次 stat，语义不变。
    """
    base = card_store.WORKS_DIR / wid
    entries: list[tuple[str, int, int]] = []
    try:
        st = (base / "work.json").stat()
        entries.append(("work.json", st.st_size, int(st.st_mtime)))
    except OSError:
        pass
    try:
        with os.scandir(base / "sessions") as it:
            for e in it:
                if e.name.endswith(".md") and e.is_file():
                    st = e.stat()
                    entries.append((f"sessions/{e.name}", st.st_size, int(st.st_mtime)))
    except OSError:
        pass                      # work 无 sessions 子目录＝空指纹，合法
    rev = card_db.read_rev(wid)
    h = hashlib.sha256()
    for name, size, mtime in sorted(entries):
        h.update(f"{name}|{size}|{mtime}\n".encode("utf-8"))
    h.update(f"cards.rev|{rev}\n".encode("utf-8"))
    return h.hexdigest()


@router.get("/nav/version")
async def get_nav_version():
    """[S1·R-06] 变化指纹端点（S2 的 60s 探测源：没变零开销、变了重拉+diff）。

    by_work＝各 work 指纹（work 级差分：哪个 work 变了只 diff 哪个）；
    全局 version＝各 work 指纹的复合哈希（确定性、重启可复算——不用内存
    计数器：重启即丢且须侵入全部写路径）。不做 SSE/WebSocket（本系统
    文件即数据、无事件源）；不用目录 mtime（改内容不更新目录 mtime）。
    work 集合＝works/ 下含 work.json 的目录——**不经 work_store.list_works()**：
    其附带活跃度现算（会话尾扫），U2 实测 56ms 占该端点大头；版本探测
    只认目录与文件、不需要 work 元数据。7 works/158 文件指纹本体 0.7ms。
    """
    by_work: dict[str, str] = {}
    try:
        dirs = list(os.scandir(card_store.WORKS_DIR))
    except OSError:
        dirs = []
    wids: list[str] = []
    for e in dirs:
        wid = e.name
        if not wid or not e.is_dir():
            continue
        if not (card_store.WORKS_DIR / wid / "work.json").exists():
            continue
        wids.append(wid)
    # 〔P22 · 治「页面卡顿」· 2026-10-25〕**并发**算指纹。
    # 原来是对每个 work **串行** await 一次 to_thread（35 个 work ＝ 35 次开 SQLite 库
    # 串行等）⇒ 实测 68ms（空载）～ **4387ms**（磁盘忙时，访问日志实测）⇒
    # 左栏每 60 秒探一次版本 ⇒ 一次就能顶掉好几秒。
    # 拆开量过：sessions 目录扫描只要 **2ms**（296 个 .md），
    # 大头是 `card_db.read_rev` 的**逐个开库**（串行 358ms → 并发 **19ms**）。
    # 〔5715 · 治「切卡卡死」〕指纹是**同步扫盘**（每 work 扫 work.json ＋
    # sessions/*.md ＋ 读 cards.rev）⇒ 放线程里跑，**不许堵事件循环**
    # （前端每 60s 探一次版本；堵住＝那 60s 内所有请求排队 ⇒ 页面像死了）。
    if wids:
        loop = asyncio.get_running_loop()
        _fps = await asyncio.gather(*(
            loop.run_in_executor(_fp_executor(), _work_fingerprint_sync, w) for w in wids))
        by_work = dict(zip(wids, _fps))
    h = hashlib.sha256()
    for wid in sorted(by_work):
        h.update(f"{wid}|{by_work[wid]}\n".encode("utf-8"))
    return {"version": h.hexdigest(), "by_work": by_work}


async def _unread_by_card(work_id: str, cards: dict, inbox_rows=None) -> dict[str, int]:
    """未读角标＝「收件箱里 seq 超过该卡读取水位(seen_seq)的那些」。

    〔P21 · 治「切页卡死」· 2026-10-25〕**不扫旧档案**（源二）。
    旧档案块（会话里的 `card:` 块）**从来不参与未读计算**（见 list_card_messages
    注释：unread_by_card 只看 inbox）⇒ 只算角标时扫它纯属白干：
    work_025 有 44 张卡 ⇒ 44 份整会话档案读 ⇒ 实测 1.7~2.1s，
    而左栏角标**每 60 秒**拉一次（nav_system.refreshBadge）⇒ 持续后台负载。

    seen_seq 读取改**并发**（原来 44 次串行 await）。
    """
    cids = list(cards.keys())
    _seqs = await asyncio.gather(
        *(card_db.get_seen_seq(work_id, c) for c in cids),
        return_exceptions=True)
    seen_seq: dict[str, int] = {
        c: (-1 if isinstance(s, BaseException) else int(s))
        for c, s in zip(cids, _seqs)
    }
    rows = inbox_rows if inbox_rows is not None else await card_db.list_inbox(work_id)
    unread: dict[str, int] = {}
    for row in rows:
        target = str(row.get("target_card_id") or "")
        seq = row.get("seq")
        if target and isinstance(seq, int) and seq > seen_seq.get(target, -1):
            unread[target] = 1
    return unread


@router.get("/works/{work_id}/card-messages/unread")
async def list_card_messages_unread(work_id: str):
    """〔P21 · 治「切页卡死」· 2026-10-25〕**只算未读角标**的轻端点。

    与 `/card-messages` 的关系：响应**只有** `unread_by_card` 一个键，
    数值口径**逐字相同**（同一个 `_unread_by_card` 实现，不另写一套）。
    差别只有一个：**不扫旧档案**（源二）⇒ 1.7~2.1s → 毫秒级。

    为什么需要它：左栏未读角标每 60 秒轮询一次，只要一个计数，
    却每次都拖着 44 张卡的整会话档案（= 每分钟一次 1.9 秒的后台负载）。

    旧端点 `/card-messages` **原样保留**（通知面板与画布通信线要 items 全量）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    cards = await asyncio.to_thread(card_store.iter_card_metas, work_id)
    return {"unread_by_card": await _unread_by_card(work_id, cards)}


# ============================================================
# [客户端错误上报 2026-10-25] 连接层失败落盘（前端主动报上来）
# ============================================================

class ClientErrorRequest(BaseModel):
    """前端连接层失败的上报体。字段全可选——上报本身绝不能成为新的失败源。"""
    where: str = ""
    url: str = ""
    name: str = ""
    message: str = ""
    href: str = ""
    ua: str = ""


@router.post("/client-errors")
async def report_client_error(req: ClientErrorRequest):
    """客户端连接层错误 → `logs/client_errors.jsonl`。

    为什么需要这个口：用户看到的「网络错误」（Chrome 的
    `TypeError: Failed to fetch`）发生在**连接层**——请求**压根没进到应用**
    ⇒ 服务端日志（原先只有 500 的 `server_errors.jsonl`）**天然看不见**
    ⇒ 排障只能靠猜（这次先后怀疑了释放策略、事件循环堵死，最后才测到
    uvicorn 5 秒空闲断 keep-alive）。⇒ 由前端把这类失败主动报上来落盘留证。
    """
    from src.api import access_log
    # [2026-10-25] 写盘挪进**专用**写线程：async 端点里同步写盘会堵事件循环
    # （P20 治的病）；共用默认线程池又会被业务占满（实测被拖到 6333ms）。
    await access_log.write_client_error({
        "where": req.where,
        "url": req.url,
        "name": req.name,
        "message": req.message,
        "href": req.href,
        "ua": req.ua,
    })
    return {"ok": True}


#: 旧档案扫描（源二）的**按 work 缓存**（TTL）＋ 每 work 的串行闸。
#:
#: 〔P26 · 2026-10-26 · 治「一个旧页面拖死整个服务」〕实测：
#: 一个**旧版前端**标签页每 60 秒拉一次**全量** card-messages ⇒ 每次都重扫该 work
#: 的全部会话文件（**活卡的会话文件一直在变 ⇒ 解析缓存命中不了**）⇒ 3~8 秒/次；
#: 而它把磁盘/线程池占住 ⇒ **整个服务被拖慢**（实测 nav/running 最慢 2978ms、
#: nav/version 3162ms 都是被它拖的；另一次实测**页面 DCL 106683ms —— 106 秒**）。
#: ⇒ 前端已改（角标走轻端点 scope=recent），但**旧 bundle 还在跑** ⇒
#:   服务端也必须扛得住：同一 work 的重复扫描**合并**（TTL 内复用）＋ 串行闸
#:   （不占满线程池）。
#:   ⇒ 顺带说明：为什么解析缓存救不了——**活卡的会话文件每次写都变** ⇒
#:     stamp 变 ⇒ 缓存失效 ⇒ 只能靠这里的 TTL 合并。
_ARCHIVE_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
#: 旧档案 items 的缓存时长（秒）。前端轮询是 60 秒 ⇒ 取 120 秒可合并掉约一半。
_ARCHIVE_TTL = 120.0
_ARCHIVE_LOCKS: dict[str, asyncio.Lock] = {}

#: 〔2026-10-31 · 治「疯狂占内存」〕旧档案扫描的**投影字段**。
#:
#: 病根：这个扫描把该 work **每张卡的整份会话**都解析出来并常驻
#: （work_027 实测：12 张卡 = 2.96GB 常驻；单张 117MB 的会话峰值 909MB
#: ⇒ 撑穿整机 commit ⇒ dwm 被挤掉 ⇒ 桌面黑 ＋ 服务 MemoryError 崩溃）。
#: 而它真正要的只是「有没有 ``card:`` 块 ＋ 头几行 ＋ 摘要前 80 字」⇒
#: 投影读（``content`` 截断到 8KB）后同一扫描 ≈ 30MB。
_ARCHIVE_PROJECT = ("actor", "content", "seq", "ts", "from")


async def _old_archive_items(work_id: str, cards: dict) -> list[dict[str, Any]]:
    """旧档案里的 card: 块（**带按 work 的 TTL 缓存 ＋ 串行闸**）。"""
    now = time.monotonic()
    hit = _ARCHIVE_CACHE.get(work_id)
    if hit is not None and (now - hit[0]) < _ARCHIVE_TTL:
        return list(hit[1])
    lock = _ARCHIVE_LOCKS.setdefault(work_id, asyncio.Lock())
    async with lock:
        # 拿到闸后再查一次（等闸期间别人可能已经扫完 ⇒ 直接复用）
        hit = _ARCHIVE_CACHE.get(work_id)
        if hit is not None and (time.monotonic() - hit[0]) < _ARCHIVE_TTL:
            return list(hit[1])
        out: list[dict[str, Any]] = []
        # 〔2026-10-31〕**投影读**：只要摘要与头行，别整份解析并常驻每张卡的会话。
        _all_blocks = await asyncio.gather(
            *(session_facade.read(work_id, cid, project=_ARCHIVE_PROJECT)
              for cid in cards))
        for cid, blocks in zip(cards.keys(), _all_blocks):
            for b in blocks:
                if not str(b.get("actor") or "").startswith("card:"):
                    continue
                content = str(b.get("content") or "")
                hdr = card_msg.parse_header(content)
                fmt_ok = hdr is not None
                sender = str(b.get("from") or "") or (hdr or {}).get("from", "")
                msg_id = (hdr or {}).get("id") or f"unparsed-{cid}-{b.get('seq', '')}"
                out.append({
                    "id": msg_id,
                    "ts": b.get("ts") or "",
                    "seq": b.get("seq"),
                    "from_card": sender,
                    "from_title": (cards.get(sender) or {}).get("title", ""),
                    "to_card": cid,
                    "msg_type": (hdr or {}).get("type", ""),
                    "type_display": card_msg.display_of((hdr or {}).get("type", "")) if fmt_ok else "",
                    "summary": card_msg.strip_header(content),
                    "format_ok": fmt_ok,
                })
        _ARCHIVE_CACHE[work_id] = (time.monotonic(), list(out))
        return out


@router.get("/works/{work_id}/card-messages")
async def list_card_messages(work_id: str, limit: int = 200, scope: str = "all"):
    """[迭代四 K4] 卡间消息通知端点（B4「不得静默」的数据面；纯读、零新增存储）。

    **数据源＝inbox 收件箱**（[卡片端点改读收件箱 2026-10-15]）：卡间信已改落
    收件箱（card_db.append_inbox），本端点随之改读同一张表——待处理从此是**显式
    状态**（status），不再靠 find_pending 从对话块顺序推导。

    响应结构**逐键不变**（前端零改动的硬依据）：`items` ＋ `unread_by_card`。
    - `items` ＝ **inbox 全量（含 consumed）∪ 旧档案扫描的 `card:` 块**，按 `ts`
      倒序、`msg_id` 去重。两源并存是**过渡形态**：旧机制的信没进 inbox，不并
      进去那 953 条历史就在通知面板里消失（V3）。同一 msg_id 不会双源出现
      （旧机制的落对话块、新机制的落收件箱），去重只是防御。
    - `format_ok`：inbox 行都是结构化写入的 ⇒ 恒 `true`；只有旧档案块可能头行
      解析失败（前端据此归「格式异常」分组，恒真不影响分组正确性）。
    - `summary` ＝ 剥掉首行机器头行后的正文前 80 字（两源同语义，前端展示不变）。
    - `type_display` 仍由**后端**从注册表取（前端零硬编码；未知类型返回 code）。
    - `unread_by_card`：**只**看 inbox 的 `status=pending`，每卡二值计 1，无 pending
      的卡不出现在字典里。旧机制那套 find_pending 推导在此退役。
    - `card_msg_consumed` 打点**已移除**（同批）：该打点的语义是「端点侧发现信已
      被处理」，而 inbox 下 consumed 事实由 `card_db.mark_consumed` 在回合收口时
      落库（message_runner），端点不必再推断。本端点仍**纯读**——本次是删写、
      不是加写。（`card_msg.mark_consumed` 函数本体保留，退役归化石清理批次。）
    - 性能口径如实：inbox 侧是单表索引查询（idx_inbox_work / idx_inbox_target），
      比旧的逐卡整档扫描省得多；但按上面第一条，**旧扫描仍在跑**（历史源），
      故总耗时暂未净改善——两源并存到化石清理批次退役旧源为止（不在本任务）。
      〔P21 · 2026-10-25〕两处收敛：① 未读计算与 seen_seq 读取搬进
      `_unread_by_card`（**并发**读 seen_seq，原来 44 次串行 await）；
      ② 只算未读的场景（**左栏角标每 60 秒轮询一次**）改走
      `/card-messages/unread`——**不扫旧档案**，1.7~2.1s → 毫秒级。
      本端点保留 items 全量语义（通知面板与画布通信线要用）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    cards = await asyncio.to_thread(card_store.iter_card_metas, work_id)
    items: list[dict[str, Any]] = []
    unread_by_card: dict[str, int] = {}
    seen: set[str] = set()

    # ── 源一：收件箱（新机制，含 consumed）────────────────────────────
    _inbox_rows = await card_db.list_inbox(work_id)
    # 未读口径与 /card-messages/unread **共用同一份实现**（不另写一套，见 _unread_by_card）
    unread_by_card = await _unread_by_card(work_id, cards, inbox_rows=_inbox_rows)
    for row in _inbox_rows:
        msg_id = str(row.get("msg_id") or "")
        sender = str(row.get("from_card") or "")
        target = str(row.get("target_card_id") or "")
        msg_type = str(row.get("type") or "")
        # 正文＝剥掉首行机器头行（与旧档案源同语义：summary 不含 [[card-msg …]]）
        summary = card_msg.strip_header(str(row.get("content") or ""))
        items.append({
            "id": msg_id,
            "ts": row.get("created_at") or "",
            "seq": row.get("seq"),
            "from_card": sender,
            "from_title": (cards.get(sender) or {}).get("title", ""),
            "to_card": target,
            "msg_type": msg_type,
            "type_display": card_msg.display_of(msg_type),
            "summary": summary,
            # inbox 行全部经 _h_send_card_message 结构化写入 ⇒ 无解析失败形态
            "format_ok": True,
        })
        if msg_id:
            seen.add(msg_id)
        # [取消 inbox 状态机 2026-10-22 · D25] 未读不再看 status（那个位已删），
        # 改为「该卡读取水位之后收到的消息」——即真实未处理的那批。
        # 〔P21〕判定搬进 _unread_by_card（与 /card-messages/unread 同一份实现）。

    # ── 源二：会话档案里的 card: 块（旧机制，仅存量）──────────────────
    # 〔5715 · 治「切卡卡死」〕**并发读**（原来逐张 await ⇒ 44 张卡串行 1.6~4.5s）。
    # 内容口径逐字不变（items 仍含全部旧档案块），只是把 N 次等待变成 1 轮并发。
    #
    # 〔P25 · 2026-10-26 · 「页面的内容存进内存态」〕`scope="recent"` ⇒ **不扫旧档案**
    # （只回 inbox 的信）。为什么需要：画布页首屏那条 `card-messages?limit=200`
    # 实测 **4417ms**（旧档案扫描：20 张卡 / 16427 块 ⇒ 读 1308ms ＋ 解析 802ms），
    # 而它把同一时刻的 `nav/version`（4239ms）、`rule`（2262ms）**全拖慢** ⇒ 整页卡。
    # 而画布的通信线**只画 30 分钟内的信** ⇒ 旧档案（历史遗留）本就不在窗口内
    # ⇒ 画布页改用 scope=recent ⇒ 首屏不再有那条 4.2 秒的请求。
    # 默认 scope="all" 逐字不变（通知面板要看全部历史，含旧档案）。
    if str(scope or "all").lower() != "recent":
        # 去重仍在这里做（inbox 源已把 msg_id 记进 seen ⇒ 同一 id 不双出）
        for _it in await _old_archive_items(work_id, cards):
            if _it.get("id") in seen:
                continue
            items.append(_it)

    items.sort(key=lambda x: str(x["ts"]), reverse=True)
    if limit >= 0:
        items = items[:limit]
    return {"items": items, "unread_by_card": unread_by_card}


@router.get("/works/{work_id}/canvas")
async def get_work_canvas(work_id: str):
    work = await asyncio.to_thread(work_store.read_work, work_id)
    if work is None:
        return _err(404, f"剧本不存在: {work_id}")
    # [画布第二步 D2] 读路径合并：positions 由用户坐标存储供给，canvas.json
    # 只出派生数据——响应结构逐键不变（V5），前端零改动（L5）。
    # [画布重构 2026-10-15] 用户坐标的真相来源从 layout.json 换成 cards 表的
    # 坐标列，**本行的键名、类型、嵌套形状一字未动**。
    # [重建重做 2026-11-03] load 命中脏标记会**全量重建**——挪进线程，
    # 不在事件循环里跑（脏时重建是秒级库读＋会话尾扫）。
    data = await asyncio.to_thread(canvas_store.load, work_id)
    data["positions"] = await canvas_store.load_positions(work_id)
    # [职能实体化 A 案 2026-10-22] 职能不进交付树：画布卡列表里滤掉它们
    # （它们走下面单独附的 functions，画成顶部一排的观察者节点）。
    data["cards"] = [c for c in (data.get("cards") or [])
                     if str(c.get("card_type") or "") not in ("function", "review")]
    # [画布职能层 2026-10-22 · 用户令「再在画布上，也把角色卡都显示出来，显示在
    # 最顶上一排，角色卡与卡片之间的信息互动也一并表现」] 职能不进 cards 表 ⇒
    # canvas 投影里天然没有它们。这里单独附一份（含 watch 目标），前端画成
    # 顶部一排的独立节点 + 到被关注卡的虚线。读失败不影响出图（fail-open 空表）。
    try:
        _root_id = work.get("work_card_id") or ""
        data["functions"] = [
            {
                "function_id": p.get("function_id", ""),
                "function_name": p.get("function_name", ""),
                "duty": (p.get("duty") or {}).get("state") or "active",
                "watch": list(((p.get("watch") or {}).get("cards")) or []),
            }
            for p in await asyncio.to_thread(function_store.list_profiles, work_id)
            if p.get("function_id")
            # [总裁=根卡 2026-10-24] 总裁档案在根卡上——根卡已是画布主节点,
            # 顶部职能排不再重复画一个总裁节点(用户令:两者一体,不单出)。
            and p.get("function_id") != _root_id
            # [旧职能清理 2026-10-24] 归档的不画(撤岗留痕,不显示)。
            and (p.get("duty") or {}).get("state") != "archived"
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[canvas] 读职能失败 work=%s: %s", work_id, exc)
        data["functions"] = []
    return data


@router.patch("/works/{work_id}/canvas/positions")
async def patch_work_positions(work_id: str, req: PatchPositionsRequest):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    # 响应信封逐字段不变（不变量 L5：前端零改动是本次换存储的硬边界）。
    # ★ 信封在**端点层**成形而不是存储层：存储层只回"合并后的全量坐标"，
    # "version" 这个历史包袱由 API 层扛着——存储层不该知道有个 layout 文档
    # 版本号可言（layout.json 已退役）。
    return {"version": 1,
            "positions": await canvas_store.merge_positions(work_id, req.positions)}


@router.post("/works/{work_id}/cards")
async def create_work_card(work_id: str, req: CreateCardRequest):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    if req.source not in card_store.ALLOWED_SOURCE:
        return _err(400, f"source 非法: {req.source}，只允许 {list(card_store.ALLOWED_SOURCE)}")
    # [规则节点 2026-10-28 · 用户令「手动不能建，所有项目都带一张规则卡」]
    # 规则随项目自带（works/<w>/rules.md），不是可以手动建的卡：
    # 建出来会是一张不挂模型、不挂对话、没有工具的死卡，只会让人以为规则存在。
    if str(req.card_type or "") == "rule":
        return _err(400,
                    "规则不是可以手动建的卡——它随项目自带（项目文件夹里的 rules.md），"
                    "在右侧「规则」面板里直接改。")
    try:
        result = await card_store.create_card(
            work_id, req.title, req.source,
            card_type=req.card_type, parent=req.parent,
            charter=req.charter, conclusion=req.conclusion,
            goal=req.goal,   # [自动模式 G1] HTTP 建卡透传 goal（缺省空=不变）
        )
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")
    if "error" in result:
        return _err(400, result["error"])
    return JSONResponse(status_code=201, content=result)


@router.get("/works/{work_id}/cards/{card_id}")
async def get_work_card(work_id: str, card_id: str, projection: str = ""):
    """读卡。``?projection=meta`` ⇒ **只回 meta**（窄投影，见下）。

    [窄投影 2026-11-20 · 性能批次一] 默认契约**逐字不变**（``{meta, body}``
    ＋按卡型附 role/function/ceo）。``projection=meta`` 是**新增**的一档：
    只回 ``{"meta": {...}}``、**没有 body 键**——首屏（面包屑/空态/角色卡
    自动展开/模型徽标）只要 meta，正文是右栏「卡详情」的区域载荷，
    那个区域展开时再读全文。

    为什么值得单开一档：实测 work_073/card_007 的整张卡面 530KB 的 JSON 里
    **99.5% 是 body**（requirements 285KB ＋ 1800+ 行 history 201KB ＋
    status_block 17KB），meta 只有 2.7KB。首屏等这 500KB 是纯浪费。
    """
    if await asyncio.to_thread(work_store.read_work_header, work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    if projection == "meta":
        # 窄投影：正文不读。角色卡/职能卡的角色与职能摘要同属「右栏载荷」，
        # 首屏不需要 ⇒ 这里不拼（省掉 role_summary / function_summary 两次读）。
        try:
            return await card_store.read_card_meta(work_id, card_id)
        except CardNotFoundError:
            return _err(404, f"卡片不存在: {card_id}")
        except CardLockedError:
            return _err(423, "卡片被占用，请稍后重试")
    try:
        result = await card_store.read_card(work_id, card_id)
    except CardNotFoundError:
        return _err(404, f"卡片不存在: {card_id}")
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")
    # [角色机制 5710 v2] 角色卡读侧附独立结构（六节/判断簿/警报簿），
    # 不让通用三块冒充角色卡结构。
    if str((result.get("meta") or {}).get("card_type") or "") == "role":
        result = _apply_block_set(result, work_id)
        result["role"] = await role_room.role_summary(work_id, card_id)
        return result
    # [预设职能 2026-10-24] 职能卡读侧附台账动态面(职责书/观点簿/警报簿/指令簿);
    # 根卡若已职能化(总裁)也附带其职能身份摘要。fail-open:拼不出不挡读。
    try:
        if str((result.get("meta") or {}).get("card_type") or "") == "function":
            result = _apply_block_set(result, work_id)
            from . import function_room as _function_room
            result["function"] = _function_room.summary(work_id, card_id)
            return result
    except Exception as _exc:  # noqa: BLE001
        logger.warning("[cards] 职能卡面拼装失败 work=%s fn=%s: %s",
                       work_id, card_id, _exc)
    # [卡片编辑机制改造 2026-10-12 · 块1] 读侧按块集判据过滤 body 键
    result = _apply_block_set(result, work_id)
    # [总裁制 P1 2026-10-24] 根卡已职能化(总裁档案落根卡)⇒ 附总裁职能摘要
    # (观点簿/决策簿/警报簿)。总裁的 card_type 仍是 project——身份在档案表,
    # 不改类型;读侧附带,前端与模型都能看到"这张根卡同时是总裁"。
    try:
        _root_id = work_store.work_card_id_of(work_id) or ""
        if card_id == _root_id:
            from . import function_room as _function_room
            _prof = _function_room.function_meta_for(work_id, card_id)
            if _prof:
                result["ceo"] = _function_room.summary(work_id, card_id)
    except Exception as _exc:  # noqa: BLE001
        logger.warning("[cards] 总裁摘要拼装失败 work=%s: %s", work_id, _exc)
    return result


# ============================================================
# [评审浮窗 2026-10-29] 子卡对话页右侧浮窗的唯一数据源
#
# 用户口径（2026-10-29，第一手）：
#   「有进行中的批次才出现，收口就消失。没有评审时界面上什么都不多。」
# ⇒ 这个端点**只回答"现在该不该出现、出现了显示什么"**，不承载过程流：
#   过程流走 `/cards/{rid}/stream`（SSE，与普通卡同一条通道，含逐字流）。
# ============================================================
class ReviewRerunRequest(BaseModel):
    seat: Optional[str] = None


@router.post("/works/{work_id}/cards/{card_id}/review/rerun")
async def rerun_review(work_id: str, card_id: str,
                       req: Optional[ReviewRerunRequest] = None):
    """把停在 pending 的评审批次**续上**（人工入口＝正卡续跑同一链）。

    [2026-10-29] 轮循环是进程内的 task，重启就断了；批次状态还留在库里
    （active、有人 pending）⇒ 重启后没人推它，就永远卡着。这个入口让
    「重启后继续」成为可能，不用等人手动去戳子卡。

    [2026-11-25 · 任务书] 改走 ``request_resume``——与正卡 ``resume_review``
    同一链：台账登记、共享去重身份、异步转属主、``expect`` 随链复核；
    可选 ``seat`` 点名调起某一席的合法步骤。
    """
    from . import review_runner as _rr
    from ..storage import review_store as _rv

    rid = await _rv.review_card_of(work_id, card_id)
    if not rid:
        return {"ok": False, "error": "这张卡没有伴生评审卡"}
    seat = str(req.seat or "").strip() if req else ""
    res = await _rr.request_resume(work_id, card_id, seat=seat,
                                   source="api")
    if not res.get("ok"):
        return {"ok": False, "error": str(res.get("error") or "resume_failed"),
                "message": str(res.get("message") or "")}
    return res


@router.get("/works/{work_id}/cards/{card_id}/review-status")
async def get_review_status(work_id: str, card_id: str):
    """子卡的伴生评审卡状态。

    ``has_review=False`` ⇒ 这张卡没有伴生评审卡（不是子项目/课题卡）；
    ``active=False``   ⇒ 有评审卡但没有进行中的批次（浮窗**不出现**）。

    收口后 `batch` 为空 ⇒ 前端据此把浮窗收掉（"收口就消失"）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    from ..storage import review_store as _rv

    rid = ""
    try:
        rid = await _rv.review_card_of(work_id, card_id)
    except Exception as exc:  # noqa: BLE001 读不到＝没有评审卡，不报错
        logger.warning("[review-status] 配对读取失败 work=%s card=%s: %s",
                       work_id, card_id, exc)
        return {"ok": True, "has_review": False, "active": False}
    if not rid:
        return {"ok": True, "has_review": False, "active": False}

    try:
        st = await _rv.status(work_id, rid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[review-status] 读状态失败 rid=%s: %s", rid, exc)
        return {"ok": True, "has_review": True, "active": False,
                "review_card_id": rid}

    # 成员 id → 中文名（职能表；总裁也在表里，函数名就叫"总裁"）
    names: dict[str, str] = {}
    try:
        from ..storage import function_store as _fs
        for p in _fs.list_profiles(work_id) or []:
            fid = str(p.get("function_id") or "")
            if fid:
                names[fid] = str(p.get("function_name") or fid)
    except Exception:  # noqa: BLE001 名字取不到就用 id
        pass

    # 被评卡标题：窗口标题写「评审 · 需求文档整理」，让人一眼知道在评什么
    target_title = ""
    try:
        target_title = str((await card_store.read_card(
            work_id, card_id)).get("meta", {}).get("title") or "")
    except Exception:  # noqa: BLE001
        pass

    # [评审窗口 2026-10-29 · 用户令「你的信息显示根本没有优化」]
    # 前端要的不是"某某发言 2269 字"这种流水账，而是**每个人现在什么态度、
    # 要求改什么**。所以这里把本批次每人**最后一条发言原话**带出去。
    # [venue] 场会话＝评审卡主会话（开批时已物理清空，全是本批的）；
    # 席位回复块带 `from=席位`——按它分人，不再靠首行名字标记猜。
    opinions: dict[str, dict[str, str]] = {}
    try:
        from ..storage import session_facade as _sf
        _blocks = await _sf.read(work_id, rid) or []
        if isinstance(_blocks, dict):
            _blocks = _blocks.get("blocks") or []
        for _b in _blocks:
            if str(_b.get("actor") or "") != "assistant":
                continue
            _fid = str(_b.get("from") or "")
            if _fid not in names:
                continue
            _content = str(_b.get("content") or "")
            if not _content.strip():
                continue
            opinions[_fid] = {"text": _content.strip(),
                              "ts": str(_b.get("ts") or "")}
    except Exception as exc:  # noqa: BLE001 取不到意见就只给状态
        logger.warning("[review-status] 读意见失败 rid=%s: %s", rid, exc)

    return {
        "ok": True,
        "has_review": True,
        "active": bool(st.get("batch")),
        "review_card_id": rid,
        "target": card_id,
        "target_title": target_title,
        "batch": str(st.get("batch") or ""),
        "draft": int(st.get("draft") or 1),
        "members": list(st.get("members") or []),
        "passed": list(st.get("passed") or []),
        "pending": list(st.get("pending") or []),
        "member_names": {m: names.get(m, m) for m in (st.get("members") or [])},
        "opinions": opinions,
        "all_passed": bool(st.get("all_passed")),
        "verdict": str(st.get("verdict") or ""),
    }


@router.get("/works/{work_id}/cards/{card_id}/align-status")
async def get_align_status(work_id: str, card_id: str):
    """这张卡当前作为成员参与的开着对齐场（卡侧浮窗判据，同 review-status 口径）。

    ``has_align=False`` ⇒ 不在任何开着的场里（浮窗不出现）；
    散场 ⇒ active=False ⇒ 前端把浮窗收掉（"散场就消失"）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    from ..storage import align_store as _al

    try:
        it = await _al.active_of(work_id, card_id)
    except Exception as exc:  # noqa: BLE001 读不到＝没有对齐场，不报错
        logger.warning("[align-status] 读取失败 work=%s card=%s: %s",
                       work_id, card_id, exc)
        return {"ok": True, "has_align": False, "active": False}
    if not it:
        return {"ok": True, "has_align": False, "active": False}

    # 成员 id → 卡标题（浮窗名单用）
    # [2026-11-19 性能批次二] 窄投影：只要 id→标题映射，不再全表捞 meta
    # （iter_card_metas SELECT * ＋ 边表叠算——轮询面上每次白付）。
    names: dict[str, str] = card_store.iter_card_titles(work_id) or {}
    ended = [str(x) for x in (it.get("ended") or [])]
    parts = [{
        "card_id": pid,
        "title": names.get(pid, pid),
        "ended": pid in ended,
    } for pid in (it.get("participants") or [])]
    return {
        "ok": True,
        "has_align": True,
        "active": True,
        "align_card_id": str(it.get("align_card_id") or ""),
        "topic": str(it.get("topic") or ""),
        "participants": parts,
        "ended": ended,
        "total": len(parts),
        "initiator": str(it.get("initiator") or ""),
        "opener": str(it.get("opener") or ""),
    }


# ============================================================
# [wb_exec 2026-10-23] worker 卡的**执行体选择**（谁干活：WorkBuddy 还是系统自己的模型）
#
# 为什么不复用 `PUT /api/settings/model-overrides/{wid}/card/{cid}`：
# 那个端点是**整行替换**（`model_override.put_row` 覆盖 cards[card_id]），
# 只带 ``exec_backend`` 提交会把这一行原有的 model/fallbacks/bindings **抹掉**。
# ⇒ 这里另开**读-改-写**的专用端点：只改 exec_backend 一项。
# ============================================================
@router.get("/works/{work_id}/cards/{card_id}/exec-backend")
async def get_exec_backend(work_id: str, card_id: str):
    """读这张卡的执行体选择 ＋ 上次实际路由到的模型（卡面 UI 用）。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    try:
        # [窄投影 2026-11-20 · 性能批次一] 这里**只需要 card_type**，
        # 原来走 read_card（SELECT *）⇒ 大卡上白付 500KB 正文 IO 与解析
        # （实测 work_073/card_007 的 body 530KB 里 requirements 285KB、
        # history 201KB）。改走 meta 窄读：只取归属与类型那组小列。
        card = await card_store.read_card_meta(work_id, card_id)
    except CardNotFoundError:
        return _err(404, f"卡片不存在: {card_id}")
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")

    from .wb_exec import bridge as _wb_bridge
    from .wb_exec import config as _wb_config
    cfg = _wb_config.load()
    row = {}
    try:
        from ..storage import model_override as _mo
        row = _mo.get_row(work_id, card_id) or {}
    except Exception:  # noqa: BLE001 读不到就当没设
        row = {}
    backend = str(row.get("exec_backend") or "auto").strip() or "auto"
    routed = row.get("last_routed")
    if not isinstance(routed, dict):
        routed = None
    # ★★ **"这张卡能不能走执行体"由后端说了算**（2026-11-04 用户令：
    #   「验收卡、pm卡，本质上应该和 worker 卡用一套路由机制」⇒ 卡型白名单配置化
    #   ⇒ **前端不再自己判卡型**（以前是 `card_type === "worker"` 硬编码 ⇒
    #   验收卡/执笔卡看不到入口 ⇒ 看起来像"分开的路由")）。
    card_type = str((card.get("meta") or {}).get("card_type") or "")
    delegable_types = cfg.delegable_card_types or ("worker", "qa_card", "pm_card")
    return {
        "ok": True,
        "card_id": card_id,
        "card_type": card_type,
        "delegable": card_type in delegable_types,
        "delegable_card_types": list(delegable_types),
        "enabled": bool(cfg.enabled),
        "backend": backend,
        "routed": routed,
        "options": _wb_exec_options(cfg),
    }


@router.put("/works/{work_id}/cards/{card_id}/exec-backend")
async def put_exec_backend(work_id: str, card_id: str, req: SetExecBackendRequest):
    """改这张卡的执行体选择（**只改 exec_backend**；下一回合生效）。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    backend = str(req.backend or "").strip()
    if not backend:
        return _err(400, "backend 不能为空")
    if backend not in ("auto", "system") and not backend.startswith("wb:"):
        return _err(400, f"backend 非法: {backend}")
    from .wb_exec import config as _wb_config
    cfg = _wb_config.load()
    valid = {o["value"] for o in _wb_exec_options(cfg)}
    if backend not in valid:
        return _err(400, f"该执行体不存在: {backend}")
    try:
        from ..storage import model_override as _mo
        cur = _mo.get_row(work_id, card_id) or {}
        new_row = dict(cur)
        new_row["exec_backend"] = backend
        _mo.put_row(work_id, card_id, new_row, src="manual")
    except Exception as exc:  # noqa: BLE001
        logger.error("[wb_exec] 写 exec_backend 失败 card=%s: %s", card_id, exc)
        return _err(500, f"写执行体失败: {exc}")
    return {"ok": True, "card_id": card_id, "backend": backend,
            "note": "已保存；下一回合生效（在跑的回合不打断）"}


# ============================================================
# [wb_exec 2026-10-23 16:20] 执行体**总开关**
#
# 用户令：*"再做一个手动开关，开启走workbuddy，关闭走系统模型"*
#
# **运行时生效**（写 config/wb_exec_switch.json，**不用重启 5700**）：
#   开 ⇒ worker 卡走 WorkBuddy 执行体（按配比选模型）
#   关 ⇒ worker 卡全部走**系统自己的模型**（WorkBuddy 一点不碰）
#
# 优先级：运行时开关 > config/wb_exec.json 的 enabled（文件坏了退回配置）。
# ============================================================
@router.get("/wb-exec/switch")
async def get_wb_exec_switch():
    """读执行体总开关（给卡面 UI 用）。"""
    from .wb_exec import switch as _wb_switch
    st = _wb_switch.state()
    return {"ok": True, **st}


@router.put("/wb-exec/switch")
async def put_wb_exec_switch(req: SetWbExecSwitchRequest):
    """切执行体总开关（**立即生效**，在跑的回合不打断）。"""
    from .wb_exec import switch as _wb_switch
    on = _wb_switch.set_enabled(bool(req.enabled))
    st = _wb_switch.state()
    logger.info("[wb_exec] 执行体总开关切换 ⇒ %s", on)
    return {"ok": True, **st,
            "note": ("已开启：worker 卡走 WorkBuddy 执行体" if on
                     else "已关闭：worker 卡全部走系统自己的模型")}


def _wb_exec_options(cfg) -> list[dict]:
    """执行体下拉的候选项：auto / system / 配比表里的每个 (版本, 模型)。"""
    opts = [
        {"value": "auto", "label": "自动（按配比）"},
        {"value": "system", "label": "系统自己的模型"},
    ]
    labels = {ex.id: ex.label for ex in cfg.executors}
    for c in cfg.candidates:
        # ★ **值必须带 ``wb:`` 前缀**（2026-10-25 实测发现的既有 bug）：
        #   下面 ``put_exec_backend`` 的校验**只接受** ``auto``/``system``/``wb:*``，
        #   而这里早先生成的是 ``<executor>:<model>``（**无前缀**）
        #   ⇒ 前端下拉选任何一项、PUT 都会被 400 拒 ⇒
        #   **「卡面手动钉死执行体」一直是失效的**（落回 auto）。
        val = f"wb:{c.executor}:{c.model}"
        lab = labels.get(c.executor, c.executor)
        opts.append({"value": val, "label": f"{lab} · {c.model}",
                     "executor": c.executor, "model": c.model})
    # **执行体级选项**（2026-10-25）：像 ``wb-oc`` 这种**不在配比表里**的执行体
    # （配比由用户定，不擅自加）⇒ 也得能在卡面**手动钉**它
    # ⇒ 否则 ``put_exec_backend`` 的校验（值必须在 options 里）会把它挡掉。
    in_table = {f"wb:{c.executor}:{c.model}" for c in cfg.candidates}
    for ex in cfg.executors:
        if not ex.oc_models:
            continue
        for m in ex.oc_models:
            val = f"wb:{ex.id}:{m}"
            if val in in_table:
                continue
            opts.append({"value": val,
                         "label": f"{ex.label} · {m}（不在配比表·需手动选）",
                         "executor": ex.id, "model": m})
    return opts


# [用户删卡 2026-10-02] 仅前端调用；模型工具清单不含删卡（模型无权删卡）
@router.get("/works/{work_id}/trash")
async def list_work_trash(work_id: str):
    """[画布 2026-10-19] 回收站列表：删卡后的长期找回入口（撤销条只活 12 秒）。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    return {"items": await card_store.list_trash(work_id)}


@router.post("/works/{work_id}/cards/{card_id}/restore")
async def restore_work_card(work_id: str, card_id: str):
    """[画布 2026-10-19] 撤销删除：从回收站按**原 card_id** 恢复。

    与 DELETE 对称的一条口。幂等（已存在返回 already），不因重复点撤销报错。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    result = await card_store.restore_card(work_id, card_id)
    if "error" in result:
        return _err(404, result["error"])
    return result


@router.delete("/works/{work_id}")
async def delete_work_api(work_id: str):
    """删项目：整个项目目录移到 works/_trash/（可恢复）。

    [删项目 2026-10-21 · 用户令] 原来 work 层根本没有删除函数，根卡又不让删 ⇒
    用户建错的项目永远删不掉。现在提供删除；确认只在前端做一个「是否删除」弹窗，
    后端不再要求输入项目名（用户明确：删就删，别搞多余确认）。
    """
    w = work_store.read_work(work_id)
    if w is None:
        return _err(404, f"剧本不存在: {work_id}")
    result = work_store.delete_work(work_id)
    if "error" in result:
        return _err(500, result["error"])
    return result


@router.delete("/works/{work_id}/cards/{card_id}")
async def delete_work_card(work_id: str, card_id: str, cascade: bool = False):
    """删卡。``?cascade=true`` ⇒ 连同整棵子树一起删（每张都进回收站，可逐个恢复）。

    [级联删除 2026-10-21 · 用户令] 原来有子卡就 400 拒删，把复杂度推给用户
    （手动一层层删）。删父卡的正确语义就是删掉它和它下面的一切。
    项目根卡仍然拒删（它是项目入口，删了项目就空了）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    try:
        result = await card_store.delete_card(work_id, card_id, cascade=cascade)
    except CardNotFoundError:
        return _err(404, f"卡片不存在: {card_id}")
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")
    except CardDeleteDeniedError as exc:
        # 根卡与带子卡的卡拒绝删除（结构性防护，机械判据）
        is_root = card_id == work_store.work_card_id_of(work_id)
        return _err(403 if is_root else 400, str(exc))
    if "error" in result:
        return _err(400, result["error"])
    return result


@router.patch("/works/{work_id}/cards/{card_id}")
async def patch_work_card(work_id: str, card_id: str, req: PatchCardRequest):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    if not req.history_note.strip():
        return _err(400, "history_note 必填非空")
    req.updates.pop("status", None)  # [phase8.3] 收到 status 忽略，不报错
    illegal = set(req.updates) - ALLOWED_UPDATE_KEYS
    if illegal:
        return _err(400, f"updates 含不允许的键: {sorted(illegal)}")
    try:
        result = await card_store.update_card(work_id, card_id, req.updates, req.history_note)
    except CardNotFoundError:
        return _err(404, f"卡片不存在: {card_id}")
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")
    if "error" in result:
        return _err(400, result["error"])
    return _apply_block_set(result, work_id)


@router.get("/works/{work_id}/cards/{card_id}/session")
async def get_work_session(work_id: str, card_id: str):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    try:
        await card_store.read_card(work_id, card_id)
    except CardNotFoundError:
        return _err(404, f"卡片不存在: {card_id}")
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")
    # [A6a/T069-T072] 读切换：统一读入门面（V1 委托旧解析，输出五键契约不变）
    payload = await session_facade.read(work_id, card_id)
    # [双循环 2026-11-04] card_021 会话响应实测 **294MB**——FastAPI 的
    # jsonable_encoder＋dumps 对巨结构是同步 CPU ~15s，跑在服务循环 B 上
    # ＝全站冻结（实测一波 4 请求齐卡 15s、整页 57s）。⇒ dumps 挪线程池、
    # 直接回预编码字节——响应契约逐字节不变（同 dumps 默认参数）。
    # [2026-11-09] 非有限浮点消毒（allow_nan=False 撞 inf 直接 ValueError 500，
    # 与下方 timeline 同病同治——card_507 events 已落盘裸 Infinity 实录）。
    # scrub 放线程内做：session 载荷实测 294MB，走服务循环又是秒级冻结。
    from . import payload_cap
    body = await asyncio.to_thread(
        lambda: json.dumps(payload_cap.scrub_nonfinite(payload),
                           ensure_ascii=False, allow_nan=False,
                           indent=None, separators=(",", ":")))
    return Response(content=body.encode("utf-8"), media_type="application/json")


# [卡片编辑机制改造 2026-10-12 · 块2] 起草/确认写入两路由。
# draft 独立于 message_runner（无工具纯文本调用，不进工具循环）；
# commit 是写入唯一入口（hash 比对 → update_card 整块替换 → 影子记迭代历史）。
@router.post("/works/{work_id}/cards/{card_id}/draft")
async def post_work_draft(work_id: str, card_id: str, req: DraftRequest):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    from . import card_draft
    result = await card_draft.draft(
        work_id, card_id, req.kind,
        feedback=req.feedback, prev_draft=req.prev_draft,
    )
    if "error" in result:
        return _err(400, result["error"])
    return result


@router.post("/works/{work_id}/cards/{card_id}/commit")
async def post_work_commit(work_id: str, card_id: str, req: CommitRequest):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    from . import card_draft
    result = await card_draft.commit(
        work_id, card_id, req.kind, req.draft, req.base_hash,
        feedback_rounds=req.feedback_rounds,
    )
    if "error" in result:
        # hash 冲突走 409 语义（前端弹窗提示重新起草）；其余 400
        status = 409 if result.get("code") == "hash_mismatch" else 400
        return _err(status, result["error"])
    return result


# ============ [规则卡 2026-10-15]规则卡分区读写与审批落盘 ============
# [规则节点 2026-10-28 · 用户令「一个项目一个文件」] 规则存在项目文件夹里的
# rules.md（`storage.rule_store`），**不是卡片、不进 cards 表**。分区＝`## 区名`
# 行级切分；hash＝sha256(区内容)（card_draft 同口径）。仅根卡经 draft_rule_edit
# 提议、用户弹窗确认后走 /rule/commit 落盘；面板直改走 PATCH，即改即存。

def _rule_section_names() -> list[str]:
    """合法分区名＝词表 codes ＋ 按职能区 ``function.<code>``（root 在前、声明序）。

    [两源模型 2026-11-01] 职能 code 从职能目录取（function_catalog）——目录
    里没有的 code 不开区，免得面板长出一堆没人认领的空区。
    """
    from . import function_room as _function_room
    codes = [str(e.get("code") or "")
             for e in (_function_room.entries() or [])
             if str(e.get("code") or "").strip()]
    return context_regions.rule_section_names(
        card_store.load_type_registry(), fn_codes=codes)


def _rule_section_hash(content: str) -> str:
    """区内容指纹：sha256 hex（card_draft._block_hash 同算法）。"""
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()


def _replace_rule_section(mission: str, section: str, content: str) -> str:
    """行级外科手术：只替换 `## {section}` 区内容，其它区字节不变。

    缺区则文尾追加新区（含区头）。mission 原样保留（含区头行）。
    """
    lines = (mission or "").split("\n")
    hdr = f"## {section}"
    start = None
    for i, ln in enumerate(lines):
        if ln.strip() == hdr:
            start = i
            break
    new_body_lines = (content or "").split("\n") if content else []
    if start is None:
        # 缺区：文尾追加
        base = "\n".join(lines).rstrip("\n")
        block = hdr + ("\n" + "\n".join(new_body_lines) if new_body_lines else "")
        return (base + "\n\n" if base else "") + block
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].startswith("## "):
            end = j
            break
    rebuilt = lines[: start + 1] + new_body_lines + lines[end:]
    return "\n".join(rebuilt)




async def ensure_rules(work_id: str) -> None:
    """确保本项目有规则文件（幂等）。**建项目时已由 create_work 建好**，这里只是
    兜底：老项目首次访问面板时补建 + 把 work.json 的旧 rules 搬进文件。

    [规则节点 2026-10-28 · 用户令「一个项目一个文件」] 规则存在
    ``works/<work_id>/rules.md``；不是卡片，也不再是 work.json 的字段。
    """
    try:
        rule_store.ensure(work_id)
    except Exception as exc:  # noqa: BLE001 播种失败不阻断面板读取
        logger.warning("[rule] 规则文件补建失败 %s: %s", work_id, exc)


@router.get("/works/{work_id}/rule")
async def get_work_rule(work_id: str):
    """规则面板读口：全分区齐全（含空区）、hashes、正被 N 类卡注入。

    [规则节点 2026-10-28 · 用户令「一个项目一个文件」] 规则是本项目的基建文件
    ``works/<work_id>/rules.md``——不是一张卡，所以没有 ``card_id``；``exists``
    恒 True（规则随项目自带，不存在「还没有规则」的状态）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    names = _rule_section_names()
    counts = context_regions.rule_inject_counts(
        card_store.load_type_registry(),
        fn_codes=[n.split(".", 1)[1] for n in names if n.startswith("function.")])
    await ensure_rules(work_id)
    sections = work_store.get_rules(work_id)
    out_sections = {n: str(sections.get(n, "") or "") for n in names}
    hashes = {n: _rule_section_hash(out_sections[n]) for n in names}
    # [2026-11-01 幻影区可见化] 契约名单外且非空的区＝内容写了但不进任何
    # 上下文、面板也看不见的孤儿区——必须摆到台面上（名字＋长度）。
    orphans = {n: len(str(c or "")) for n, c in sections.items()
               if n not in names and str(c or "").strip()}
    return {"exists": True,
            "path": f"works/{work_id}/{rule_store.RULES_FILENAME}",
            "sections": out_sections, "hashes": hashes,
            "orphan_sections": orphans,
            "labels": {n: rule_store.section_label(n) for n in names},
            # [2026-11-03 草案驳回落痕] 已驳回草案的 card_id:seq 列表——前端扫
            # timeline 时用它过滤，被驳回的历史 tool_result 不再弹审批窗。
            "dismissed": rule_store.list_dismissals(work_id),
            # [2026-11-14 待决草案表] 待审批草案（带全量 sections）——审批弹窗
            # 唯一真相源：非空即弹；处置（commit/dismiss）即从表删，永不再弹。
            # stale/landed 死草案在本函数内顺手清出表。
            "pending": rule_store.actionable_drafts(
                work_id, out_sections, hashes),
            "inject_type_counts": {n: counts.get(n, 0) for n in names}}


@router.patch("/works/{work_id}/rule/sections/{section}")
async def patch_work_rule_section(work_id: str, section: str,
                                  req: PatchRuleSectionRequest):
    """面板直改即存：hash 比对（base_hash 不符→409），写 rules.md 的这一区。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    names = _rule_section_names()
    if section not in names:
        return _err(400, f"非法区名: {section}（只允许 {names}）")
    bad = rule_store.find_section_header_lines(req.content)
    if bad:
        return _err(400, f"区内容不得含 `## ` 行（会被切成幻影区）：{bad[0]}。"
                         "区内子标题用 `### ` 或更深")
    await ensure_rules(work_id)
    rules = work_store.get_rules(work_id)
    cur = rules.get(section, "")
    old_hash = _rule_section_hash(cur)
    if req.base_hash != old_hash:
        return _err(409, f"hash 不符（当前区 hash={old_hash[:16]}），请刷新后重试")
    work_store.set_rules(work_id, {**rules, section: req.content})
    new_hash = _rule_section_hash(req.content)
    return {"ok": True, "section": section,
            "old_hash": old_hash, "new_hash": new_hash}


async def _notify_rule_draft_rejected(work_id: str, reason: str) -> bool:
    """落盘闸拒绝了已批准的规则草案 ⇒ 通知根卡，让死流程闭合。

    [2026-11-01 死流程实案] commit 拒绝只回到审批弹窗——模型不在环：
    人看到「写入失败」只能关窗，根卡永远不知道自己的草案为什么落不了
    （常见情形：验证上线前的旧草案还躺在弹窗里，或绕过起草关的调用）。
    这里把同一条拒绝原因落成根卡会话块＋唤醒一轮——它按原因重新起草，
    新弹窗再走审批，死环变自愈环。best-effort：通知失败不改 400 语义。
    """
    root_id = work_store.work_card_id_of(work_id)
    if not root_id:
        return False
    try:
        await session_facade.append_card_message(
            work_id, root_id, from_card="system",
            text=(f"你起草的规则区修改在用户同意后未能落盘——提交闸拒绝了它："
                  f"{reason}。请用 draft_rule_edit 按此原因修正后重新起草"
                  f"（区内容里不得出现以 `## ` 开头的行，区内子标题一律用 "
                  f"`### ` 或更深；区名只能用契约名单里的名字），再交用户审批。"),
            msg_type="msg_notify")
    except Exception as exc:  # noqa: BLE001 落信失败不挡 400 返回
        logger.warning("[rule] 落盘拒绝通知落信失败 work=%s: %s", work_id, exc)
        return False
    try:
        await message_runner.deliver_now(
            work_id, root_id,
            text="你的规则草案被提交闸拒绝，原因与修正要求已在上文（系统通知）。"
                 "请修正后重新起草。",
            source={"kind": "rule_commit_rejected", "from": "system"})
    except Exception as exc:  # noqa: BLE001 唤醒失败信仍在会话块里，下轮可见
        logger.warning("[rule] 落盘拒绝通知唤醒失败 work=%s: %s", work_id, exc)
    return True


@router.post("/works/{work_id}/rule/commit")
async def post_work_rule_commit(work_id: str, req: RuleCommitRequest):
    """根卡提议审批落盘：draft_rule_edit 产物经用户「同意」后写进 rules.md
    （hash 比对同 PATCH）。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    names = _rule_section_names()
    if req.sections:
        items = [{"section": s.section, "content": s.content,
                  "base_hash": s.base_hash} for s in req.sections]
    elif req.section:
        items = [{"section": req.section, "content": req.content,
                  "base_hash": req.base_hash}]
    else:
        return _err(400, "缺 section 或 sections")
    for it in items:
        if it["section"] not in names:
            _reason = f"非法区名: {it['section']}（只允许 {names}）"
            _notified = await _notify_rule_draft_rejected(work_id, _reason)
            return _err(400, _reason + ("——已通知根卡重新起草" if _notified else ""))
        bad = rule_store.find_section_header_lines(it["content"])
        if bad:
            _reason = (f"区 {it['section']} 内容不得含 `## ` 行"
                       f"（会被切成幻影区）：{bad[0]}。区内子标题用 `### `")
            _notified = await _notify_rule_draft_rejected(work_id, _reason)
            return _err(400, _reason + ("——已通知根卡重新起草" if _notified else ""))
    await ensure_rules(work_id)
    rules = work_store.get_rules(work_id)
    new_rules = dict(rules)
    results = []
    for it in items:
        cur = rules.get(it["section"], "")
        old_hash = _rule_section_hash(cur)
        if it["base_hash"] != old_hash:
            _reason = (f"区 {it['section']} hash 不符"
                       f"（当前区 hash={old_hash[:16]}），请重新提议")
            _notified = await _notify_rule_draft_rejected(work_id, _reason)
            return _err(409, _reason + ("——已通知根卡重新起草" if _notified else ""))
        new_rules[it["section"]] = it["content"]
        results.append({"section": it["section"], "old_hash": old_hash,
                        "new_hash": _rule_section_hash(it["content"])})
    work_store.set_rules(work_id, new_rules)
    # [2026-11-14 待决草案表] 落盘成功＝这条草案已处置——从待决表删，
    # 审批窗永不再弹。静默：草案表丢失/重复提交都不挡落盘返回。
    if str(req.draft_id or "").strip():
        rule_store.drop_draft(work_id, req.draft_id)
    out = {"ok": True, "sections": results}
    if len(results) == 1:
        out.update(results[0])
    return out


async def _notify_rule_draft_dismissed(work_id: str, card_id: str,
                                       sections: list[str]) -> bool:
    """用户在审批弹窗拒绝了草案 ⇒ 给起草卡留一封驳回回执。

    用户令「通知不唤起」（2026-11-03）：只落会话块、**不 deliver_now 不唤起**——
    它下次自然运行时自行看到，不因此起新回合。和 _notify_rule_draft_rejected
    （落盘闸拒绝→唤醒重起草）是两码事：那是流程死结需要它立刻修，这是
    人的决策回执，不该打断它。best-effort：落信失败不挡 dismiss 返回。
    """
    if not card_id:
        return False
    sec_names = "、".join(s for s in sections if str(s).strip())
    try:
        await session_facade.append_card_message(
            work_id, card_id, from_card="system",
            text=(f"你起草的规则区修改{f'（区：{sec_names}）' if sec_names else ''}"
                  "已被用户拒绝，未落盘；这条草案不再弹窗。"
                  "若确有必要，请按用户意图调整方案后用 draft_rule_edit 重新起草，"
                  "再交用户审批。"),
            msg_type="msg_notify")
    except Exception as exc:  # noqa: BLE001 落信失败不挡驳回返回
        logger.warning("[rule] 草案驳回通知落信失败 work=%s: %s", work_id, exc)
        return False
    return True


@router.post("/works/{work_id}/rule/dismiss")
async def post_work_rule_dismiss(work_id: str, req: RuleDismissRequest):
    """审批弹窗「拒绝/关闭」的处置口。

    [2026-11-14 待决草案表] 新口径 draft_id：处置＝从待决表删——它不在表
    里，GET /rule 的 pending 就没它 ⇒ 审批窗永不再弹。起草卡与区名从表内
    记录取，前端只传 draft_id。幂等：已在表外 ⇒ resolved=False、不落信。

    card_id:seq 旧口径兼容：pending 表建立前的历史草案没有 draft_id，
    照写驳回表挡 timeline 重扫重弹（scan 退役后主要当审计痕）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    card_id = str(req.card_id or "")
    sec_names = [str(s) for s in (req.sections or []) if str(s).strip()]
    resolved = False
    if str(req.draft_id or "").strip():
        draft = rule_store.get_draft(work_id, req.draft_id) or {}
        resolved = rule_store.drop_draft(work_id, req.draft_id)
        card_id = card_id or str(draft.get("card_id") or "")
        if not sec_names:
            sec_names = [str(s.get("section") or "")
                         for s in (draft.get("sections") or [])
                         if isinstance(s, dict)
                         and str(s.get("section") or "")]
        key = f"draft:{req.draft_id}"
    elif card_id:
        key = f"{card_id}:{int(req.seq)}"
        already = rule_store.is_dismissed(work_id, card_id, req.seq)
        if not rule_store.add_dismissal(work_id, card_id, req.seq,
                                        sections=sec_names):
            return _err(500, "驳回表写入失败")
        resolved = not already
    else:
        return _err(400, "缺 draft_id 或 card_id")
    notified = False
    if req.notify and resolved and card_id:
        notified = await _notify_rule_draft_dismissed(
            work_id, card_id, sec_names)
    return {"ok": True, "key": key, "resolved": resolved,
            "notified": notified}


@router.get("/works/{work_id}/cards/{card_id}/timeline")
async def get_card_timeline(work_id: str, card_id: str, frm: int = Query(0, alias="from"),
                            tail: int = Query(0), before: int = Query(0),
                            session: str = Query(""), view: str = Query(""),
                            msg_id: str = Query("")):
    """[消息底座能力对齐 · 件4] 恢复唯一入口（C3/C4）：合并时序表。

    [席位会话] ``session=card@N`` 时取该会话的时序（事件流按会话键分账）。

    items＝消息块（user_message/assistant_text/msg_*）＋过程事件（tool_call/
    tool_result/judgment/step_*/seat_*/…）＋思考（reasoning），按 seq 升序、
    每条自带 ``type``，前端按 type 直接渲染。被 revoke 覆盖的段已剔除（软删）。

    恢复统一走本口：内存 journal 是进程内的（重启即失），events jsonl 才是
    可回溯的时序真相（C4 二合一——过程与思考合流，不再分 /stream 与 /tokens
    两路重放）。实时增量仍走两条 SSE（见下方端点）。
    """
    if await asyncio.to_thread(work_store.read_work_header, work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    if card_id == _coord_store().PROJECT_AGENT_ID:
        from . import coordination_runner, payload_cap

        sid = _coord_store().PROJECT_CHAT_SESSION
        if session not in ("", card_id, sid):
            return _err(404, "统筹会话不存在")
        items = [coordination_runner.project_chat_record(block)
                 for block in await coordination_runner.read_user_chat(work_id, card_id, include_process=True)
                 if block.get("seq") is not None]
        items = [item for item in items if item["seq"] >= frm and (not before or item["seq"] < before)]
        has_earlier = tail > 0 and len(items) > tail
        if tail > 0:
            items = items[-tail:]
        if view == "brief":
            payload_cap.brief_records(items)
        payload_cap.cap_records(items)
        return {"work_id": work_id, "card_id": card_id, "session": sid, "items": items,
                "first_seq": items[0]["seq"] if items else 0,
                "last_seq": items[-1]["seq"] if items else 0, "has_earlier": has_earlier}
    # [2026-11-19 性能批次二] 存在性检查＋附加会话校验走窄读（原 read_card
    # 全行捞正文大列——开卡每次轮询白付 IO）。指定附加会话时读权威会话登记
    # （cards.sessions 列），校验语义与 read_card 路径一致。
    _light = await card_store.read_card_sessions_light(work_id, card_id)
    if _light is None:
        return _err(404, f"卡片不存在: {card_id}")
    _tkey = card_id
    if session:
        try:
            _tkey, _ = _resolve_session({"sessions": _light["sessions"]},
                                        card_id, str(session))
        except ValueError as exc:
            return _err(404, str(exc))
    # 〔2026-10-26 · 治「切卡卡死」〕**响应层载荷裁剪**（落盘不动）：
    # 实测打开一张大卡的 `timeline?tail=400` 响应体 **36.9MB**（其中 31.8MB 是
    # 一条 `tool_result`——read_linked 把整张卡的内容回灌进了事件日志）
    # ⇒ 服务端序列化 3~7 秒 ＋ 浏览器 parse 36.9MB ＋ 撞 15 秒客户端超时
    # ⇒ 「请求超时」＋ 内存态建不起来（看着像被释放）⇒ 只能刷新。
    # 而前端工具行**默认折叠**（摘要只要 content 的第一行）⇒ 裁掉零可见变化。
    # [窄投影 2026-11-21 · 性能批次二] ``view=brief``：折叠类事件的重字段
    # （tool_result.result / card_block_edited.old-new / reasoning.text /
    # 超长参数与顶层串）→ 前缀预览＋``_brief`` 契约位，折叠渲染零可见变化；
    # 展开时前端按 seq 走下方 ``timeline/event`` 按需补全文。只裁响应不动
    # 落盘；旧调用方不带 view ⇒ 逐字同旧（含 payload_cap 兜底裁剪）。
    # 〔2026-11-21〕读+两级投影**全进线程**：cap/brief 都是 O(记录×结构) 的
    # 纯 CPU 遍历，大卡（750MB 事件文件、单条 MB 级 result）在事件循环上
    # 算一遍就是一次心跳级卡顿——与 dumps 挪线程同一口径。
    # 〔Server-Timing 分段账〕queueExec 拆四段透出：queue（线程排队）/
    # read（尾窗读取+JSON 解析）/project（cap+brief 投影）/encode（编码）——
    # 浏览器 resource timing 的 serverTiming 直接可读，探针按段归因。
    from . import payload_cap
    _pt: list[float] = []
    _t_submit = time.perf_counter()
    def _read_and_project() -> list:
        _pt.append(time.perf_counter())
        its = event_log.timeline(work_id, _tkey,
                                 from_seq=frm, tail=tail, before=before)
        _pt.append(time.perf_counter())
        payload_cap.cap_records(its)
        if view == "brief":
            payload_cap.brief_records(its)
        _pt.append(time.perf_counter())
        return its
    items = await asyncio.to_thread(_read_and_project)
    _pt.append(time.perf_counter())
    # [对话流分页 2026-10-20] has_earlier＝「这次是窗口请求，且拿满了窗口」
    # ⇒ 更早还有。前端据此决定「往上翻」是否还有东西可拉。
    # 全量请求（tail=0）恒 false：已经拿到全部。
    try:
        _tail_n = int(tail or 0)
    except (TypeError, ValueError):
        _tail_n = 0
    has_earlier = bool(_tail_n) and len(items) >= _tail_n
    payload = {
        "work_id": work_id,
        "card_id": card_id,
        "session": _tkey,
        "items": items,
        # [2026-11-07 · 写乱序] items 按 (ts,seq) 时间序——末条是「最新」非「最大号」。
        # last_seq 语义＝水位游标 ⇒ 取全表最大 seq；first_seq 仍是显示段首条的 seq
        # （前端拿它做 before 锚，后端按序位截，不用比大小）。
        "last_seq": max(int(x.get("seq") or 0) for x in items) if items else 0,
        "first_seq": items[0]["seq"] if items else 0,
        "has_earlier": has_earlier,
    }
    # [第六轮返工] 回执精确定位：按 msg_id 找其落盘事件 seq，前端据此
    # 直接滚到该原件（同一卡两份回执不再打开同一个整页顶部）
    if msg_id:
        _focus = 0
        for _x in items:
            _d = _x.get("data") or {}
            # 只按消息**身份字段**定位；正文提到同一号只是引用，不抢焦点
            if str(_d.get("msg_id") or "") == str(msg_id):
                _focus = int(_x.get("seq") or 0)
                break
        payload["focus_seq"] = _focus
        payload["focus_msg_id"] = str(msg_id)
    # [双循环 2026-11-04] 大卡 timeline 响应实测 190MB——dumps 在服务
    # 循环 B 上＝秒级冻结。⇒ 预编码挪线程池（契约与 JSONResponse 逐字节同）。
    # [2026-11-09] 非有限浮点随 dumps 同线程消毒：模型吐进事件的 JS 字面量
    # （如 card_507 的 ``"verbose": Infinity``）落盘宽容读回后在此
    # allow_nan=False 炸 500——整页取不到对话。响应层消毒，落盘不动。
    _t_enc0 = time.perf_counter()
    body = await asyncio.to_thread(
        lambda: json.dumps(payload_cap.scrub_nonfinite(payload),
                           ensure_ascii=False, allow_nan=False,
                           indent=None, separators=(",", ":")))
    _t_enc1 = time.perf_counter()
    # Server-Timing 分段（ms）：queue＝线程池排队，read＝尾窗读+解析，
    # project＝cap+brief 投影，encode＝json.dumps。读不出段就省略头。
    _st = ""
    if len(_pt) >= 4:
        _st = ("queue;dur=%.1f,read;dur=%.1f,project;dur=%.1f,encode;dur=%.1f"
               % ((_pt[0] - _t_submit) * 1000, (_pt[1] - _pt[0]) * 1000,
                  (_pt[2] - _pt[1]) * 1000, (_t_enc1 - _t_enc0) * 1000))
    return Response(content=body.encode("utf-8"),
                    media_type="application/json",
                    headers={"Server-Timing": _st} if _st else {})


@router.get("/works/{work_id}/cards/{card_id}/timeline/event")
async def get_card_timeline_event(work_id: str, card_id: str,
                                  seqs: str = Query(""),
                                  session: str = Query("")):
    """[窄投影补详情 2026-11-21 · 性能批次二] 按 seq 取**完整**时序记录。

    ``timeline?view=brief`` 把重字段投影成预览；展开折叠详情时前端按 seq
    回取原文（一次可多条，逗号分隔）。与 timeline 同一道 work/card/session
    校验；被 revoke 软删的记录不回——``revoked`` 列出来让界面显示「已撤销」
    而不是「加载失败」。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    project_chat = card_id == _coord_store().PROJECT_AGENT_ID
    _tkey = card_id
    if project_chat:
        if session not in ("", card_id, _coord_store().PROJECT_CHAT_SESSION):
            return _err(404, "统筹会话不存在")
    else:
        _light = await card_store.read_card_sessions_light(work_id, card_id)
        if _light is None:
            return _err(404, f"卡片不存在: {card_id}")
        if session:
            try:
                _tkey, _ = _resolve_session({"sessions": _light["sessions"]}, card_id, str(session))
            except ValueError as exc:
                return _err(404, str(exc))
    want: list[int] = []
    for part in str(seqs or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            want.append(int(part))
        except (TypeError, ValueError):
            continue
    if not want:
        return _err(400, "seqs 必填（逗号分隔的 seq 列表）")
    if project_chat:
        from . import coordination_runner

        selected = set(want[:64])
        blocks = await coordination_runner.read_user_chat(work_id, card_id, include_process=True)
        items = [coordination_runner.project_chat_record(block) for block in blocks
                 if block.get("seq") is not None and block["seq"] + 1 in selected]
        revoked = []
    else:
        items, revoked = await asyncio.to_thread(event_log.timeline_events, work_id, _tkey, want[:64])
    # 单条详情仍过 payload_cap：历史巨块（31.8MB tool_result 实录）展开时
    # 不能又炸一次——与 timeline 同一道兜底裁剪（响应层，落盘不动）。
    from . import payload_cap
    payload_cap.cap_records(items)
    body = await asyncio.to_thread(
        lambda: json.dumps(payload_cap.scrub_nonfinite({
            "ok": True,
            "items": items,
            "revoked": sorted(revoked),
        }), ensure_ascii=False, allow_nan=False,
            indent=None, separators=(",", ":")))
    return Response(content=body.encode("utf-8"), media_type="application/json")


# [消息底座能力对齐 · 件4] 任务书字面的卡级入口（无 work 路径段）：work_id 由
# 查询参数给定，缺省转发 work_001（与既有 /api/cards/{id}/… 兼容层同口径）。
@router.get("/card/{card_id}/timeline")
async def get_card_timeline_compat(card_id: str, work_id: str = DEFAULT_WORK_ID,
                                   frm: int = Query(0, alias="from"),
                                   tail: int = Query(0), before: int = Query(0)):
    # frm 显式传：直接调路由函数时 Query(...) 默认值是 Query 对象而非 0
    return await get_card_timeline(work_id, card_id, frm, tail, before)


# ============================================================================
# [P28 · 连接预算 2026-10-26] 多源合成一条 SSE
# ============================================================================
#
# 为什么需要：浏览器同源 HTTP/1.1 只有 **6 条**并发连接（不是我们设的，是
# HTTP/1.1＋浏览器的硬上限），而「每张卡 2 条流」「每张被盯的卡 1 条流」这种
# **连接数随卡数线性增长**的设计，在多线并行（实测 10 张卡）时必然打满 ⇒
# 普通请求（timeline / card / nav）排队拿不到连接 ⇒ fetch 抛 TypeError ⇒
# 弹「网络错误」、切卡卡死。
#
# ⇒ 把 N 条流合成 1 条连接。连接数与「并行度」解耦。
#
# ★ 必须用**手动 task 模式**（超时**不**取消挂起的 __anext__）：
#   ``asyncio.wait_for(it.__anext__(), timeout=...)`` 超时会**取消**挂起的
#   __anext__ ⇒ 异步生成器被打断 ⇒ 下一轮 __anext__ 直接抛（already running /
#   CancelledError）⇒ **这条流每 N 秒断一次**（P23 实测踩过：/events 每 18 秒
#   断一次 ＝ 15s 心跳 + 3s 重连）⇒ 「推送为主」其实一直靠兜底轮询撑着。
# ============================================================================
async def _merged_sse(sources: list[tuple[str, Any]], timeout: float = 10.0):
    """把 N 条事件源合成一条 SSE 输出。

    sources: ``[(标签, 异步迭代器), ...]``；产出 ``(标签, 帧)``；
    标签为 ``"__ping__"`` 时表示**空闲超时**（由调用方发心跳注释帧）。
    """
    its = {tag: it for tag, it in sources}
    # [画布 5711 · 修合流丢帧] 改用"每源一个泵任务 + 一条共享队列"。
    #
    # 原写法（在 tasks 里轮询各源的 __anext__）有个要命的毛病：**某一源 yield 之后
    # 它的 task 被从 tasks 删掉、下一轮才重建**，而**其它源的 task 一直挂在
    # asyncio.wait 上**；实测双源时"工作级原生帧"那一路**永远吐不出来**——
    # 直到另一路先吐一帧，才把两路一起带出来（探针实测：emit_work 之后 0.4s 无帧，
    # 另一路 emit 之后两帧齐到）。⇒ 工作级事件（卡面实时更新的命脉）会被拖到
    # "下一条别的帧到来"才送达 ⇒ 看起来就是"改了卡，画布半天不动"。
    #
    # 新写法：每个源一个**永不被打断**的泵任务（只把帧搬进共享队列），
    # 生成器只从共享队列取 ⇒ 任何一路的任何一帧都立刻可取，不依赖别的源。
    q: asyncio.Queue = asyncio.Queue(maxsize=500)

    async def _pump(tag: str, it: Any) -> None:
        try:
            async for frame in it:
                await q.put((tag, frame))
        except Exception:  # noqa: BLE001 单源出错不拖垮另一源
            return

    pumps = [asyncio.create_task(_pump(tag, it)) for tag, it in its.items()]
    try:
        while True:
            try:
                tag, frame = await asyncio.wait_for(q.get(), timeout=timeout)
            except asyncio.TimeoutError:
                yield ("__ping__", None)      # 空闲保活；**不取消**挂起的 anext
                continue
            yield (tag, frame)
    finally:
        for task in pumps:
            task.cancel()
        if pumps:
            # 等取消真正落地 ⇒ 异步生成器能正常退出（finally 里退订队列）
            await asyncio.wait(set(pumps), timeout=0.5)
        for it in its.values():
            try:
                await it.aclose()
            except Exception:  # noqa: BLE001 关闭期异常不阻断
                pass


@router.get("/works/{work_id}/cards/{card_id}/stream")
async def stream_card_events(request: Request, work_id: str, card_id: str,
                             frm: int = Query(0, alias="from"),
                             from_t: int = Query(0, alias="fromT"),
                             tokens: int = Query(0), replay: int = Query(0),
                             session: str = Query("")):
    """[信息流 Task3] SSE 过程通道：内存事件日志（event_stream）按 seq 跟进。

    [消息底座能力对齐 · 件4] **from=0 整卡重放退役**（C4）：起流游标落在当前
    末帧——只推「连上之后新发生的事」。整卡恢复统一走 ``GET .../timeline``
    （events jsonl，跨重启可回溯）；内存 journal 不再充当恢复源（进程内、
    重启即失）。``from>0`` 的断点续传语义不动（同一连接按 seq 游标跟进）。
    事件纯展示层，不进 session/prior（A42）；单进程内存态（A44）。

    [P28 · 连接预算 2026-10-26] **合并模式** ``?tokens=1``：逐字流也走这一条
    连接 ⇒ 每张卡占 **1 条**而不是 2 条。

    为什么能合并：主通道与逐字流**共用同一个 seq 计数器**（event_stream 的
    ``_next_seq``，帧只带 seq 不带通道号）⇒ 两条流本来就在同一条 seq 轴上，
    只是被拆成两个 HTTP 响应。⇒ 合并成一条连接、每帧加 ``ch`` 标记
    （``"e"``＝过程事件 / ``"t"``＝逐字）⇒ 前端按 ch 分派，消费语义一字不改。

    两路**各自的游标**照旧独立（``from``＝过程、``fromT``＝逐字）⇒ 断点续传
    的恢复语义与改前**逐字一致**（不因合并而丢帧）。不带 ``tokens=1`` 时帧形态
    **一字不改**（不加 ch）⇒ 老消费方零影响。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    # [席位会话] 过程/逐字流都按会话键分账——seat 会话订自己的流。
    _skey = card_id
    if card_id == _coord_store().PROJECT_AGENT_ID:
        _skey = _coord_store().PROJECT_CHAT_SESSION
        if session not in ("", card_id, _skey):
            return _err(404, "统筹会话不存在")
    elif session:
        try:
            _meta = (await card_store.read_card(work_id, card_id)).get("meta") or {}
            _skey, _ = _resolve_session(_meta, card_id, str(session))
        except (ValueError, CardNotFoundError) as exc:
            return _err(404, str(exc))

    # [2026-11-26 · SSE 断点续传] 浏览器掉线自动重连带 Last-Event-ID（服务端
    # 逐帧发 id:）。改前重连拿原 URL ⇒ from=0/replay=1 全量重放再来一遍，越卡
    # 越掉越掉越放。现在：有断点游标就续，URL 重放参数只在首连生效。统一 seq
    # 轴 ⇒ 一个游标驱动过程/逐字两路（客户端内存态掉线期间不丢，无需补字）。
    _lid = 0
    resumed = None
    last_id = request.headers.get("last-event-id") or ""
    try:
        if tokens and ":" in last_id:
            last_process, last_token = map(int, last_id.split(":"))
            if last_process >= 0 and last_token >= 0:
                resumed = (last_process + 1, last_token + 1)
        else:
            _lid = int(last_id or 0)
    except (TypeError, ValueError):
        _lid = 0

    if not tokens:
        async def gen():
            yield "retry: 3000\n\n"
            # [5702 · C-1 2026-10-20] 真推送：订阅 journal（先补 from 之后的存量，再随
            # emit 的 fanout 实时送达），不再每 0.4s 全量拷贝一次 journal。
            # from=0 → 游标落在末帧（零重放）；from>0 → 断点续传（语义不变）。
            start = (_lid + 1) if _lid > 0 else (frm if frm > 0 else
                event_stream.journal_last_seq(work_id, _skey) + 1)
            it = event_stream.subscribe(work_id, _skey, from_seq=start)
            nxt = None
            try:
                while True:
                    if nxt is None:
                        nxt = asyncio.create_task(it.__anext__())
                    done, _pending = await asyncio.wait({nxt}, timeout=15.0)
                    if not done:
                        # [半死流探测 2026-11-25] 注释帧改真实事件帧：注释帧前端
                        # onmessage 收不到，runner 冻结期 TCP 不断但零帧 ⇒
                        # 前端无法区分「安静」与「死」。真实 ping 事件帧让活性
                        # 哨兵有据可判（消费端按 type 过滤，ping 自然略过）。
                        yield f"data: {json.dumps({'type': 'ping', 'ts': time.time()})}\n\n"
                        continue
                    task, nxt = nxt, None
                    try:
                        evt = task.result()
                    except StopAsyncIteration:
                        break
                    _sq = evt.get("seq")
                    _idl = f"id: {_sq}\n" if isinstance(_sq, int) and _sq > 0 else ""
                    yield f"{_idl}data: {json.dumps(evt, ensure_ascii=False)}\n\n"
            finally:
                if nxt is not None:
                    nxt.cancel()
                try:
                    await it.aclose()
                except Exception:  # noqa: BLE001 关闭期异常不阻断
                    pass

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ---- 合并模式：过程帧(e) + 逐字帧(t) 共用一条连接 ----
    start_e = ((_lid + 1) if _lid > 0 else
               (frm if frm > 0 else event_stream.journal_last_seq(work_id, _skey) + 1))
    if resumed is None and _lid <= 0 and replay and not frm and card_id == _coord_store().PROJECT_AGENT_ID:
        for frame in reversed(event_stream.journal_of(work_id, _skey)):
            if frame.get("type") == "run_start":
                start_e = frame["seq"]
                break
    # 逐字游标：fromT > 0 用它；否则退回 from（同一 seq 轴）；都没有 ⇒
    # replay=1 从本 run 首帧回放，否则落在末帧（不重放）——与原 /tokens 同口径。
    if _lid > 0:
        start_t = _lid + 1
    elif from_t > 0:
        start_t = from_t
    elif frm > 0:
        start_t = frm
    elif replay:
        # 打开**正在跑**的卡：从本 run 的首帧回放，补出已经吐过的字
        # （dsh 的 host 快照自带当前 blocks；本机没有快照，用 journal 回放等价）。
        start_t = 1
        for _e in reversed(event_stream.token_journal_of(work_id, _skey)):
            if (_e.get("type") == "run_start"
                    and (_e.get("data") or {}).get("segment") == "run"):
                start_t = int(_e.get("seq") or 1)
                break
    else:
        start_t = event_stream.token_journal_last_seq(work_id, _skey) + 1
    if resumed is not None:
        start_e, start_t = resumed

    async def gen_merged():
        yield "retry: 3000\n\n"
        delivered = {"e": start_e - 1, "t": start_t - 1}
        if delivered["t"] > event_stream.token_journal_last_seq(work_id, _skey):
            delivered["t"] = 0
        sources = [
            ("e", event_stream.subscribe(work_id, _skey, from_seq=start_e)),
            ("t", event_stream.subscribe_tokens(work_id, _skey, from_seq=start_t)),
        ]
        async for tag, frame in _merged_sse(sources, timeout=10.0):
            if tag == "__ping__":
                yield f"data: {json.dumps({'type': 'ping', 'ch': 'e', 'ts': time.time()})}\n\n"
                continue
            payload = dict(frame)
            payload["ch"] = tag
            if tag == "e" and frame.get("type") == "resync":
                delivered["e"] = event_stream.journal_last_seq(work_id, _skey)
            seq = frame.get("seq")
            _idl = ""
            if isinstance(seq, int) and seq > 0:
                delivered[tag] = max(delivered[tag], seq)
                _idl = f"id: {delivered['e']}:{delivered['t']}\n"
            yield f"{_idl}data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        gen_merged(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/works/{work_id}/events")
async def stream_work_events(work_id: str, cards: int = Query(0)):
    """[画布 5711] **工作级** SSE：画布页订阅，卡片一变就推。

    [P28 · 连接预算 2026-10-26] ``?cards=1``：**顺带**带上该 work 下**所有卡**
    的卡级帧（帧顶层多一个 ``card`` 字段＝卡号）⇒ 画布**一条连接**带全部卡的
    变化 ⇒ 连接数与卡数**解耦**（原来每张被盯的卡各开一条 SSE，10 张卡 ⇒
    10 条 ⇒ 必然打满浏览器同源 6 条上限 ⇒ 普通请求排队 ⇒ 报「网络错误」）。

    opt-in（默认不带）：不订阅卡级帧的连接（对话页）零浪费。

    帧形态：工作级原生帧 ``{"seq","ts","type","data"}``（顶层**没有** card）；
    卡级帧 ``{"seq","ts","type","data","card"}``。
    ⚠ 卡级帧**也可能有 type="card_message"**（落卡间信走的是 emit()）⇒ 前端
    必须**先判 card 再判 type**。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")

    async def gen():
        """带心跳的 SSE 生成器。

        订阅队列空转时每 15s 发一个注释帧（`: ping`），防止中间代理掐断长连——
        与既有两条流（/stream、/tokens）同口径。

        〔P23 · 治「推送不推送」· 2026-10-25〕**必须用手动 task 模式**，不能
        `asyncio.wait_for(it.__anext__(), timeout=15)`：
        wait_for 超时会**取消**挂起的 `__anext__` ⇒ 异步生成器被打断，
        下一轮 `__anext__` 直接抛（already running / CancelledError）⇒
        **这条流每 15 秒断一次**（访问日志实测：/events 的连接每 18 秒重连一次
        ＝ 15s 心跳 + 3s 重连）⇒ 「推送为主」其实一直靠兜底轮询撑着。
        另两条流（/stream、/tokens）早就是手动 task 模式（超时**不**取消挂起的
        anext）⇒ 稳定。⇒ 这里与它们同款。
        """
        yield "retry: 3000\n\n"
        sources = [("w", event_stream.subscribe_work(work_id))]
        if cards:
            sources.append(("c", event_stream.subscribe_work_cards(work_id)))
        async for tag, frame in _merged_sse(sources, timeout=15.0):
            if tag == "__ping__":
                # [半死流探测 2026-11-25] 真实 ping 事件帧（同 /stream 口径），
                # 穿透 web 扇入泵到浏览器 onmessage——前端活性哨兵的判据。
                yield f"data: {json.dumps({'type': 'ping', 'ts': time.time()})}\n\n"
                continue
            yield f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/works/{work_id}/cards/{card_id}/tokens")
async def stream_card_tokens(work_id: str, card_id: str, frm: int = Query(0, alias="from"),
                             replay: int = Query(0)):
    """[信息流重出 Task4] SSE 逐字流通道（**独立**于 /stream 的过程卡流）。

    与既有 17 类事件隔离申报（红线4）：独立 journal、不占主 seq。帧形态与
    /stream 同构：{"seq","ts","type","data"}，type ∈ {reasoning_chunk,
    content_chunk}。

    [消息底座能力对齐 · 件4] **from=0 整卡重放退役**（C4，同 /stream）：
    思考的整卡恢复统一走 ``GET .../timeline``（reasoning 已落 events jsonl，
    裁定 C2）。``from>0`` 断点续传不动。

    纯展示层：不进 session/prior/模型输入（红线3/A42）；**思考增量落盘**
    （events jsonl，C2）——不落盘的只有正文增量 content_chunk（C7）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")

    async def gen():
        yield "retry: 3000\n\n"
        # [5702 · C-1 2026-10-20] 同 /stream：逐字流也改真推送（原 0.25s 轮询
        # ＋ 每次全量拷贝 token journal，是「吐字一顿一顿」的另一半原因）。
        if frm > 0:
            start = frm
        elif replay:
            # 打开**正在跑**的卡：从本 run 的首帧回放，补出已经吐过的字
            # （dsh 的 host 快照自带当前 blocks；本机没有快照，用 journal 回放等价）。
            start = 1
            for _e in reversed(event_stream.token_journal_of(work_id, card_id)):
                if (_e.get("type") == "run_start"
                        and (_e.get("data") or {}).get("segment") == "run"):
                    start = int(_e.get("seq") or 1)
                    break
        else:
            start = event_stream.token_journal_last_seq(work_id, card_id) + 1
        it = event_stream.subscribe_tokens(work_id, card_id, from_seq=start)
        nxt = None
        try:
            while True:
                if nxt is None:
                    nxt = asyncio.create_task(it.__anext__())
                done, _pending = await asyncio.wait({nxt}, timeout=10.0)
                if not done:
                    yield f"data: {json.dumps({'type': 'ping', 'ts': time.time()})}\n\n"
                    continue
                task, nxt = nxt, None
                try:
                    evt = task.result()
                except StopAsyncIteration:
                    break
                yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
        finally:
            if nxt is not None:
                nxt.cancel()
            try:
                await it.aclose()
            except Exception:  # noqa: BLE001 关闭期异常不阻断
                pass

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _revive_worker_card(work_id: str, card_id: str, content: str) -> None:
    """worker 卡「再发一条消息」＝重新派活：只开目标新生命周期，不动状态列。

    [2026-10-21 用户令] 同一件事的后续、同一处返工，不再另开卡，
    上下文与留痕留在同一张卡上。
    [完工不影响功能 2026-11-08 用户令] 完工只是「交付过结果」的标记，
    不影响任何功能 ⇒ **删掉 state: completed→active 的复位**（函数名沿用）。
    派活就是派活，卡上写没写 completed 跟这一轮能不能跑、能不能交工无关。
      · 目标是 complete ⇒ 用这条消息开**新生命周期**（create 是唯一合法入口），
        消息内容就是新目标——它本来就是「接下来要干什么」；
      · paused/blocked ⇒ resume（清等待位与活锁计数）。
    """
    meta = card_store._meta_of(work_id, card_id) or {}
    if not bool(meta.get("auto_mode")):
        return
    from ..goal.service import get_service
    from ..goal.types import CreateGoalRequest

    svc = get_service()
    goal = await svc.get(work_id, card_id)
    text = str(content or "").strip()
    if goal is None:
        if text:
            await svc.create(work_id, card_id, CreateGoalRequest(objective=text))
        return
    if goal.phase == "complete":
        await svc.create(work_id, card_id,
                         CreateGoalRequest(objective=text or goal.objective))
    elif goal.phase in ("paused", "blocked"):
        await svc.resume(work_id, card_id, goal.ref())
    # 目标重开后会立刻 arm ⇒ 驱动器抢在用户这条消息之前起一轮 ⇒ 这条消息撞 409。
    # 先 disarm：本轮由这条消息来跑，跑完 after_turn 按 goal_state=active 正常续轮。
    try:
        await svc.disarm(work_id, card_id)
    except Exception as exc:  # noqa: BLE001 撤销 arm 失败不阻断（最坏是多起一轮）
        logger.warning("[worker] 重新派活后撤销 arm 失败 card=%s: %s", card_id, exc)


# ============================================================
# [席位会话 2026-11-18 · 一卡多会话] 会话登记处
#   主会话＝card_id 本身；附加会话＝card@N，人格＝所选职能（persona 只借
#   身份——145 区职责书与回复 from；工具面/模型层仍归本卡）。
#   登记处归卡面权威（meta.sessions），卡间消息只进主会话。
# ============================================================

def _session_entries_of(meta: dict[str, Any]) -> list[dict[str, Any]]:
    """meta.sessions 归一为 [{session_id, persona, label, created_at}] 列表。"""
    raw = meta.get("sessions")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for e in raw:
        if isinstance(e, dict) and str(e.get("session_id") or ""):
            out.append(e)
    return out


def _resolve_session(meta: dict[str, Any], card_id: str,
                     session: str) -> tuple[str, str]:
    """session 参数 → (会话键, persona)。主会话/缺省 → (card_id, "")；
    不在登记处 ⇒ ValueError。"""
    sk = str(session or "")
    # [第五轮返工] 主会话别名：card_id 或 card_id@work_id 都指主会话
    # （回执坐标链接曾拼成后者导致 404；主会话语义无歧义）
    if not sk or sk == card_id:
        return card_id, ""
    # card_id@work_id 形态是主会话别名（回执链接兼容）；
    # card_id@coordination / card_id@1 等是附加会话，不能吞
    # 第二段是 work 形如 work_NNN 才认主会话别名
    import re as _re
    _m = _re.fullmatch(re.escape(card_id) + r"@(work_[A-Za-z0-9_]+)", sk)
    if _m:
        return card_id, ""
    for e in _session_entries_of(meta):
        if str(e.get("session_id") or "") == sk:
            return sk, str(e.get("persona") or "")
    raise ValueError(f"会话不存在: {sk}")


@router.get("/works/{work_id}/cards/{card_id}/sessions")
async def get_card_sessions(work_id: str, card_id: str):
    """会话登记处（对话顶部 tab 栏的数据源）：主会话＋全部附加会话。

    [2026-11-19 性能批次二] 走窄读（sessions/created_at 两列）——原 read_card
    全行读只为拿这两个字段（基线：会话标签列表中位 1.01s / P95 8.86s）。
    """
    if await asyncio.to_thread(work_store.read_work_header, work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    light = await card_store.read_card_sessions_light(work_id, card_id)
    if light is None:
        return _err(404, f"卡片不存在: {card_id}")
    sessions = [{"session_id": card_id, "persona": "",
                 "label": "主会话", "main": True,
                 "created_at": light["created_at"]}]
    sessions += [dict(e, main=False) for e in light["sessions"]]
    return {"work_id": work_id, "card_id": card_id, "sessions": sessions}


@router.post("/works/{work_id}/cards/{card_id}/sessions")
async def post_card_session(work_id: str, card_id: str, req: dict):
    """开附加会话：``{"persona": "qa", "label": "验收视角"}`` ⇒ ``card@N``。

    同职能可开多个（N 递增分配）；新会话零历史零记忆、继承卡面事实、
    用本卡工具面与本卡模型层——人格只借职能的 145 区身份与回复归因。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    try:
        card = await card_store.read_card(work_id, card_id)
    except CardNotFoundError:
        return _err(404, f"卡片不存在: {card_id}")
    meta = card.get("meta") or {}
    persona = str(req.get("persona") or req.get("function") or "").strip()
    if not persona:
        return _err(400, "persona 必填（附加会话的人格＝职能）")
    from ..storage import function_store as _fs
    if not _fs.function_exists(work_id, persona):
        return _err(400, f"职能不存在: {persona}")
    entries = _session_entries_of(meta)
    used = {str(e.get("session_id") or "") for e in entries}
    n = 1
    while f"{card_id}@{n}" in used:
        n += 1
    entry = {
        "session_id": f"{card_id}@{n}",
        "persona": persona,
        "label": str(req.get("label") or "").strip() or f"{persona} 会话",
        "created_at": datetime.now(
            timezone(timedelta(hours=8))).isoformat(),
    }
    res = await card_store.update_card(
        work_id, card_id, {"sessions": entries + [entry]},
        f"[席位会话] 新建附加会话 {entry['session_id']}（人格 {persona}）")
    if res.get("error"):
        return _err(500, str(res.get("error")))
    return {"ok": True, **entry}


@router.get("/works/{work_id}/tasks/{dispatch_id}")
async def read_dispatch_task(work_id: str, dispatch_id: str):
    from . import task_basis, task_evidence

    if not task_basis.enabled(work_id):
        return _err(404, "此 work 未启用任务依据试点")
    result = await asyncio.to_thread(task_evidence.task_status, work_id, dispatch_id)
    return result if result["found"] else _err(404, "找不到此派工任务")


@router.post("/works/{work_id}/cards/{card_id}/messages")
async def post_work_message(work_id: str, card_id: str, req: PostMessageRequest):
    """对话主链路（模块 H2）。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    # [worker 卡 2026-10-15 · §六块3 静默判定①] 完工worker 卡不再被激活。
    # [worker 卡可继续派活 2026-10-21 · 用户令] 这条**改了**：不再 400 拒绝，
    # 而是把「再发一条消息」当成重新派活（卡复位 + 目标重新激活）——否则同一件
    # 事的后续只能另开一张卡。读卡失败仍走 _run_message 既有口径。
    try:
        _meta = (await card_store.read_card(work_id, card_id)).get("meta") or {}
    except Exception:  # noqa: BLE001
        _meta = {}
    # [worker 归档复活 2026-11-05 改名前为 coder 归档复活] 归档卡不是活卡(read_card 查不到)——
    # 对归档 worker 发消息 = 解档复活,再走下面的重派活分支(同规则)。
    if not _meta:
        from ..storage import coder_archive as _ca
        if _ca.get_record(work_id, card_id) is not None:
            from . import coder_fold
            _un = await coder_fold.unarchive_coder(work_id, card_id)
            if _un.get("ok"):
                try:
                    _meta = (await card_store.read_card(
                        work_id, card_id)).get("meta") or {}
                except Exception:  # noqa: BLE001
                    _meta = {}
    _revive_owner = ""
    # [席位会话] session 参数先解析（seat 会话是人与职能人格的私聊）：
    # 下方 worker 重派活/auto 首条消息设目标这些是**主会话专属**的
    # 卡级语义——seat 里发话不复活卡、不设目标，回合归会话、事实归卡面。
    _sid_param, _persona = card_id, ""
    if req.session:
        try:
            _sid_param, _persona = _resolve_session(
                _meta, card_id, str(req.session))
        except ValueError as exc:
            return _err(404, str(exc))
    if _sid_param == f"{card_id}@coordination":
        return _err(403, "请从左侧「项目统筹」发送统筹会话消息。")
    _is_seat = _sid_param != card_id
    # [完工不影响功能 2026-11-08] 改前只对「worker + completed」走这段，
    # 目的之一是把它复位成 active。现在完工只是「交付过结果」的标记，
    # 发消息就是派活，一律走目标新生命周期，不动 state 列。
    if not _is_seat and str(_meta.get("card_type") or "") == "worker":
        # [重新派活竞态 2026-10-21] 改目标会 emit goal/changed ⇒ 驱动器立刻
        # request_drive 抢一轮，把互斥体占掉 ⇒ 用户这条消息反而撞 409。
        # 所以在改目标期间**先占住互斥体**（临时 owner），让驱动器这一跳被跳过；
        # 下面 ensure 完再释放，_run_message 紧接着自己拿。
        _revive_owner = f"revive:{uuid.uuid4().hex[:8]}"
        session_facade.turn_try_acquire(work_id, card_id, _revive_owner)
        try:
            await _revive_worker_card(work_id, card_id, req.content)
        except Exception as exc:  # noqa: BLE001 复位失败才如实拒绝
            logger.error("[worker] 重新派活失败 work=%s card=%s: %s",
                         work_id, card_id, exc)
            if _revive_owner:
                session_facade.turn_release(work_id, card_id, _revive_owner)
            return _err(500, f"worker 卡重新派活失败：{exc}")
    # [自动模式 2026-10-17 · 回灌 5700 块0.3 · D2] auto 卡收到**首条消息** ⇒
    # 该消息成为 goal、goal_state=active（起跑条件齐备；本轮跑完后驱动器自动
    # 续轮）。已有目标 ⇒ 不动（中途引导，目标不变——方案 §3.4）。非 auto 卡
    # ⇒ no-op（红线 2：非 auto 卡零变化）。
    if not _is_seat:
        try:
            await auto_driver.ensure_goal_from_message(
                work_id, card_id, req.content)
        except Exception as exc:  # noqa: BLE001 目标设定失败不阻断本次消息
            logger.warning("[auto] 首条消息设定目标失败 work=%s card=%s: %s",
                           work_id, card_id, exc)
        finally:
            if _revive_owner:
                session_facade.turn_release(work_id, card_id, _revive_owner)
    elif _revive_owner:
        session_facade.turn_release(work_id, card_id, _revive_owner)
    # [可信任务入口 2026-11-20 · B2返修] req.task 是明确提交记录——服务端
    # 凭它绑定原任务/版本/动作/目标（require_report 只核对汇报义务，不顶
    # 替任务本身）。模型正文与自报编号不入账。
    _src: Optional[dict] = None
    if str(_meta.get("card_type") or "") == "review":
        _src = {"kind": "venue_clerk"}
    if isinstance(req.task, dict) and req.task:
        _src = {**(_src or {}), "task": dict(req.task)}
    _res = await message_runner.await_spawned(message_runner._spawn_tracked(
        _run_message(
        work_id, card_id, req.content, req.pair_id,
        op=req.op or "",
        session_id=_sid_param, persona=_persona,
        # [venue_clerk 2026-10-31] 用户在评审卡上发言＝跟**场**说话：
        # 接话的是场务人格（不占席位、不产出评审事件、无表态权），
        # source 标记让事件流/R 规则能把它跟席位回合（review_step）区分开。
        source=_src,
        source_kind="human"),
        work_id=work_id, card_id=card_id))
    # [2026-10-31 用户令]「插话不打断流程；停止状态下说话，就继续跑」
    # 只做一件事：这张评审卡有进行中的批次、且**当前没有轮次在跑**（＝停着的），
    # 就把批次续上。正在跑 ⇒ 什么都不做（不打断、不抢占）。
    # 不解释用户说了什么、不判断是不是"裁定"、不写任何状态。
    try:
        _m = (await card_store.read_card(work_id, card_id)).get("meta") or {}
        if str(_m.get("card_type") or "") == "review":
            from ..storage import review_store as _rv
            _st = await _rv.state_of(work_id, card_id)
            if str(_st.get("batch") or "") and not session_facade.turn_holder(
                    work_id, card_id):
                from . import review_runner as _rr
                if await _rr.rerun_if_pending(work_id, card_id):
                    logger.info("[review] 停着的批次已续上 review=%s", card_id)
    except Exception as exc:  # noqa: BLE001 续不上不影响用户这一轮
        logger.warning("[review] 续轮失败 review=%s: %s", card_id, exc)
    return _res


# ============================================================
# [消息底座能力对齐 · 件5] 消息编辑 / 重发（C6）
# ============================================================

class EditMessageRequest(BaseModel):
    content: str = Field(min_length=1)


def _find_message_record(work_id: str, card_id: str, seq: int,
                         want_type: str) -> Optional[dict[str, Any]]:
    """按事件 seq 取一条指定类型的记录（找不到＝None）。

    seq 是**事件流**的 seq（timeline 渲染面用的就是它），不是会话块 seq——
    用户点的是屏幕上的那一条，屏幕渲染的是 timeline。
    """
    for rec in event_log.read(work_id, card_id):
        if int(rec.get("seq") or -1) == int(seq) and rec.get("type") == want_type:
            return rec
    return None


def _is_revoked(work_id: str, card_id: str, seq: int) -> bool:
    """该 seq 是否已被某条 revoke 覆盖（软删判定）。

    判据：存在 revoke{from_seq:F} 记录，其自身 seq 大于本条（＝作废在它之后
    发生）且 F ≤ 本条 seq。
    """
    for rec in event_log.read(work_id, card_id):
        if rec.get("type") != "revoke":
            continue
        try:
            f = int((rec.get("data") or {}).get("from_seq"))
            r_seq = int(rec.get("seq"))
        except (TypeError, ValueError):
            continue
        if r_seq > seq and f <= seq:
            return True
    return False


def _has_valid_reply(work_id: str, card_id: str, pair_id: str) -> Optional[bool]:
    """该提问（run_id）在事件流里是否已有**未作废**的回复。

    返回 None＝事件流无判据（无事件文件/找不到该提问记录，典型＝存量卡未
    迁移）→ 调用方回落既有「会话块」口径（判定语义逐字不变）。
    """
    try:
        items = event_log.timeline(work_id, card_id)
    except Exception:  # noqa: BLE001 事件流不可读＝无判据，回落既有口径
        return None
    idx = None
    for i, rec in enumerate(items):
        if rec.get("type") == "user_message" and str(rec.get("run_id") or "") == pair_id:
            idx = i
            break
    if idx is None:
        return None
    for rec in items[idx + 1:]:
        if rec.get("type") == "assistant_text" and str(rec.get("run_id") or "") == pair_id:
            return True
    return False


@router.post("/works/{work_id}/cards/{card_id}/messages/{seq}/edit")
async def edit_work_message(work_id: str, card_id: str, seq: int, req: EditMessageRequest):
    """编辑历史提问：revoke 该条及其后全部 → 以**新 run_id** 重生成（C6）。

    - 定位用事件流 seq（屏幕渲染的就是 timeline 的 seq）；
    - revoke 是**软删**：追加一条 revoke 记录标记 from_seq 起作废，不物理删字节；
    - 新回合走全新 pair_id ⇒ 会话文件追加一条新提问块（编辑后的正文）＋新回复；
    - 会话 .md 是 append-only 真相源，旧块仍在盘上（本任务不引入会话级软删，
      属下一步；timeline 渲染面已不显示被 revoke 的段）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    rec = _find_message_record(work_id, card_id, seq, "user_message")
    if rec is None:
        return _err(404, f"事件流中无此提问记录: seq={seq}")
    if _is_revoked(work_id, card_id, seq):
        return _err(404, f"该提问已被作废（seq={seq}），请对最新一条提问操作")
    await event_log.revoke(work_id, card_id, seq)
    session_ops.ops_log("message_edit", work_id, card_id,
                        {"seq": seq, "run_id": str(rec.get("run_id") or "")})
    logger.info("[件5] 编辑重生成 work=%s card=%s seq=%s（旧 run_id=%s 已作废）",
                work_id, card_id, seq, rec.get("run_id") or "")
    return await message_runner.await_spawned(message_runner._spawn_tracked(
        _run_message(work_id, card_id, req.content, None,
                     source_kind="human"),
        work_id=work_id, card_id=card_id))


@router.post("/works/{work_id}/cards/{card_id}/messages/{seq}/resend")
async def resend_work_message(work_id: str, card_id: str, seq: int):
    """重发历史提问：作废旧回复 → **复用原 pair_id** 重生成（C6）。

    复用 pair_id 是去重机制（既有「后端二次判定」）：判定口径扩展为「该提问
    在事件流里是否已有未作废的回复」——旧回复已被本口 revoke ⇒ 判为无回复
    ⇒ 不重复追加提问块，只重新产出回复。事件流无判据（存量未迁移卡）时
    回落既有会话块口径，行为逐字不变。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    rec = _find_message_record(work_id, card_id, seq, "user_message")
    if rec is None:
        return _err(404, f"事件流中无此提问记录: seq={seq}")
    if _is_revoked(work_id, card_id, seq):
        return _err(404, f"该提问已被作废（seq={seq}），请对最新一条提问操作")
    run_id = str(rec.get("run_id") or "")
    content = str((rec.get("data") or {}).get("content") or "")
    if not content.strip():
        return _err(400, "该提问记录正文为空，无法重发")
    # 只作废回复（提问保留）：找同 run_id 的第一条 assistant_text
    for later in event_log.read(work_id, card_id, from_seq=int(rec["seq"]) + 1):
        if later.get("type") == "assistant_text" and str(later.get("run_id") or "") == run_id:
            await event_log.revoke(work_id, card_id, int(later["seq"]))
            break
    session_ops.ops_log("message_resend", work_id, card_id, {"seq": seq, "run_id": run_id})
    logger.info("[件5] 重发重生成 work=%s card=%s seq=%s（复用 run_id=%s）",
                work_id, card_id, seq, run_id)
    return await message_runner.await_spawned(message_runner._spawn_tracked(
        _run_message(work_id, card_id, content, run_id or None,
                     source_kind="human"),
        work_id=work_id, card_id=card_id))


# [A8/R3-T119-T123] 人停端点：置位控制面（consume-once，接口被消费才算数）；
# 无在途回合＝幂等 no-op（不报错、不造轮）。
@router.post("/works/{work_id}/cards/{card_id}/stop")
async def post_work_stop(work_id: str, card_id: str, session: str = ""):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    # [席位会话] 会话级停：只停那一个会话的在途回合——不置卡级 halt
    # 标记、不级联子卡（seat 是人的私聊通道，停它不等于停卡）。
    if session:
        sk = str(session)
        if sk != card_id and not sk.startswith(card_id + "@"):
            return _err(400, "session 不属于本卡")
        return control.request_stop(work_id, sk)
    # [自动模式 2026-10-17 · 回灌 5700 块0.3] 停止三件：①停当轮（request_stop，
    # consume-once）②关自动继续＋级联子卡＋释放执行锁（stop_auto）。非 auto 卡
    # ⇒ stop_auto 全 no-op，停止行为逐字不变（红线 2）。合并返回（前端一次拿到
    # 全量结果）。
    # [强制停止 2026-10-24 · 用户令「停止必须强制」] 用户停止=强制:杀轮 +
    # goal 级联暂停 + **停止标记**(拒绝内部唤醒,直到用户再次发话)。
    res = control.halt(work_id, card_id, reason="用户停止", by="user")
    try:
        auto_res = await control.stop_auto(work_id, card_id)
    except Exception as exc:  # noqa: BLE001 停止路径绝不抛
        logger.error("[control] stop_auto 异常 work=%s card=%s: %s",
                     work_id, card_id, exc)
        auto_res = {"paused": [], "lock_released": False}
    return {**res, **auto_res}


@router.post("/works/{work_id}/cards/{card_id}/steer")
async def post_card_steer(work_id: str, card_id: str, req: dict):
    """**插话**：把一条用户消息投递进**正在跑**的这一轮。

    [5715] 此前 UI 上有"插话"（Cmd/Ctrl+Enter、`T.steerQueue` 文案），
    但实现是空的——运行中只弹一句「轮结束后依序发出」，用户等的是整轮跑完（1–8 分钟）。
    本端点是真投递：``steer.request_steer`` 置位 ⇒ ``message_runner`` 下一次模型
    调用前插进轮槽 ⇒ 模型下一轮就能看到。

    - **无在途回合** ⇒ ``applied:false``（前端回退成普通发送，不假装成功）；
    - 已在途 ⇒ ``applied:true``，消息进队列，下一轮模型调用生效。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    text = str((req or {}).get("content") or (req or {}).get("text") or "")
    res = await steer.request_steer(work_id, card_id, text)
    # [5715] 「没插上」也返回 200：端点成功执行了「尝试插话」这个动作，只是这一轮
    # 赶不上了（无在途回合）。用 409 会让前端弹一个错误提示——那不是错误，
    # 是正常的时序，处置是「回退成排队」而不是「报错」。
    return res


@router.post("/works/{work_id}/cards/{card_id}/auto/resume")
async def post_card_auto_resume(work_id: str, card_id: str):
    """**人工**恢复：把停在 paused / blocked 的自动模式卡重新拉起。

    [6702 移植 2026-10-17] 死锁兜底（``auto_await_resume_giveup``）会把卡停在
    paused 并只留一条 ops 痕迹——但全仓没有任何路径能把 ``goal_state`` 写回
    active：``goal_state`` 不在 ``ALLOWED_UPDATE_KEYS``；``ensure_goal_from_message``
    在 goal 非空时直接返回；切 ``auto_mode`` 只重算 perms。故补本端点作为
    **人工处置出口**（不动 PATCH 白名单——那会把内部态开成用户可任意写的口子）。

    语义：
      · 卡不存在 / 读不出            ⇒ 404
      · 非 auto 卡                   ⇒ 400（信息自带出路）
      · 无 goal                      ⇒ 400（信息自带出路）
      · ``goal_state == active``     ⇒ 200 ``{"resumed": False}``（幂等，不重复起轮）
      · ``paused`` / ``blocked``     ⇒ 落三字段 ＋ kick ⇒ 200 ``{"resumed": True}``
      · ``complete``                 ⇒ 用同一 objective 新建 goal（轮次归零）＋ kick
        [worker 卡可重新激活 2026-10-21 · 用户令] 改前这里 400「已完成不能恢复」，
        而发消息也不会动（goal 非空即早退）⇒ 跑完的卡只能新建一张卡才能接着干。
    """
    from . import auto_driver

    try:
        meta = card_store._meta_of(work_id, card_id) or {}
    except Exception as exc:  # noqa: BLE001
        return _err(404, f"读卡失败：{exc}")
    if not meta:
        return _err(404, f"卡片不存在：{card_id}")
    if not bool(meta.get("auto_mode")):
        return _err(400, "该卡不是自动模式卡；请先在卡详情里开启自动模式")
    if not str(meta.get("goal") or "").strip():
        return _err(400, "该卡还没有目标；给它发一条消息即可设定目标并起跑")
    state = str(meta.get("goal_state") or "")
    if state == auto_driver.GOAL_ACTIVE:
        return {"resumed": False, "reason": "已在推进中"}
    ok = await auto_driver.reactivate_card(work_id, card_id)
    if not ok:
        return _err(500, "恢复失败（状态写入未成功），请查看服务日志")
    return {"resumed": True, "goal_state": auto_driver.GOAL_ACTIVE,
            "from": state}


# [goal 域 2026-10-20 · 照抄 dsh-command-goal] 人面 /goal 命令。
# 语法：input 为空＝看状态；否则 clear / pause / resume / edit <objective> / <objective>。
@router.post("/works/{work_id}/cards/{card_id}/goal")
async def post_goal_command(work_id: str, card_id: str, req: dict):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    from ..goal import command as goal_command
    raw = str((req or {}).get("input") or "")
    result = await goal_command.execute_command(work_id, card_id, raw)
    # [worker 卡可改目标 2026-10-21 · 用户令] 建/改目标之后，auto 卡应当**立刻**按新
    # 目标跑——否则用户改完目标看着卡一动不动，以为又坏了。
    # 只对 create/edit 生效：pause/clear/resume 各自语义已在命令里落地，别插手。
    try:
        from . import auto_driver

        kind = str(goal_command.parse(raw).get("kind") or "")
        if result.get("ok") and kind in ("create", "edit"):
            meta = card_store._meta_of(work_id, card_id) or {}
            if bool(meta.get("auto_mode")):
                if str(meta.get("goal_state") or "") == auto_driver.GOAL_ACTIVE:
                    auto_driver.kick(work_id, card_id)
                else:
                    await auto_driver.reactivate_card(work_id, card_id)
    except Exception as exc:  # noqa: BLE001 起跑失败不影响命令本身的结果
        logger.warning("[goal] 改目标后起跑失败 work=%s card=%s: %s", work_id, card_id, exc)
    return result


# [实时反馈 2026-10-02] 调用进度查询：纯展示层，前端轮询用。
# 只读内存态，不进任何模型输入，不拦截任何调用——不是闸。
@router.get("/works/{work_id}/cards/{card_id}/progress")
async def get_work_progress(work_id: str, card_id: str, session: str = Query("")):
    if await asyncio.to_thread(work_store.read_work_header, work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    # [席位会话] 进度按会话键记——问 seat（card@N）只报它自己的回合。
    sid = str(session or "") or card_id
    st = progress.get_stage(work_id, sid)
    if sid == card_id and (st is None or st.get("stage") in ("done", "idle", "error")):
        from ..goal import wait_store

        if wait_store.enabled(work_id):
            waits = await asyncio.to_thread(wait_store.dispatch_wait_view, work_id, card_id)
            if waits:
                labels = "、".join(f"{w['child_card']}（{w['task']}）" for w in waits)
                return {**(st or {}), "stage": "waiting", "detail": f"等待 {labels}",
                        "active": False, "waits": waits}
    return st if st is not None else {"stage": "idle", "detail": "", "ts": 0.0}


# ============================================================
# [角色机制 5710] 角色卡：组阁 / 关注 / 巡检 / 判词 / 警报
# ============================================================

class CreateRoleRequest(BaseModel):
    title: str
    charter: str
    jurisdiction: Optional[dict[str, Any]] = None
    watch_card_ids: list[str] = Field(default_factory=list)
    signals: list[str] = Field(default_factory=list)
    speak_contract: Optional[dict[str, Any]] = None
    escalation: Optional[dict[str, Any]] = None


class RoleWatchRequest(BaseModel):
    card_ids: list[str] = Field(default_factory=list)
    action: str = "add"


class RoleProfileRequest(BaseModel):
    jurisdiction: Optional[dict[str, Any]] = None
    watch_card_ids: Optional[list[str]] = None
    signals: Optional[list[str]] = None
    speak_contract: Optional[dict[str, Any]] = None
    escalation: Optional[dict[str, Any]] = None
    charter: Optional[str] = None


class RoleDutyRequest(BaseModel):
    state: str
    note: str = ""


class RoleDirectiveRequest(BaseModel):
    target_card_id: str
    instruction: str
    acceptance: str
    due_at: str = ""


class RoleDirectiveVerifyRequest(BaseModel):
    status: str
    evidence: str = ""


@router.get("/works/{work_id}/roles")
async def list_work_roles(work_id: str):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    roles = []
    for m in role_room.list_roles(work_id):
        roles.append(await role_room.role_summary(
            work_id, str(m.get("card_id") or "")))
    return {"roles": roles}


@router.post("/works/{work_id}/roles")
async def create_work_role(work_id: str, req: CreateRoleRequest):
    """前端组阁入口：与根卡工具 create_role 同一执行体（同一套校验）。"""
    w = work_store.read_work(work_id)
    if w is None:
        return _err(404, f"剧本不存在: {work_id}")
    root_id = str(w.get("work_card_id") or "")
    cards = card_tools._collect_card_meta(work_id)
    res = await card_tools._h_create_role(work_id, root_id, {
        "title": req.title,
        "charter": req.charter,
        "jurisdiction": req.jurisdiction,
        "watch_card_ids": list(req.watch_card_ids or []),
        "signals": list(req.signals or []),
        "speak_contract": req.speak_contract,
        "escalation": req.escalation,
    }, cards)
    if isinstance(res, dict) and res.get("ok") is False:
        err = res.get("error") or {}
        return _err(400, str(err.get("message") or err.get("code") or "创建失败"))
    return JSONResponse(status_code=201, content=res)


@router.get("/works/{work_id}/roles/{role_id}")
async def get_work_role(work_id: str, role_id: str):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    meta = card_store._meta_of(work_id, role_id) or {}
    if not meta:
        return _err(404, f"卡片不存在: {role_id}")
    if str(meta.get("card_type") or "") != "role":
        return _err(400, f"{role_id} 不是角色卡")
    return await role_room.role_summary(work_id, role_id)


@router.patch("/works/{work_id}/roles/{role_id}")
async def patch_work_role(work_id: str, role_id: str, req: RoleProfileRequest):
    """根卡/用户更新角色档案（管辖域/关注信号/发言契约/升级线/职责书）。"""
    w = work_store.read_work(work_id)
    if w is None:
        return _err(404, f"剧本不存在: {work_id}")
    root_id = str(w.get("work_card_id") or "")
    args: dict[str, Any] = {"role_card_id": role_id}
    for key in ("jurisdiction", "speak_contract", "escalation", "charter"):
        val = getattr(req, key)
        if val is not None:
            args[key] = val
    if req.watch_card_ids is not None:
        args["watch_card_ids"] = list(req.watch_card_ids)
    if req.signals is not None:
        args["signals"] = list(req.signals)
    cards = card_tools._collect_card_meta(work_id)
    res = await card_tools._h_update_role_profile(work_id, root_id, args, cards)
    if isinstance(res, dict) and res.get("ok") is False:
        err = res.get("error") or {}
        return _err(400, str(err.get("message") or err.get("code") or "更新失败"))
    return res


@router.post("/works/{work_id}/roles/{role_id}/directives")
async def issue_role_directive(work_id: str, role_id: str, req: RoleDirectiveRequest):
    """UI 以角色身份下指令（同一个执行体；权限仍按角色闸）。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    cards = card_tools._collect_card_meta(work_id)
    res = await card_tools._h_issue_directive(work_id, role_id, {
        "target_card_id": req.target_card_id,
        "instruction": req.instruction,
        "acceptance": req.acceptance,
        "due_at": req.due_at,
    }, cards)
    if isinstance(res, dict) and res.get("ok") is False:
        err = res.get("error") or {}
        return _err(400, str(err.get("message") or err.get("code") or "下指令失败"))
    return JSONResponse(status_code=201, content=res)


@router.post("/works/{work_id}/roles/{role_id}/directives/{directive_id}/verify")
async def verify_role_directive(work_id: str, role_id: str, directive_id: str,
                                req: RoleDirectiveVerifyRequest):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    cards = card_tools._collect_card_meta(work_id)
    res = await card_tools._h_verify_directive(work_id, role_id, {
        "directive_id": directive_id,
        "status": req.status,
        "evidence": req.evidence,
    }, cards)
    if isinstance(res, dict) and res.get("ok") is False:
        err = res.get("error") or {}
        return _err(400, str(err.get("message") or err.get("code") or "验收失败"))
    return res


@router.post("/works/{work_id}/roles/{role_id}/duty")
async def set_work_role_duty(work_id: str, role_id: str, req: RoleDutyRequest):
    w = work_store.read_work(work_id)
    if w is None:
        return _err(404, f"剧本不存在: {work_id}")
    root_id = str(w.get("work_card_id") or "")
    cards = card_tools._collect_card_meta(work_id)
    res = await card_tools._h_set_role_duty(work_id, root_id, {
        "role_card_id": role_id, "state": req.state, "note": req.note,
    }, cards)
    if isinstance(res, dict) and res.get("ok") is False:
        err = res.get("error") or {}
        return _err(400, str(err.get("message") or err.get("code") or "操作失败"))
    return res


@router.post("/works/{work_id}/roles/{role_id}/check")
async def check_work_role(work_id: str, role_id: str):
    """人工触发一次巡检（有新同步才起回合；无新增则 started=false）。"""
    meta = card_store._meta_of(work_id, role_id) or {}
    if not meta:
        return _err(404, f"卡片不存在: {role_id}")
    if str(meta.get("card_type") or "") != "role":
        return _err(400, f"{role_id} 不是角色卡")
    return await role_room.manual_check(work_id, role_id)


@router.post("/works/{work_id}/roles/{role_id}/watch")
async def watch_role_cards(work_id: str, role_id: str, req: RoleWatchRequest):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    cards = card_tools._collect_card_meta(work_id)
    root_id = str(work_store.read_work(work_id).get("work_card_id") or "")
    res = await card_tools._h_role_watch_cards(work_id, root_id, {
        "role_card_id": role_id, "action": req.action,
        "card_ids": list(req.card_ids or []),
    }, cards)
    if isinstance(res, dict) and res.get("ok") is False:
        err = res.get("error") or {}
        return _err(400, str(err.get("message") or err.get("code") or "操作失败"))
    return res


@router.delete("/works/{work_id}/roles/{role_id}/watch/{card_id}")
async def unwatch_role_card(work_id: str, role_id: str, card_id: str):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    return await role_room.unlink(work_id, role_id, card_id, actor="用户")


@router.get("/works/{work_id}/alarms")
async def list_work_alarms(work_id: str, status: str = "open"):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    return {"alarms": role_room.list_alarms(work_id, status=status)}


@router.post("/works/{work_id}/alarms/{alarm_id}/ack")
async def ack_work_alarm(work_id: str, alarm_id: str):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    hits = [it for it in role_room.list_alarms(work_id, status="")
            if str(it.get("id") or "") == alarm_id]
    if not hits:
        return _err(404, f"警报不存在: {alarm_id}")
    ok = await role_room.ack_alarm(work_id, alarm_id)
    return {"ok": bool(ok), "alarm_id": alarm_id}


@router.post("/works/{work_id}/alarms/{alarm_id}/correct")
async def correct_work_alarm(work_id: str, alarm_id: str):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    ok = await role_room.correct_alarm(work_id, alarm_id, "user")
    if not ok:
        return _err(404, f"警报不存在或不可更正: {alarm_id}")
    return {"ok": True, "alarm_id": alarm_id, "status": "corrected"}


# ============================================================
# [function 实体化 · card_034] 职能：外部创建 / 列表（独立号段 fn_NNN，不进 cards）
# ============================================================

class CreateFunctionRequest(BaseModel):
    """外部建职能请求体（首测端点）。function_name / charter 必填（缺失在
    handler 内统一判 400，不依赖 pydantic 422——保证「4xx＋明确 message」口径）。"""
    function_name: Optional[str] = None
    charter: Optional[str] = None
    jurisdiction: Optional[dict[str, Any]] = None
    watch_card_ids: list[str] = Field(default_factory=list)
    signals: list[str] = Field(default_factory=list)
    speak_contract: Optional[dict[str, Any]] = None
    escalation: Optional[dict[str, Any]] = None
    ratified_by: Optional[str] = None


@router.get("/works/{work_id}/functions")
async def list_work_functions(work_id: str):
    """列出该 work 全部职能的 function_id / function_name / duty / watch。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    profs = function_store.list_profiles(work_id)
    out = []
    for prof in profs:
        watch = (prof.get("watch") or {})
        out.append({
            "function_id": prof.get("function_id"),
            "function_name": prof.get("function_name"),
            "duty": (prof.get("duty") or {}).get("state") or "active",
            "watch": watch.get("cards") or [],
        })
    return {"functions": out}


@router.get("/works/{work_id}/functions/{function_id}")
async def get_work_function(work_id: str, function_id: str):
    """单个职能的完整档案（左栏点击职能行时用）。

    [职能入口 2026-10-22 · 用户令「fn 角色卡前端没有任何入口，应该像以前的角色卡
    一样挂在列表上」] nav 里只带 id/名字/状态（省传输），职责书等正文按需拉这一条。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    prof = function_store.get_profile(work_id, function_id)
    if not prof:
        return _err(404, f"职能不存在: {function_id}")
    return {"function": prof}


@router.get("/works/{work_id}/functions/{function_id}/timeline")
async def get_function_timeline(work_id: str, function_id: str,
                                tail: int = 60):
    """职能的对话流（职能回合产生的事件）。

    [职能对话 2026-10-22 · 用户「职能卡没有对话的吗？点不进去啊」]
    职能不进 cards 表 ⇒ 走不了 `/cards/{cid}/timeline`（那条会先校验卡存在）。
    事件流本身是按 key 落盘的（``events/{key}.jsonl``），所以这里直接按 function_id 读。
    还没跑过回合的职能返回空数组（不是错误）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    prof = function_store.get_profile(work_id, function_id)
    if not prof:
        return _err(404, f"职能不存在: {function_id}")
    # [职能实体化 A 案 2026-10-22] 职能回合以 **card_id** 跑（cards 行是基础设施句柄）
    # ⇒ 事件流落在 card_id 的键上，不是 fn_NNN。旧职能（迁移前）才按 fn_id 落。
    key = str(prof.get("card_id") or "") or function_id
    items = event_log.timeline(work_id, key, tail=max(1, min(int(tail or 60), 400)))
    return {"function_id": function_id, "card_id": key, "items": items}


@router.post("/works/{work_id}/functions")
async def create_work_function(work_id: str, req: CreateFunctionRequest):
    """外部建职能：独立号段 fn_NNN，不写 cards 表（职能不进卡片世界）。

    与根卡工具 create_function 同一存储体（function_store.create_function），
    档案形状照 role_room.make_profile（默认值与旧角色路径同源）。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    name = (req.function_name or "").strip()
    charter = (req.charter or "").strip()
    if not name:
        return _err(400, "function_name 不能为空（写清这是什么职能）")
    if not charter:
        return _err(400, "charter 不能为空（职责书：对什么负责、什么情况发言、什么情况沉默）")
    watch = [str(c) for c in (req.watch_card_ids or []) if c]
    prof = role_room.make_profile(
        name, charter,
        jurisdiction=req.jurisdiction,
        watch_cards=watch,
        signals=req.signals,
        speak_contract=req.speak_contract,
        escalation=req.escalation,
        ratified_by=req.ratified_by or "http:external",
    )
    prof["function_name"] = name
    created = await function_store.create_function(work_id, name, prof)
    fid = str(created.get("function_id") or "")
    # [职能实体化 A 案 2026-10-22] 同工具路径：建职能同时建它的 cards 行（id=fn_NNN）。
    await card_tools.ensure_function_card(work_id, fid, name)
    return JSONResponse(status_code=201, content={
        "function_id": fid,
        "function_name": name,
        "watch": [str(c) for c in ((created.get("watch") or {}).get("cards") or [])],
        "duty": (created.get("duty") or {}).get("state") or "active",
        "in_cards_table": True,
    })



# ============================================================
# 项目统筹（coordination，2026-11-21 任务一）：任命/状态/计划版本。
# 判断归模型、调度归任务三；这里只有机械事实的用户控制面。
# ============================================================

class CoordinationOpRequest(BaseModel):
    op: str
    instruct: Optional[dict] = None
    models: Optional[dict] = None
    mode: str = ""
    next_review_at: str = ""
    assignment_id: str = ""
    note: str = ""
    # [读入版本 2026-11-21 · 用户令] 任务书「任命以外的变更带当前任命标识
    # 和读入版本」：控制变更（pause/resume/revoke/finish/set_mode/set_grant）
    # 必带 expected_rev，后端校验不匹配 ⇒ 409。wake 是入账，不带。
    expected_rev: Optional[int] = None
    # [2026-11-23 · 计划板] 面板结构化条目编辑：与强模型 coord_plan_board
    # 同一保存入口（单事务整批校验＋版本推进）；changes=[{op:add|update,…}]
    changes: Optional[list] = None
    approach: Optional[str] = None
    reason: str = ""


class CoordinationPlanPatch(BaseModel):
    assignment_id: str
    expected_rev: int
    plan: dict


class CoordinationChatRequest(BaseModel):
    assignment_id: str
    expected_rev: int
    content: str = Field(min_length=1, max_length=12000)


def _coord_err(exc: "object") -> JSONResponse:
    """CoordinationError → HTTP（404/400/409/403）。"""
    from ..storage import coordination_store as _cs
    assert isinstance(exc, _cs.CoordinationError)
    status = {"not_found": 404, "validation": 400,
              "conflict": 409, "denied": 403, "model_unavailable": 502,
              "coordination_execution_failed": 500}.get(exc.code, 400)
    body: dict[str, Any] = {"error": exc.message}
    body.update(exc.extra or {})
    return JSONResponse(status_code=status, content=body)


def _coord_store():
    from ..storage import coordination_store as _cs
    return _cs


@router.get("/works/{work_id}/coordination")
async def list_work_coordination(work_id: str):
    """本 work 的统筹计划列表（导航用，只读；打开/刷新/浏览历史不唤醒模型）。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    _cs = _coord_store()
    return {"plans": _cs.list_plans(work_id)}


@router.get("/works/{work_id}/coordination/agent")
async def get_project_coordination(work_id: str, history: bool = False,
                                   rev: Optional[int] = None, history_id: Optional[int] = None):
    panel = await get_card_coordination(
        work_id, _coord_store().PROJECT_AGENT_ID, history=history, rev=rev, history_id=history_id)
    if isinstance(panel, dict) and panel.get("models"):
        from . import coordination_runner, model_config
        from ..infra import policy_runner
        catalog = (model_config.load() or {}).get("models") or {}
        panel["model_labels"] = {
            role: str((catalog.get(route) or {}).get("model") or route)
            for role, route in panel["models"].items()
        }
        panel["inspection_status"] = (
            "paused" if panel.get("state") == "paused" else
            "missing_models" if any(panel["models"].get(role) not in catalog for role in ("strong", "weak")) else
            "harness_off" if policy_runner._off() else
            "ready" if coordination_runner.project_inspection_rules(work_id, panel) else "waiting_policy"
        )
    return panel


@router.get("/works/{work_id}/cards/{card_id}/coordination")
async def get_card_coordination(work_id: str, card_id: str,
                                history: bool = False,
                                rev: Optional[int] = None,
                                history_id: Optional[int] = None):
    """卡面「统筹计划」面板：当前任命、计划、版本、授权、到期、待办、回执。

    尚无任命时返回空面板（state=none，**不写库**）。?history=1 附版本史
    索引摘要；?history_id=N 按修订记录主键回读该版**完整计划正文**
    （跨任命重号后仍能唯一定位）；?rev=N 按当前任命链内版本号回读
    （跨任命重号时取最新一次任命）。历史回读不唤醒模型。
    """
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    _cs = _coord_store()
    try:
        out = _cs.panel(work_id, card_id, history=history, rev=rev,
                        history_id=history_id)
        # [下一批 ③] 面板只读汇总：行动状态/专业答复/QA 结论
        # （只随面板 GET 读，不唤醒模型、不改任何状态）
        try:
            from . import coordination_runner
            out.update(coordination_runner.board_summary(work_id, card_id))
        except Exception as exc:  # noqa: BLE001 汇总失败不挡计划面板
            logger.warning("[coordination] 面板汇总失败 card=%s: %s",
                           card_id, exc)
        return out
    except Exception as exc:  # noqa: BLE001 统一转 HTTP
        if type(exc).__name__ == "CoordinationError":
            return _coord_err(exc)
        logger.warning("[coordination] panel 失败 work=%s card=%s: %s",
                       work_id, card_id, exc)
        return _err(500, f"面板读取失败: {exc}")


@router.post("/works/{work_id}/cards/{card_id}/coordination")
async def post_card_coordination(work_id: str, card_id: str, req: CoordinationOpRequest):
    return _err(403, "旧版统筹记录已归档。请打开项目统筹。")


@router.post("/works/{work_id}/coordination/agent")
async def post_project_coordination(work_id: str, req: CoordinationOpRequest):
    """项目级统筹的模型、运行状态、发令范围与计划板控制面。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    _cs = _coord_store()
    card_id = _cs.PROJECT_AGENT_ID
    try:
        if req.op == "configure":
            out = await _cs.configure_project_agent(work_id, req.models)
        elif req.op in ("pause", "resume", "wake",
                        "set_grant", "set_models"):
            # [读入版本 2026-11-21 · 用户令] 变更类控制操作必带 expected_rev
            # 并在后端校验（不匹配 409 带最新版本）；wake 是入账，不带。
            if req.op != "wake" and req.expected_rev is None:
                return _err(400,
                            f"{req.op} 是变更操作，须带读入版本 expected_rev"
                            "（面板当前显示的 rev）")
            out = await _cs.control_op(
                work_id, card_id, assignment_id=req.assignment_id,
                op=req.op, observe=None,
                instruct=req.instruct, models=req.models,
                note=req.note, expected_rev=req.expected_rev)
        elif req.op == "board_apply":
            # [2026-11-23 · 计划板] 用户面板条目编辑——与模型 coord_plan_board
            # 同一版本保存入口（含暂停期可维护）；冲突 409 带当前版本与条目。
            if req.expected_rev is None:
                return _err(400, "board_apply 须带读入版本 expected_rev")
            return await _cs.board_apply(
                work_id, card_id, assignment_id=req.assignment_id,
                expected_rev=req.expected_rev, changes=req.changes,
                reason=req.reason or "面板编辑", by="user", approach=req.approach)
        else:
            return _err(400, f"项目统筹不支持操作 {req.op!r}")
    except Exception as exc:  # noqa: BLE001 统一转 HTTP
        if type(exc).__name__ == "CoordinationError":
            return _coord_err(exc)
        raise
    appt = (out or {}).get("appointment") or {}
    if req.op == "wake" and out.get("ok"):
        from ..infra import coordination_watcher
        wake = appt["pending"][-1]
        coordination_watcher._spawn_strong_turn(work_id, card_id, appt["assignment_id"],
                                               "user_wake", _cs.wake_key(wake))
    return {
        "ok": True,
        "assignment_id": appt.get("assignment_id", ""),
        "state": appt.get("state", ""),
        "mode": appt.get("mode", ""),
        "rev": appt.get("rev", 0),
        "op_seq": appt.get("op_seq", 0),
        "next_review_at": appt.get("next_review_at", ""),
    }


@router.get("/works/{work_id}/cards/{card_id}/coordination/chat")
async def get_coordination_chat(work_id: str, card_id: str):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    from . import coordination_runner
    blocks = await coordination_runner.read_user_chat(work_id, card_id)
    return {"messages": [
        {key: b[key] for key in ("seq", "actor", "content", "ts", "timestamp", "model", "run_id") if key in b}
        for b in blocks
    ]}


@router.get("/works/{work_id}/coordination/agent/chat")
async def get_project_coordination_chat(work_id: str):
    return await get_coordination_chat(work_id, _coord_store().PROJECT_AGENT_ID)


@router.get("/works/{work_id}/coordination/agent/runs")
async def get_coordination_runs(work_id: str, active: bool = False):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    # [事件循环冻结 2026-11-25] list_runs 内走 card_db.read_sync（同步 SQLite），
    # 本端点被聊天页 5s 轮询 ⇒ 进线程，不占循环。
    return {"runs": await asyncio.to_thread(
        _coord_store().list_runs, work_id, active_only=active)}


@router.get("/works/{work_id}/coordination/agent/runs/{run_id}")
async def get_coordination_run(work_id: str, run_id: str):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    run = _coord_store().get_run(work_id, run_id)
    if not run:
        return _err(404, "子会话不存在")
    from . import coordination_runner
    blocks = await coordination_runner.read_coordination_run(work_id, run_id)
    return {**run, "messages": [
        {**{key: b.get(key) for key in ("seq", "timestamp", "content", "model",
                                       "tool_calls", "tool_call_id", "status")},
         "actor": (b.get("coordination_scope") or {}).get("kind", "strong_step")}
        for b in blocks
    ]}


@router.post("/works/{work_id}/cards/{card_id}/coordination/chat")
async def post_coordination_chat(work_id: str, card_id: str, req: CoordinationChatRequest):
    return _err(403, "旧版统筹会话已归档。请打开项目统筹。")


@router.post("/works/{work_id}/coordination/agent/chat")
async def post_project_coordination_chat(work_id: str, req: CoordinationChatRequest):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    from . import coordination_runner
    try:
        run_id = await coordination_runner.run_user_chat(
            work_id, _coord_store().PROJECT_AGENT_ID, assignment_id=req.assignment_id,
            expected_rev=req.expected_rev, content=req.content)
    except _coord_store().CoordinationError as exc:
        return _coord_err(exc)
    return {"ok": True, "run_id": run_id}


@router.patch("/works/{work_id}/cards/{card_id}/coordination")
async def patch_card_coordination(work_id: str, card_id: str, req: CoordinationPlanPatch):
    return _err(403, "旧版统筹记录已归档。请打开项目统筹。")


@router.patch("/works/{work_id}/coordination/agent")
async def patch_project_coordination(work_id: str, req: CoordinationPlanPatch):
    """保存完整新计划（乐观并发）：expected_rev 过期返回 409＋最新版本。"""
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    _cs = _coord_store()
    try:
        out = await _cs.save_plan(
            work_id, _cs.PROJECT_AGENT_ID, assignment_id=req.assignment_id,
            expected_rev=req.expected_rev,
            plan={key: value for key, value in req.plan.items() if key != "items"}, by="user")
    except Exception as exc:  # noqa: BLE001 统一转 HTTP
        if type(exc).__name__ == "CoordinationError":
            return _coord_err(exc)
        raise
    appt = (out or {}).get("appointment") or {}
    return {"ok": True, "rev": appt.get("rev", 0),
            "updated_at": appt.get("updated_at", "")}


# [phase8.5] 原文只读端点（给未来前端留口，不加写端点）
@router.get("/works/{work_id}/manuscript")
async def list_work_manuscript(work_id: str):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    return {"chapters": manuscript_store.list_chapters(work_id)}


@router.get("/works/{work_id}/manuscript/{chapter}")
async def read_work_manuscript(
    work_id: str,
    chapter: str,
    para_start: Optional[int] = None,
    para_end: Optional[int] = None,
):
    if work_store.read_work(work_id) is None:
        return _err(404, f"剧本不存在: {work_id}")
    try:
        return manuscript_store.read_chapter(
            work_id, chapter, para_start=para_start, para_end=para_end,
        )
    except ChapterNotFoundError:
        return _err(404, f"章节不存在: {chapter}")


# [无内容预设改造 2026-10-02] 方法论库三端点（GET /methodology 等）已删除：
# 模型自产内容入库并回流注入是自我繁殖污染链（m_0001/m_0002 事件）。


# ============================================================
# 兼容层（旧前端不断服）：固定转发 work_001
# ============================================================

@router.get("/canvas")
async def get_canvas_compat():
    # [画布第二步 D2] 兼容端点随主端点一并合并 positions（RD-06：不许留死角——
    # load() 返回里不再有 positions，不改这里会静默丢键）。
    # [画布重构 2026-10-15] 同主端点改走 cards 表坐标列，响应结构不变。
    _data = await asyncio.to_thread(canvas_store.load, DEFAULT_WORK_ID)
    return {**_data,
            "positions": await canvas_store.load_positions(DEFAULT_WORK_ID)}


@router.post("/cards")
async def create_card_compat(req: CreateCardRequest):
    if req.source not in card_store.ALLOWED_SOURCE:
        return _err(400, f"source 非法: {req.source}，只允许 {list(card_store.ALLOWED_SOURCE)}")
    try:
        result = await card_store.create_card(
            DEFAULT_WORK_ID, req.title, req.source,
            card_type=req.card_type, parent=req.parent,
            charter=req.charter, conclusion=req.conclusion,
            goal=req.goal,   # [自动模式 G1] 兼容层建卡同口径透传 goal
        )
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")
    if "error" in result:
        return _err(400, result["error"])
    return JSONResponse(status_code=201, content=result)


@router.get("/cards/{card_id}")
async def get_card_compat(card_id: str):
    try:
        result = await card_store.read_card(DEFAULT_WORK_ID, card_id)
    except CardNotFoundError:
        return _err(404, f"卡片不存在: {card_id}")
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")
    return _apply_block_set(result, DEFAULT_WORK_ID)


@router.patch("/cards/{card_id}")
async def patch_card_compat(card_id: str, req: PatchCardRequest):
    if not req.history_note.strip():
        return _err(400, "history_note 必填非空")
    req.updates.pop("status", None)  # [phase8.3] 收到 status 忽略，不报错
    illegal = set(req.updates) - ALLOWED_UPDATE_KEYS
    if illegal:
        return _err(400, f"updates 含不允许的键: {sorted(illegal)}")
    try:
        result = await card_store.update_card(DEFAULT_WORK_ID, card_id, req.updates, req.history_note)
    except CardNotFoundError:
        return _err(404, f"卡片不存在: {card_id}")
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")
    if "error" in result:
        return _err(400, result["error"])
    return _apply_block_set(result, DEFAULT_WORK_ID)


@router.get("/cards/{card_id}/session")
async def get_session_compat(card_id: str):
    try:
        await card_store.read_card(DEFAULT_WORK_ID, card_id)
    except CardNotFoundError:
        return _err(404, f"卡片不存在: {card_id}")
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")
    # [A6a/T069-T072] 读切换（兼容层）：统一读入门面
    return await session_facade.read(DEFAULT_WORK_ID, card_id)


@router.post("/ctl/run_message")
async def ctl_run_message(req: CtlRunMessageRequest):
    """[多进程拆分] 属主 runner 入口：替调用方在本进程跑该卡回合。"""
    return await message_runner.await_spawned(message_runner._spawn_tracked(
        _run_message(req.work_id, req.card_id, req.content,
                     req.client_pair_id, append_user=req.append_user,
                     op=req.op, source=req.source,
                     source_kind=req.source_kind, act_as=req.act_as,
                     act_meta=req.act_meta, ctx_card=req.ctx_card,
                     tool_allow=(set(req.tool_allow)
                                 if req.tool_allow else None),
                     profile=req.profile, prior_extra=req.prior_extra,
                     task_binding=req.task_binding),
        work_id=req.work_id, card_id=req.card_id))


class CtlCoordinationTurnRequest(BaseModel):
    work_id: str
    card_id: str
    assignment_id: str
    trigger: str
    request_id: str


@router.post("/ctl/coordination_turn")
async def ctl_coordination_turn(req: CtlCoordinationTurnRequest):
    from ..infra import coordination_watcher

    if req.trigger == "weak_observation":
        turn = coordination_watcher.run_owned_batch(
            req.work_id, req.card_id, req.assignment_id, req.request_id)
    else:
        turn = coordination_watcher.run_owned_turn(
            req.work_id, req.card_id, req.assignment_id, req.trigger, req.request_id)
    return await message_runner.await_spawned(message_runner._spawn_tracked(
        turn, work_id=req.work_id, card_id=req.card_id))


@router.post("/ctl/deliver")
async def ctl_deliver(req: CtlDeliverRequest):
    """[多进程拆分] 属主 runner 入口：替调用方在本进程判 pending/起回合。"""
    delivered = await message_runner.deliver_now(
        req.work_id, req.card_id, text=req.text, steer_text=req.steer_text,
        source_kind=req.source_kind, source=req.source, msg_type=req.msg_type)
    return {"delivered": bool(delivered)}


class CtlCoordinationDeliverRequest(BaseModel):
    work_id: str
    card_id: str
    assignment_id: str
    rev: int
    action_key: str


@router.post("/ctl/coordination_deliver")
async def ctl_coordination_deliver(req: CtlCoordinationDeliverRequest):
    from . import coordination_runner
    from ..infra import procs

    if procs.is_web():
        return _err(404, "此入口供收件 runner 使用")
    return await coordination_runner.coordination_deliver(
        req.work_id, req.card_id, assignment_id=req.assignment_id,
        rev=req.rev, action_key=req.action_key)


@router.post("/ctl/review_step")
async def ctl_review_step(req: CtlReviewStepRequest):
    """[多进程拆分] 场卡属主入口：替调用方在本进程跑评审一步。

    run_once 入口自查分片：走到这里时属主已是本进程，不再转发。
    """
    from . import review_runner as _rr
    return await _rr.run_once(req.work_id, req.review_id, hint=req.hint,
                              expect=req.expect)


@router.post("/ctl/review_snapshot")
async def ctl_review_snapshot(req: CtlReviewSnapshotRequest):
    from . import review_runner

    return await review_runner.review_snapshot(req.work_id, req.review_id, caller=req.caller)


@router.post("/ctl/review_resume")
async def ctl_review_resume(req: CtlReviewResumeRequest):
    from . import review_runner

    return await review_runner.request_resume(req.work_id, req.target_id, seat=req.seat,
                                              spawn=req.spawn, source=req.source)


@router.post("/ctl/review_open_batch")
async def ctl_review_open_batch(req: CtlReviewOpenBatchRequest):
    from ..storage import review_store

    return await review_store.open_batch(**req.model_dump())


@router.post("/ctl/align_kick")
async def ctl_align_kick(req: CtlAlignKickRequest):
    """[多进程拆分] 对齐场属主入口：替调用方在本进程唤起场驱动。

    kick 入口自查分片：走到这里时属主已是本进程，本地 spawn 不再转发。
    """
    from . import align_runner as _ar
    return {"kicked": _ar.kick(req.work_id, req.align_card_id)}


@router.post("/cards/{card_id}/messages")
async def post_message_compat(card_id: str, req: PostMessageRequest):
    return await message_runner.await_spawned(message_runner._spawn_tracked(
        _run_message(DEFAULT_WORK_ID, card_id, req.content, req.pair_id,
                     source_kind="human"),
        work_id=DEFAULT_WORK_ID, card_id=card_id))


# ============================================================
# messages 主链路（工具循环 + 建卡协议闭环）
# ============================================================

async def _run_message(work_id: str, card_id: str, content: str,
                       client_pair_id: Optional[str] = None,
                       append_user: bool = True,
                       op: str = "",
                       source: Optional[dict[str, Any]] = None,
                       source_kind: str = "internal",
                       act_as: str = "",
                       act_meta: Optional[dict[str, Any]] = None,
                       ctx_card: str = "",
                       tool_allow: Optional[set] = None,
                       profile: str = "",
                       prior_extra: Optional[list] = None,
                       session_id: str = "",
                       persona: str = "",
                       task_binding: Optional[dict[str, Any]] = None,
                       admission: Callable[[], bool] | None = None) -> Any:
    from ..infra import procs as _procs
    if (_procs.is_runner()
            and _procs.owner_index_of(work_id, card_id)
            != _procs.runner_index()):
        if admission is not None:
            return _err(409, "请向收件卡属主提交原行动")
        # [多进程拆分] 卡不归本片——透明转发到属主 runner，调用方零感知。
        return await _procs.forward_run(work_id, card_id, {
            "work_id": work_id, "card_id": card_id, "content": content,
            "client_pair_id": client_pair_id, "append_user": append_user,
            "op": op, "source": source, "source_kind": source_kind,
            "act_as": act_as, "act_meta": act_meta, "ctx_card": ctx_card,
            "tool_allow": sorted(tool_allow) if tool_allow else None,
            "profile": profile, "prior_extra": prior_extra,
            "session_id": session_id, "persona": persona,
            # [批二·按任务缩量 2026-11-20] 显式任务绑定随转发带过去（跨片不丢）。
            "task_binding": task_binding})
    # [席位会话 2026-11-18 · 一卡多会话] 会话锚：附加会话＝card@N，
    # 会话文件/历史/事件流/回合锁/停止登记全部按它寻址——与主会话并行
    # （锁在会话键上不在卡键上），卡面事实仍归卡。
    sid = str(session_id or "") or card_id
    """完整 messages 链路，新旧路由共用。

    顺序：读卡 → 取历史 → 追加用户消息 → context_assembler 组装 →
    prompts.build_system_prompt → 带工具的工具循环 → parse_proposals →
    apply_proposals → 写 prompt 日志 → 追加 assistant 消息 → 返回。

    [T10] client_pair_id：前端重发时携带的被重发提问原 pair_id（正常提问为 None）。
    [迭代四 K3] append_user：卡间调起复用主链时传 False——激励文只走当轮
    user_prompt，绝不落收件方档案（「假人声混进档案」禁区）。默认 True ⇒
    全部既有调用方（三参形态）行为逐字不变。
    """

    # [强制停止 2026-10-24] 停止标记闸:halted 的卡拒绝一切**内部**唤醒
    # (goal 续轮已被 pause 治住;这里治收件箱调起/汇聚/巡检这些旁路)。
    # 用户直接发话(source_kind="human")= 解除停止并继续——人是最高权威。
    # [2026-11-10] direct(父卡下行指令)同级豁免:闸挡的是「停止时已在途的
    # 残留唤醒」,停后新到的指令是新命令不是幽灵——停≠焊死,环境流量
    # (report/sync/巡检)照旧被挡、信留会话等解除。
    _halt = control.is_halted(work_id, card_id)
    if _halt is not None:
        if source_kind in ("human", "directive") and admission is None:
            control.unhalt(work_id, card_id,
                           by=("user" if source_kind == "human"
                               else str((source or {}).get("from") or "card")),
                           via=source_kind)
            logger.info("[control] %s 到达,解除强制停止 card=%s",
                        source_kind, card_id)
        elif source_kind not in ("human", "directive"):
            session_ops.ops_log("card_halted_reject", work_id, card_id,
                                {"reason": _halt.get("reason"),
                                 "wake": str(source_kind)})
            logger.info("[control] 强制停止中的卡拒绝内部唤醒(%s) card=%s",
                        source_kind, card_id)
            return {"error": {"code": "halted",
                              "message": "该卡已被强制停止:"
                                         + str(_halt.get("reason") or "")}}
    # [沉默 2026-10-24] 沉默的卡拒内部唤醒(信留收件箱);用户直接发话可达
    # (人是最高权威)但**不解除沉默**——解除唯一口=silence_card(activate)。
    try:
        from ..storage import governance_store as _gov
        if source_kind != "human" and _gov.is_silenced(work_id, card_id):
            session_ops.ops_log("card_silenced_reject", work_id, card_id,
                                {"wake": str(source_kind)})
            return {"error": {"code": "silenced",
                              "message": "该卡处于沉默态(完工后被上级静音),"
                                         "不再接收内部消息"}}
    except Exception:  # noqa: BLE001 治理表读不出 ⇒ 不挡(旧行为)
        pass
    # [信息流重出 Task4] 标记本请求的逐字流归属卡。model_service.call_main 经
    # contextvar 取到它，才把增量落到 /tokens 独立流；函数退出时还原，
    # 避免污染同进程后续请求（凝练/归拢等无卡调用自然无逐字流）。
    _stream_ctx_token = event_stream.set_stream_context(work_id, sid)
    # [A4/S4-T083-T084] 主线回合登记逻辑互斥体：同卡已有在途（主线回合或凝练
    # 支线共用一登记处，T086）→ 409 拒绝、不排队（10-08 口径；排队策略归迭代二
    # T085）。owner=turn:{uuid 前 8 位}；拒绝经 ops 通道留痕。
    # [席位会话] 锁按**会话键**——一卡多会话允许并行（用户令 2026-11-18）。
    turn_owner = f"turn:{uuid.uuid4().hex[:8]}"
    if not session_facade.turn_try_acquire(work_id, sid, turn_owner):
        holder = session_facade.turn_holder(work_id, sid)
        session_ops.ops_log("mutex_reject", work_id, card_id,
                            {"owner": turn_owner, "holder": holder})
        logger.warning("[A4] 同卡在途拒绝 409 work=%s card=%s holder=%s",
                       work_id, card_id, holder)
        event_stream.reset_stream_context(_stream_ctx_token)
        # [立刻停止 2026-10-21] 括号里原来是内部回合编号（turn:1a2b3c4d），
        # 用户看不懂也没法处理。说人话 + 给出唯一有效动作。
        return _err(409, "这张卡正在跑（回合进行中）。点「停止」会立刻中断，然后就能发消息。")
    # [立刻停止 2026-10-21 · 用户令] 把本轮协程登记到 control：停止端点直接
    # cancel 它，**不再「置位等步边界」**——一轮模型调用可能跑几分钟，步边界
    # 恰恰在最需要停的时候等不到（实测 card_031 卡在流里 9 分钟，停止无效）。
    _turn_task = asyncio.current_task()
    control.bind_turn_task(work_id, sid, _turn_task)
    # [自动模式 2026-10-17 · 回灌 5700 块0.3 · 方案 §3.8] 起回合前经**执行闸**：
    # 串行模式下拿不到锁＝**排队等待**（await，不是 409——这是与上面卡互斥体的
    # 关键差别）；并行模式直接过；同卡已持有（＝本卡目标生命周期内继续跑）⇒
    # no-op。取在互斥体之后：同卡重入被互斥体挡在前面，闸上不会出现同卡双取。
    try:
        await serial_gate.acquire(work_id, sid)
    except asyncio.CancelledError:
        # 停在「等执行闸」这一瞬间：互斥体已登记，必须在这里放掉（还没进下面的 try）
        session_facade.turn_release(work_id, sid, turn_owner)
        control.unbind_turn_task(work_id, sid, _turn_task)
        event_stream.reset_stream_context(_stream_ctx_token)
        raise
    if admission is not None:
        accepted = False
        try:
            accepted = admission()
        finally:
            if not accepted:
                serial_gate.release(work_id, sid)
                session_facade.turn_release(work_id, sid, turn_owner)
                control.unbind_turn_task(work_id, sid, _turn_task)
                event_stream.reset_stream_context(_stream_ctx_token)
        if not accepted:
            if (source or {}).get("kind") == "deploy":
                return _err(409, "差事已关闭或起轮已被接纳")
            return _err(409, "待接收的统筹指令已失效或已唤醒")
        if _halt is not None:
            control.unhalt(work_id, card_id, by=str((source or {}).get("from") or "card"),
                           via=source_kind)
    if source and source.get("kind") in ("review_activation", "review_dispatch"):
        from . import review_runner

        block_reason = "review_dispatch_unverified"
        try:
            if source["kind"] == "review_activation":
                current = await review_runner.activation_wake_is_current(
                    work_id, card_id, source)
                block_reason = "" if current else "review_activation_stale"
            else:
                block_reason = await review_runner.dispatch_block_reason(
                    work_id, card_id, source, phase="turn")
        finally:
            if block_reason:
                serial_gate.release(work_id, sid)
                session_facade.turn_release(work_id, sid, turn_owner)
                control.unbind_turn_task(work_id, sid, _turn_task)
                event_stream.reset_stream_context(_stream_ctx_token)
        if block_reason == "review_dispatch_unverified":
            return _err(503, "评审指令待核实")
        if block_reason:
            return _err(409, "待接收的评审请求已变更")
    failed = False
    # [goal 域 2026-10-20 · 照抄 dsh] 回合来源。工具权威判定（create/edit/pause/
    # resume 必须直接人类回合；complete/blocked 允许当前 goal round）全靠它。
    # 缺省＝人类回合（原版 ``Agent.followup()`` 省略 source 时解析为 user）。
    from ..goal import authority as goal_authority
    from ..goal import driver as goal_driver
    turn_source = dict(source) if source else {"kind": "user"}
    source_token = goal_authority.set_turn_source(turn_source)
    if turn_source.get("kind") == "user":
        # 人插话 ⇒ 自动轮让位（原版 agent/inbox/inserted 的 competingQueued）
        goal_driver.notify_human_input(work_id, card_id)
    outcome = "ok"
    # [harness 第 1 步 2026-10-28] 出参槽：让 finally 里的 turn_end 也能拿到
    # 本轮的轮次数（异常/取消路径没有返回值，但 turn_end 三条路径都要发）。
    _stats: dict[str, Any] = {}
    try:
        result = await _run_message_inner(work_id, card_id, content, client_pair_id,
                                          append_user=append_user, op=op,
                                          source=turn_source,
                                          # [调用来源与真实回执 2026-11-19] 透传来源
                                          # 标记——绑定动作回执闸判「指令唤醒回合」用它。
                                          source_kind=source_kind,
                                          stats=_stats,
                                          act_as=act_as, act_meta=act_meta,
                                          ctx_card=ctx_card, tool_allow=tool_allow,
                                          profile=profile, prior_extra=prior_extra,
                                          session_id=sid, persona=persona,
                                          task_binding=task_binding)
    except asyncio.CancelledError:
        # 取消 ⇒ 已预留/已接纳的那一轮必须 pause 目标，绝不能自动重启（原版
        # turn/end reason=aborted 的 idle 检查点语义）。
        outcome = "aborted"
        failed = True
        raise
    except BaseException:
        # 异常＝回合未正常收口（dsh 口径：异常结果**不自动重试**）⇒ 撤销续轮，
        # 执行锁必须在 finally 里放掉，否则串行队列全部饿死。
        outcome = "error"
        failed = True
        raise
    else:
        # [turn_end 事实修正 2026-11-02] 模型失败被 `handle_error` 吞进
        # `state.error`、以 ``_err(5xx)`` **正常返回**——不抛异常 ⇒ 上面的
        # except 永远抓不到它。返回体的 status_code 才是结局：5xx ⇒ error
        # 且按失败回合放执行闸（work_027 实证：card_021 上下文超限重试耗
        # 尽，error 事件已落，turn_end 却报 outcome="ok"——失败回合在事实
        # 层被记成成功，评审/harness 拿假账点火又开了一席）。
        if getattr(result, "status_code", 200) >= 500:
            outcome = "error"
            failed = True
    finally:
        # [5715 · 性能] 回合结束**必落盘**缓冲里的思考：思考是按轮累积、到轮界
        # 才合并落一条的；万一这一轮**没走到任何轮界事件**（异常/中断/直退），
        # 缓冲里的思考会**随回合一起丢掉**（刷新后看不到这段思考）。
        # ⇒ 收口时无条件 flush 一次（空缓冲是 no-op）。
        event_stream.flush_pending_reasoning(work_id, sid)
        # [运行态单一真相源 2026-10-21] 回合终止的**权威帧**：成功 / 异常 / 取消
        # 三条路径都必然发一次。前端运行态据此收口——此前只认 done/error，而它们由
        # compose_delivery / handle_error 发，若链路在两者之前抛（context 组装、
        # 交付拼接等），就一个终止信号都没有 ⇒ 前端永远停在「运行中」，只能刷新。
        # 位置必须在 notify_idle **之前**：idle 会起下一轮，下一轮的 run_start 必须
        # 晚于本帧到达前端，否则前端可能先起后收（顺序反了）。
        try:
            # [harness 第 1 步 2026-10-28] 补 rounds/model_calls 两个零件。
            # 改前 turn_end 只有 outcome ⇒ **异常回合没有 done 事件**，而轮次数
            # 只记在 done 上 ⇒ 出错/被停的那一轮"跑了几轮"永久丢失。
            # 现在从出参槽里取（异常/取消路径同样有值），条件面才问得出
            # 「这轮是不是跑了很多轮才出错」。
            _st = _stats.get("state")
            event_stream.emit(work_id, sid, "turn_end", {
                "outcome": outcome,
                "rounds": int(getattr(_st, "rounds", 0) or 0),
                "model_calls": int(getattr(_st, "model_calls", 0) or 0),
            })
        except Exception as exc:  # noqa: BLE001 帧发不出去不影响回合返回
            logger.warning("[flow] turn_end 帧发送失败 card=%s: %s", card_id, exc)
        # [评审活性 · ask 消费 2026-11-01] 若这卡是某评审批次的正卡且还挂着
        # 未了 ask，回合结束这个事实要报给**评审卡**——否则它停在
        # awaiting_*：正卡干了别的没调 promote_draft/submit_revision 时，
        # 没有任何评审事件会自己来点火（work_027 实测 card_074 定稿指令
        # 落地、回合 6 轮正常收尾没调 promote_draft，批次就此停尸）。
        # outcome 如实带过去（含 error/aborted）——事实全量交，「失败不是
        # done」由策略的 where 挑，不在代码里归并（work_027 实证：outcome=ok
        # 的假账曾把失败回合当 done 点着评审场）。
        try:
            from . import review_runner as _rr
            await _rr.report_target_turn_end(work_id, card_id, outcome)
        except Exception:  # noqa: BLE001 上报失败不阻断回合收口
            pass
        # [A8 清扫位] 回合内未被步边界消费的残留停止置位（典型：无工具轮，
        # 调用返回后直接交付）——收口清扫，防误伤下一回合（T124）。
        control.discard_stop(work_id, sid)
        # [5715] 插话残留清扫（对齐 control.discard_stop 的纪律）：回合窗口外
        # 的插话一律作废——不能留给下一回合，否则那句话会凭空出现在下一轮。
        # 残留件先收着：applied 却没被模型看见的话不算送达，摘牌后下面补投。
        _steer_remains = steer.take_steer_entries(work_id, card_id)
        session_facade.turn_release(work_id, sid, turn_owner)
        # [立刻停止 2026-10-21] 解登记本轮协程（传 task 只解自己，防误删后续回合）
        control.unbind_turn_task(work_id, sid, _turn_task)
        event_stream.reset_stream_context(_stream_ctx_token)
        if failed:
            serial_gate.release(work_id, sid)
        # [goal 域 2026-10-20 · 照抄 dsh] **idle 事件**：成功/异常/取消三条路径
        # 都报一次。这就是「自动模式会不断唤醒」的落点——不再依赖回合尾部的
        # 顺序调用（原版 ctx.on('agent/status', idle)）。
        try:
            goal_driver.notify_idle(work_id, card_id, outcome, source=turn_source)
            goal_driver.notify_parent_idle(work_id, card_id)
            reason = {"error": "派工执行回合失败", "aborted": "派工执行回合已停止"}.get(outcome)
            if not failed and isinstance(result, dict):
                reason = {
                    "human_stop": "派工执行回合已停止",
                    "policy_stop": "派工执行回合已暂停，待人处理",
                }.get(result.get("end_reason"), reason)
            if reason and sid == card_id:
                from ..goal import wait_store

                parent = await wait_store.record_child_stall(
                    work_id, card_id, turn_source, reason,
                    outcome="failed" if outcome == "error" else "stalled")
                if parent:
                    goal_driver.request_drive(work_id, parent)
        except Exception as exc:  # noqa: BLE001 驱动异常不影响回合返回
            logger.warning("[goal] idle 通知失败 card=%s: %s", card_id, exc)
        goal_authority.reset_turn_source(source_token)
        # [排队语义 2026-10-23 · 用户令] **摘牌之后**再捞队列：
        #   「所有消息排队等这一轮跑完，再下一个回合一起进」。
        # 改前是回合内部自己起下一回合（互斥体还没摘 ⇒ 必然 409，实测一天 82 次
        # mutex_reject / 12 张卡，消息就此搁死）。现在统一在这里接续：
        #   · deliver_now 自带判据：无 pending 不动、有人占着就等、多条一起进一轮；
        #   · 只在**本轮成功收口**时接续——回合失败时自动续跑会变成失败打转，
        #     队列留着，等下一次真实触发（人发消息 / 卡间消息 / 目标续轮）。
        if outcome == "ok":
            # [差事回执兜底 2026-11-06] 差事卡（qa_card/pm_card）本轮正常
            # 收口但差事还挂着 ⇒ 模型把结论写在回合回复里、没调 report——
            # wb 执行体路径有机械回执（bridge._finish_deploy_card），
            # 系统模型路径同权：本轮回复文本作 msg_report 发派遣方。
            # 只判读卡型+查差事账，非差事卡零开销（一次 meta 读）。
            try:
                _dm = (await card_store.read_card(work_id, card_id)).get("meta") or {}
                if str(_dm.get("card_type") or "") in card_tools.DEPLOY_CARD_TYPES:
                    _dst = _stats.get("state")
                    # 回执载荷＝本会话块的那份（clean_text：分析段＋末轮回执
                    # 拼接全文、剥协议块）；读不到退末轮原文。QA 的逐条结论
                    # 常写在带工具轮的分析里，只取末轮会把收据发薄。
                    _dtext = str(getattr(_dst, "clean_text", "") or
                                 getattr(_dst, "final_only", "") or "")
                    await card_tools.deploy_unreported_fallback(
                        work_id, card_id, _dtext, meta=_dm)
            except Exception as exc:  # noqa: BLE001 兜底失败不阻断本回合
                logger.warning("[deploy] 收口兜底回执失败 card=%s: %s",
                               card_id, exc)
            try:
                _picked = await message_runner.deliver_now(work_id, card_id)
                if _picked:
                    logger.info("[排队] 摘牌后接续队列 card=%s（消息已在下一回合一起进）",
                                card_id)
            except Exception as exc:  # noqa: BLE001 接续失败不影响本回合返回
                logger.warning("[排队] 摘牌后接续队列失败 card=%s: %s", card_id, exc)
            # [5715 · 补投 2026-11-08] 插话残留：在「模型已收口」判定之后、
            # discard_steer 之前到达的插话是 applied=True 却从没进过模型上下文
            # 的话——静默丢＝吞消息。摘牌后补投：若上面队列接续起了轮，这里
            # deliver_now 走忙分支把残留插话插进那一轮；没起轮就自起一轮，
            # 插话原文（含 〔用户插话〕/〔卡间消息〕 标）作 prompt 直接进。
            if _steer_remains:
                try:
                    plain = [entry for entry in _steer_remains
                             if not entry.review_source]
                    _report_targets = sorted({
                        target for entry in plain for target in entry.report_targets
                    })
                    _rt = bool(plain) and await message_runner.deliver_now(
                        work_id, card_id, text="\n\n".join(entry.text for entry in plain),
                        source={"kind": "steer_remains", "report_targets": _report_targets})
                    for entry in _steer_remains:
                        if entry.review_source:
                            delivered = await message_runner.deliver_now(
                                work_id, card_id, text=entry.text,
                                steer_text=entry.text.removeprefix("系统消息："),
                                source=entry.review_source)
                            _rt = _rt or delivered
                    if _rt:
                        logger.info("[steer] 残留插话补投 card=%s 条数=%d",
                                    card_id, len(_steer_remains))
                except Exception as exc:  # noqa: BLE001 补投失败不影响本回合返回
                    logger.warning("[steer] 残留插话补投失败 card=%s: %s",
                                   card_id, exc)
        # [2026-10-25 · 用户裁定「worker 不能自动归档,应可续派任务延续」]
        # 自动归档撤除:完工 worker 保持活卡形态(上下文连续,天然可续派)。
        # 折叠只走显式通道:silence_card(silence)由上级决定。
    # ---- [自动模式 2026-10-17 · 回灌 5700 块0.3 · 红线 5] 驱动检查排在
    # **互斥体释放之后** ----
    # 结构＝「取结果 → finally 释放 → 后置 → 返回」（编排语义逐字不变：返回同一个
    # result）。顺序不可调换：互斥体未释放就起下一轮 ⇒ turn_try_acquire 直接 409，
    # 驱动器空转。
    # 执行锁：本卡还要继续跑目标 ⇒ **保留**（「一张卡的整个目标生命周期」持有，
    # 满足 U6/U8「一张子卡跑完再下一张」）；否则释放，让排队者前进。
    try:
        keep = auto_driver.will_continue(work_id, card_id)
    except Exception as exc:  # noqa: BLE001 判据异常不得吃掉回合结果
        logger.warning("[auto] 回合末执行锁判定异常 work=%s card=%s: %s",
                       work_id, card_id, exc)
        keep = False
    if not keep:
        serial_gate.release(work_id, sid)
    # [worker 完工未报兜底 2026-11-10 · 用户令「执行卡做完不汇报太严重」]
    # 闸「这卡真安静下来了」才补：will_continue 判否（不续跑）＋本轮没起
    # 接续回合（队列/残留插话接管了它——下一回合自带收口评估）；
    # outcome 不设限——被停/中止正是主漏报形态（完工即被杀 636/637 实证）。
    try:
        _wst = _stats.get("state")
        _continued = bool(locals().get("_picked")) or bool(locals().get("_rt"))
        if _wst is not None and not keep and not _continued:
            await card_tools.worker_unreported_fallback(
                work_id, card_id, _wst)
    except Exception as exc:  # noqa: BLE001 兜底失败不阻断本回合返回
        logger.warning("[worker] 收口兜底回执失败 card=%s: %s", card_id, exc)
    # [goal 域 2026-10-20] 旧 `auto_driver.after_turn` 的续轮职责已整体移交
    # `src/goal/driver.py`（idle 事件驱动，见上方 finally）；父卡唤醒改由
    # `notify_parent_idle` 承担。此处不再调 after_turn——两套并存会双起点火。
    # [角色机制 5710] 回合收口同步给关注它的角色卡（离树观察者）。
    # 排在互斥体释放之后、与 auto 驱动同级：同步失败/角色卡起不来绝不
    # 影响本回合返回；角色卡自己的回合不再触发（after_turn 内部跳过 role）。
    try:
        await role_room.after_turn(work_id, card_id, result)
    except Exception as exc:  # noqa: BLE001 角色同步异常不影响本回合返回
        logger.error("[role] 回合收口同步异常 work=%s card=%s: %s",
                     work_id, card_id, exc)
    # POST 结算后前端会读 timeline，等待本会话已排队的事件。
    await event_log.drain(work_id, sid)
    return result


async def _run_message_inner(work_id: str, card_id: str, content: str,
                             client_pair_id: Optional[str] = None,
                             append_user: bool = True,
                             op: str = "",
                             source: Optional[dict[str, Any]] = None,
                             source_kind: str = "",
                             stats: Optional[dict[str, Any]] = None,
                             act_as: str = "",
                             act_meta: Optional[dict[str, Any]] = None,
                             ctx_card: str = "",
                             tool_allow: Optional[set] = None,
                             profile: str = "",
                             prior_extra: Optional[list] = None,
                             session_id: str = "",
                             persona: str = "",
                             task_binding: Optional[dict[str, Any]] = None) -> Any:
    """_run_message 的实际链路体（外层只负责逐字流 contextvar 的设/还原）。

    [T-0009 拆分] 本函数**只做三件事**：① 装配（读卡/pair 去重/上下文）
    → ② 循环步进（step/state）→ ③ 落盘与返回。六段编排细节已迁至
    `message_runner`（RunState ＋ step ＋ check_control 中止缝）。
    **编排语义逐字不变**——判据＝tests/_golden/ 三剧本金样本逐字节回放一致。

    ``stats``：调用方给的**出参槽**（[harness 第 1 步 2026-10-28]）。本轮一建好
    RunState 就挂进去，外层 `finally` 里发 `turn_end` 时据此补 rounds/model_calls。
    为什么不用返回值：异常/取消路径根本没有返回值，而 turn_end 三条路径都要发。
    """
    # 段① 读卡 ＋ pair_id 去重追加（详见旧 L524-564，逻辑逐字迁移）
    state = message_runner.RunState(work_id=work_id, card_id=card_id, content=content)
    state.turn_start_ts = time.time()
    if stats is not None:
        stats["state"] = state
    # [更新现状按钮改造 2026-10-16] 本轮操作标记：op 回合触发专用注入与专用工具，
    # 缺省空串 ⇒ 普通回合逐字不变。
    state.op = op
    # [场/席位回合 2026-10-31 · venue] 三向锚点：执行锚＝card_id（锁/事件/会话/停止），
    # 身份锚＝act_as（145区/工具面/模型/工具调用者/回复块 from），上下文锚＝ctx_card
    # （bundle/历史/记忆）。全缺省 ⇒ 普通回合行为逐字不变。
    state.act_as = str(act_as or "")
    state.act_meta = act_meta
    state.ctx_card = str(ctx_card or "")
    state.tool_allow = tool_allow
    state.profile = str(profile or "")
    state.prior_extra = list(prior_extra or [])
    state.source = source
    # [调用来源与真实回执 2026-11-19] 来源标记进 state——绑定动作回执闸
    # 判「指令唤醒的回合」用它（direct 落信唤醒 ≠ 普通插话）。
    state.source_kind = str(source_kind or "")
    # [席位会话 2026-11-18 · 一卡多会话] 会话锚＋人格锚：session_id 决定
    # 会话文件/历史/事件流/锁的寻址（空＝主会话＝card_id）；persona 只借
    # 职能身份（145区＋回复 from），工具面/模型层仍归本卡。
    state.session_id = str(session_id or "")
    state.persona = str(persona or "")
    # [批二·按任务缩量 2026-11-20] **本轮可信任务绑定**（显式）：知道任务的人
    # 给的（差事投递／目标驱动／回合入口）。没有它 ⇒ 范围判不出来 ⇒ 完整材料。
    state.task_binding = dict(task_binding) if task_binding else None
    # 本会话键（与 _run_message 外层的 sid 同口径）——历史读/会话写/事件
    # 流/进度点全部按它寻址。
    sid = state.session_id or card_id

    # a. 确认卡片存在
    try:
        await card_store.read_card(work_id, card_id)
    except CardNotFoundError:
        return _err(404, f"卡片不存在: {card_id}")
    except CardLockedError:
        return _err(423, "卡片被占用，请稍后重试")

    # [goal 域 2026-10-20 · 照抄 dsh pre-step] 续轮回合进入模型**之前**再校验一次
    # 预留是否仍然有效（goal id / revision / round 未变、未 stale、未 cancelled）。
    # 失效 ⇒ 本轮直接拒（不调模型、不落 user 消息），并把预留丢掉让驱动重排。
    if source and source.get("kind") == "goal":
        from ..goal import driver as _goal_driver
        from ..goal import wait_store
        _ok_res, _why = _goal_driver.validate_reservation(work_id, card_id, source)
        if _ok_res and wait_store.enabled(work_id):
            from ..goal.service import get_service
            current = await get_service().get(work_id, card_id)
            if (current is None or current.id != source.get("goalId")
                    or current.revision != source.get("revision")
                    or current.phase != "active" or current.activation != "armed"
                    or not _goal_driver._auto_enabled(work_id, card_id)
                    or control.is_halted(work_id, card_id) is not None):
                _ok_res, _why = False, "目标、模式或停止状态已变化"
        if not _ok_res:
            _goal_driver.drop_attempt(work_id, card_id)
            logger.warning("[goal] 续轮预留失效，拒绝本轮 card=%s reason=%s", card_id, _why)
            event_stream.emit(work_id, card_id, "goal_round_rejected",
                              {"round": source.get("round"), "reason": _why})
            _goal_driver.request_drive(work_id, card_id)
            return _err(409, f"续轮预留失效（{_why}），本轮不执行")

    # a0. [T10-1-1] 读取历史之前生成本次请求标识（UUID4 十六进制串），打点含标识与卡号
    pair_id = uuid.uuid4().hex
    state.pair_id = pair_id
    logger.info("[T10] 生成请求标识 pair_id=%s card=%s", pair_id, card_id)

    # ============================================================
    # [通信收拢 2026-10-28 · 用户裁定「inbox 直接取消了，没有意义」]
    #
    # 改前这里会 `take_pending` 把收件箱水位之后的消息拼进本轮 user_prompt
    # （2026-10-26 的「起回合带新消息」）。收件箱取消后这段没有来源了：
    # 卡间消息的唯一可见面是**发送侧落的会话块**（actor=card:<发信卡>，
    # 投影成 role=user 进历史），历史区本来就会带它——不需要第二条注入路径。
    # 两条路径并存的害处是同一件事出现两次（且前缀会把消息冒充成用户说的话）。
    # ============================================================
    _msg_prefix = ""

    # b. 先取历史（此时不含本条）
    prepare_started = time.perf_counter()
    # [2026-10-27 · 用户令「我要的结果是上下文读 sqlite，否则一定是混乱的源头」
    #  + 「凝练之后，读取的历史上下文，要只读未凝练的部分」]
    # 读**原文库**。已凝块不进历史区由**投影层**承担（project_history_messages 按
    # history_mark 切片——历史的凝练水位切片只有一个 owner）。
    # [2026-10-31 · 修双重切片] 改前这里先按 mark 切一次（read_blocks(from_seq=mark)），
    # 投影层又按同一 mark 切一次 ⇒ mark>0 后历史区恒空（同一把尺用了两遍）。
    # 现在读全量、切片只归投影一层。
    from ..storage import origin_store as _origin
    from ..storage import context_board as _cb
    # [席位会话] 历史按**会话锚**取——附加会话的历史就是它自己的 session
    # 文件（空起步），不读主会话的上下文；venue 席位仍走 ctx_card。
    _ctx_card = state.ctx_card or card_id
    _hist_card = state.session_id or _ctx_card
    if _cb.enabled():
        # [缓存板 2026-11-12] 历史视图归板（写时维护）；这里的 prior 只服务
        # pair_id 判重等尾部扫描——重发必在近窗，读末尾 400 块即够，
        # 不再把全量原文扛进回合。
        prior = await asyncio.to_thread(_origin.read_recent_blocks, work_id, _hist_card, 400)
    else:
        # [venue] 历史按**上下文锚**取（评审席拿的是被评子卡的历史），追加块排在其后。
        prior = await asyncio.to_thread(_origin.read_blocks, work_id, _hist_card, 0)
    if state.prior_extra:
        prior = list(prior) + list(state.prior_extra)
    state.prior = prior
    history_ready = time.perf_counter()

    # c. 追加用户消息
    # [T10-3-3] 后端二次判定（最终仲裁，3-5）：请求携带的 pair_id 已存在且其后无回复条
    # → 复用而不追加。判定口径只有这一条，不含「时间接近」类模糊条件（3-4）；
    # 前端漏判时后端拦住。
    # 〔代拍 R-048〕4.3 后端二次判定（改 routes.py:346）——此条由诸葛代拍，用户可事后推翻；
    # 依据＝用户 18:58 授权＋ 17:54 立的边界 ＋ 本改动只加判据、不删任何既有行为。
    # 此标注须原样保留，不得抹去（红线 10）。
    reuse_client_pair = False
    if client_pair_id:
        # [消息底座能力对齐 · 件5] 事件流有判据时**以事件流为准**：被 revoke 的
        # 旧回复不算回复 ⇒ 重发可复用原 pair_id 而不重复追加提问块。事件流无
        # 判据（存量卡未迁移／无事件文件）→ 回落既有会话块口径，逐字不变。
        ev_verdict = await asyncio.to_thread(_has_valid_reply, work_id, sid, client_pair_id)
        if ev_verdict is None:
            def _pair_scan(scan_list: list) -> bool:
                """倒扫 pair_id 命中+其后无回复 ⇒ True（复用口径逐字不变）。"""
                for idx in range(len(scan_list) - 1, -1, -1):
                    if scan_list[idx].get("pair_id") == client_pair_id:
                        # [工具结果落会话 2026-10-17] 「已有回复」判据＝**不带 tool_calls
                        # 的 assistant 块**（真正的回复块）。工具调用块（actor=assistant
                        # 但带 tool_calls）不是回复——否则一次中断在工具轮的回合会被误判
                        # 「已回复」而不复用 pair_id，导致用户条重复落盘。
                        return not any(
                            m.get("role") == "assistant" and not m.get("tool_calls")
                            for m in scan_list[idx + 1:]
                        )
                return False
            reuse_client_pair = _pair_scan(prior)
            if not reuse_client_pair and _cb.enabled():
                # [缓存板 2026-11-12] 板模式下 prior 只有近 400 块——旧 pair
                # 重发（罕见）会漏判 ⇒ 全量补扫一次兜底，判据不变。
                _full = await asyncio.to_thread(_origin.read_blocks, work_id, _hist_card, 0)
                if state.prior_extra:
                    _full = list(_full) + list(state.prior_extra)
                if len(_full) > len(prior):
                    prior = _full
                    state.prior = prior
                    reuse_client_pair = _pair_scan(prior)
        else:
            reuse_client_pair = not ev_verdict
    dedupe_ready = time.perf_counter()
    if reuse_client_pair:
        pair_id = client_pair_id
        state.pair_id = pair_id
        logger.info("[T10] 重发复用 pair_id=%s card=%s（用户条不重复落盘）", pair_id, card_id)
    else:
        # [A6b/T024] 写切换：门面追加（seq/turn/pair 写时分配；user 块不闭合轮）
        # [迭代四 K3] append_user=False（卡间调起）时不落 user 块——激励文绝不
        # 进收件方档案（卡间册 §4.4.4「本方案唯一改既有函数签名处」；默认 True
        # ⇒ 既有调用方行为逐字不变）。重发分支（上方 pair 复用）本就不落盘。
        if append_user:
            _block: dict[str, Any] = {"role": "user", "content": content, "pair_id": pair_id}
            if source and source.get("kind") == "goal":
                # 续轮消息：带 GoalMessageSource，这是 roundsStarted 的唯一推进口
                _block["source"] = dict(source)
            await session_facade.append(work_id, sid, _block)
            logger.info(
                "[T10] 发信准备 work=%s session=%s pair_id=%s history_ms=%.1f dedupe_ms=%.1f append_ms=%.1f",
                work_id, sid, pair_id, (history_ready - prepare_started) * 1000,
                (dedupe_ready - history_ready) * 1000, (time.perf_counter() - dedupe_ready) * 1000,
            )
            if source and source.get("kind") == "goal":
                from ..goal import driver as _goal_driver
                from ..goal.service import get_service as _goal_service
                _goal_driver.mark_admitted(work_id, card_id, source)
                # roundsStarted 在这一刻推进（fold），投影要同步刷新（见该方法说明）
                await _goal_service().refresh_projection(work_id, card_id)
            logger.info("[T10] 用户消息落盘 pair_id=%s card=%s", pair_id, card_id)

    # [信息流 Task3] run_start：清该卡 journal 重放（A45）＋过程卡秒现（V1）。
    # 位置＝落盘之后、装配之前——先清后写，context 埋点才能留在 journal 里。
    event_stream.emit(work_id, sid, "run_start",
                      {"pair_id": pair_id, "chars": len(content),
                       # [2026-10-26 · 记录补全] 这一轮**是谁叫醒的**：
                       # {"kind":"user"|"card_msg"|"goal"|"wake", "from": 卡号}
                       # 改前只有 pair_id/chars ⇒ 判据无法区分「父卡派活起的轮」
                       # 与「用户随口问一句起的轮」。
                       "source": dict(source or {})})

    # 段②③前半：上下文组装＋工具列＋轮槽
    # [事件循环冻结 2026-11-25] build_context 是同步函数（内部 build_context_bundle
    # 走 read_sync/write_sync 直跑 SQLite）——原来就在本协程里跑，一次装配
    # 实测 memory_load 9.8s + build_ctx_render 8.2s（observe 打点），期间整个
    # runner 进程对所有请求失声 ⇒ web 扇入 30s 超时 ⇒ 页面断联。
    # 移入线程：context_assembler 零 asyncio；emit 已用 call_soon_threadsafe 跨 loop。
    from . import turn_io
    progress.set_stage(work_id, sid, "assembling", "等待并装配上下文")
    await turn_io.context(state, "context_io:first", message_runner.build_context, state)

    # [思维链真实落地 2026-10-11] 判断归模型（C1）：判断协议随 BASE_PROMPT
    # 进 system 区（prompts.py），模型首轮带全量工具自主判断——直答（空手
    # 正文即答复）或调 create_plan 拆解上板。代码层零判定、零机械预检。
    state.user_prompt = _msg_prefix + content

    # 段③ 工具循环：**单步推进**（每轮一个显式状态点）
    # [无闸改造 2026-10-02] 工具循环不设轮次封顶：模型停止调用工具即自然结束
    try:
        progress.set_stage(work_id, sid, "started", "已提交")
        while True:
            outcome = await message_runner.step(state)
            # [runner/Harness 共用一次补救决定 2026-11-20 · B2返修]
            # 本跳检测到的伪调用事实延到收口点发：续跳/补救已裁定 ⇒
            # handled=runner 进事件，策略 pseudo_call_reinvoke 见此标记
            # 不再二次唤醒；裸事实（回合未接管就交付）仍发，走重调起兜底。
            _hup = getattr(state, "hop_unparsed", None)
            if _hup:
                state.hop_unparsed = None
                if (outcome.kind in ("continue", "seats")
                        or getattr(state, "remediation_adjudicated", False)):
                    _hup["handled"] = "runner"
                event_stream.emit(work_id, sid, "pseudo_call_unparsed", _hup)
            # [B3 请求对账 2026-11-20 · 返修] step 内建好的请求级载荷在此
            # 补齐执行侧事实后发——派发数在**调用执行器前**记账
            # （executor_attempts），完成（completed）与成功（succeeded）
            # 另计：派发后异常/取消时 attempts > completed 的差值是实证。
            _acc = getattr(state, "hop_accounting", None)
            if _acc:
                state.hop_accounting = None
                _round = int(_acc.get("round") or 0)
                _evs = [e for e in (state.tool_events or [])
                        if int(e.get("round") or 0) == _round]
                _acc["executor_attempts"] = int(
                    getattr(state, "hop_dispatch_attempts", 0) or 0)
                _acc["completed"] = len(_evs)
                _acc["succeeded"] = sum(1 for e in _evs
                                        if e.get("ok") is True)
                _acc["executed_tools"] = [str(e.get("tool") or "")
                                          for e in _evs]
                _acc["status_reads"] = [e["status_read"] for e in _evs if e.get("status_read")]
                event_stream.emit(work_id, sid, "hop_accounting", _acc)
                tool_receipt.ledger({"kind": "request_accounting",
                                     "work_id": work_id, "card_id": card_id,
                                     **_acc})
            if outcome.kind == "seats":
                outcome = await message_runner.run_seats(state)
            if outcome.kind != "continue":
                break
    except (Exception, asyncio.CancelledError) as exc:
        _hup = getattr(state, "hop_unparsed", None)
        if _hup:
            state.hop_unparsed = None
            event_stream.emit(work_id, sid, "pseudo_call_unparsed", _hup)
        # [B3 请求对账返修] step 中途异常也把已建对账载荷发出去——
        # executor_attempts > completed 的差值正是「派发后异常」的实证，
        # 吞掉它等于把事故抹平。
        _acc = getattr(state, "hop_accounting", None)
        if _acc:
            state.hop_accounting = None
            _acc["executor_attempts"] = int(
                getattr(state, "hop_dispatch_attempts", 0) or 0)
            _acc["completed"] = sum(
                1 for e in (state.tool_events or [])
                if int(e.get("round") or 0) == int(_acc.get("round") or 0))
            _acc["succeeded"] = sum(
                1 for e in (state.tool_events or [])
                if int(e.get("round") or 0) == int(_acc.get("round") or 0)
                and e.get("ok") is True)
            _acc["executed_tools"] = [
                str(e.get("tool") or "") for e in (state.tool_events or [])
                if int(e.get("round") or 0) == int(_acc.get("round") or 0)]
            _acc["aborted"] = True
            event_stream.emit(work_id, sid, "hop_accounting", _acc)
            tool_receipt.ledger({"kind": "request_accounting",
                                 "work_id": work_id, "card_id": card_id,
                                 **_acc})
        if isinstance(exc, asyncio.CancelledError):
            raise
        if isinstance(exc, card_tools.MaterialStale):
            # [批三返修③] 材料在发送边界过期是**控制裁定**，不是模型错误——
            # 不吞进 handle_error 记 502，透传给评审回合按过期路径收口。
            raise
        partial = getattr(exc, "partial_content", None)
        await message_runner.save_interrupted_reply(state, partial)
        message_runner.handle_error(state, exc)

    # 段④ prompt 日志（无论成败）
    message_runner.write_logs(state)

    if state.error is not None:
        return _err(502, f"模型调用失败: {state.error}")

    # 段⑤ T14 拼接交付（落位在日志写之后、parse_proposals 之前）
    delivered = message_runner.compose_delivery(state)
    state.final_reply = delivered

    # 段⑥ 建卡 · 工具通道 ＋ 文本通道并存，跨通道去重
    await message_runner.create_cards(state, delivered)

    # [迭代四 K3] 卡间来信调起（A11 两行之间，卡间册 §4.4.3）：A 的回合收口时
    # 对本回合记下的全部 pending target 异步起 B 的回合（非阻塞；激励文走
    # append_user=False 不落档；B 忙 409 → 信已在档案、下轮收口补齐）。
    await message_runner.schedule_card_message_triggers(state)

    # 段⑧ assistant 落盘＋回合末凝练触发＋done 埋点＋返回
    return await message_runner.finish(state)
