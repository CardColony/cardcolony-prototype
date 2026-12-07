/* stream.js - [会话渲染单源化 2026-10-15] 单一事件流 → 装配器 → 节点快照 → 快照渲染。
 *            [对话流照抄 dsh 2026-10-16] 渲染层改为**按节点增量装配**（dsh A1/A2）。
 *
 *   用户裁定（任务书《会话渲染单源化》C1–C6 ＋《对话流照抄 dsh》T1/T2/T3/T4）：
 *     C1 单源单通道：timeline（落盘事件流）是**唯一**渲染数据源；/session 的
 *        消息渲染通道（workspace.renderChat）已退役，本文件不读它。
 *     C2 位置由数据自带：节点位置＝(分组键, 到达序)，渲染**只读快照**。
 *        旧缝合族的游标计数、插入锚点、思考归位回扫、消息跳过表、组封存
 *        五件套已**整体删除**（不是注释掉）；本文件不再有任何一处读 DOM
 *        现状做位置推算（红线6 的 grep 判据＝0）。
 *     C4 缝合族删净，不是注释掉。
 *     C5 未知事件类型不丢：落 sys 兜底行「未识别事件」。
 *     C6 过程折叠：组容器带收起/展开开关（默认展开，理由见 paintToggle）。
 *     T2 增量装配：每个节点带稳定 key ＋ 内容版本 rev；渲染层维护
 *        「组键 → 组视图 → 节点键 → 已渲染元素」，只重建 rev 变了的节点，
 *        既有元素**原地复用**。结构未变时快照返回同一引用，视图层零重排。
 *        **不存在「收到新东西就整列重建」的路径**——实时帧只 upsert 它自己那一组。
 *
 *   ── 数据流（刷新与实时同一条）──
 *     刷新/换卡：GET /timeline → assembler.rebuild(items) → snapshot() → renderSnapshot
 *     实时：    /stream 帧 → frameToRecord() → assembler.applyRecord() →
 *               **只 upsert 受影响的那一个轮组**（renderAffected → renderGroup）
 *     结算：    POST 返回（此时事件已全部落盘）→ resync() 走回第一条路
 *     乐观上屏：send() 瞬间 → optimisticUser() → 本地轮（ns="local"）→
 *               真实 run 记录到达时装配器「认领」该轮（改名 run:<id>），
 *               真实 user_message 到达时**原地升级**，不产生双气泡。
 *     /tokens 逐字流**不进装配器**（content_chunk 是过程不是记录）：仍实时写
 *               live 正文气泡；assistant_text 落盘后由快照转正式节点。
 *
 *   ★ 分组键：轮次锚取 run_id（pair_id），缺失回落 round。顶层 round 不是
 *     对话轮次（run_start 置 0、每 round_start 递模型轮次），按它分组会把
 *     每轮的 round=0 前缀全并进同一组。依据与全量核对见
 *     static/esm/assembler.js 文件头与施工回报。
 *
 *   ★ 消息气泡渲染由 workspace 注入（setMessageRenderers）：内容格式化
 *     （md / 卡间信头剥离 / 元信息行）归 workspace，本文件只管**放哪**——
 *     位置是数据的函数，不是 DOM 现状的函数。
 *
 *   SSE 失败回调 onFail → 由 workspace.js 回退 createWaitingBubble 轮询（降级兜底）。
 *   事件纯展示层：只读渲染，不写存储、不影响 POST。 */
import { API } from "./esm/api.js?v=57";
import { escapeHtml as esc } from "./esm/util.js?v=30";
/* [边出边渲染 2026-10-14 · 用户令 ⑧] 流式期间也要渲染 md */
import { renderMarkdown } from "./esm/md.js?v=31";
import { createAssembler } from "./esm/assembler.js?v=43";
import { createChatView } from "./esm/flow/chat-view.js?v=9";
import { createMessageItem } from "./esm/flow/message-item.js?v=1";
// [5715 · 性能] 思考块的增量渲染（直播路径 O(N²) → O(N)）
import { createThinkRenderer, createTextUpdater, rebuildReasoningText } from "./esm/flow/think-stream.js?v=1";
// [5715 · 性能] 同一节点的重渲染最小间隔（正文流 O(N²) ⇒ 节流）
import { createRenderGate } from "./esm/flow/render-gate.js?v=1";
import { createCopyButton, createResendButton } from "./esm/flow/message-actions.js?v=1";

/* [详情 64 上限补齐 · 任务二] 详情回取按 60/批并发合流（可单测的纯函数）：
   getEvent(chunk) → Promise<{items, revoked}>；部分批失败 ⇒ 该批 seq 入
   ``failed`` 由调用方留 brief 标记供单独重试；全灭 ⇒ 按原语义拒绝。 */
export async function fetchTimelineBatched(getEvent, seqs) {
  const list = [];
  for (const s of seqs || []) {
    const n = Number(s);
    if (Number.isFinite(n) && list.indexOf(n) < 0) list.push(n);
  }
  if (!list.length) return { items: [], revoked: [] };
  if (list.length <= 64) return getEvent(list);
  const chunks = [];
  for (let i = 0; i < list.length; i += 60) chunks.push(list.slice(i, i + 60));
  const items = [], revoked = [], failed = [];
  await Promise.all(chunks.map((c) =>
    Promise.resolve(getEvent(c)).then((r) => {
      for (const it of (r && r.items) || []) items.push(it);
      for (const rv of (r && r.revoked) || []) revoked.push(rv);
    }).catch(() => { for (const s of c) failed.push(s); })
  ));
  if (!items.length && !revoked.length && failed.length === list.length) {
    const err = new Error("timeline/event: all batches failed");
    err.failed = failed;
    throw err;
  }
  return { items, revoked, failed };
}

/* [画板四机制 T1 2026-10-16] 会话表：一块画板＝**一张卡**＋它的全部状态。
   键 `${wid}/${cid}`；字段即原 `current` 单例的原样搬运（asm/view/liveSlot/
   settled/lastSeq…）＋ 画板容器 `board` ＋ 滚动位置 `scrollTop`。
   只有 activeKey 指向的会话，其画板（.msgs）挂在 #chatArea；其余会话的画板是
   **游离节点**（不在文档流）——切走的卡后台照写自己那份，结构上不可能写进
   当前卡（治 P4 串卡）。原单例 `let current` 随之退役（不再有「全局唯一画板」）。 */
const sessions = new Map();      // key → session
let activeKey = null;            // 当前在看的会话键（null＝还没激活任何会话）

function skey(wid, cid) { return wid + "/" + cid; }

/* [画板四机制 T2/T3 2026-10-16] 画板可调参数（`window.__FLOW_BOARD__` 可覆盖；生产不设＝默认）。
   pageNodes     —— 分页：每页**节点数**（[对话流照抄 dsh v3] 扁平节点表后单位由「轮」改「节点」）。
   residentMax   —— T3 常驻硬上限：同时留内存的画板数（LRU 超出即丢最旧）。
   idleReleaseMs —— T3 静默超时：多久没用就释放。**0 ＝关闭时间释放**（只按内存封顶走）。
   sweepMs       —— T3 释放扫描周期。 */
const BOARD_CFG = Object.assign(
  /* [切卡即时 2026-10-21] 常驻上限 8 → 40：原来切过 8 张卡后最早的被 LRU 扔掉，
     切回去又变成「首次加载」——用户看到的就是「明明有内存却不用」。
     一张卡的画板是现成 DOM（约 120 节点），40 张的内存代价可接受。
     pageNodes 120 → 60：首次打开要渲染的节点减半（往上翻再补）。
     [2026-10-24] 40 → **120**：时间闸关掉后，LRU 是**唯一**剩下的释放理由，
     它不能再制造「切回要重载」。非激活会话不挂 SSE（activate 时统一 stopES），
     常驻 120 张 = 120 块游离 DOM，内存代价可接受；真超了仍会按最旧丢（内存封顶）。 */
  { pageNodes: 60, residentMax: 120,
    /* [治「切回还要重载」· 2026-10-24] 静默超时 **关闭**（10 分钟 → 60 分钟 → 0）。
       为什么彻底关掉时间释放：
       - 用户裁定：内存不缺，**不许**按时间把内存态扔掉。
       - 时间释放换来的收益只是省一点内存，代价却是「切回卡变首次加载」——
         重新拉事件（timeline 一次几百 KB～26MB）＋ 重新装配 ＋ 重渲染 ⇒
         用户体感就是「切页卡死，要刷新」。**省内存的收益远小于卡死的代价。**
       - 改前：10 分钟（切过 8 张卡后最早的还会被 LRU 扔掉——那是 residentMax 8 的老账，
         已在 2026-10-21 提到 40）→ 60 分钟（2026-10-21）→ **0＝关闭（2026-10-24）**。
       - sweepMs 20000 → 60000：既然没有时间闸要执行，扫得勤没有意义；
         扫 LRU 只在会话数变化时才需要，1 分钟一次足够。 */
    idleReleaseMs: 0, sweepMs: 60000,
    /* [对话流分页 2026-10-20] 打开卡片时只拉**最后多少条事件**。
       改前是全量：card_004 有 1746 条事件 ⇒ 装配 1185 个节点，打开要 2.8 秒 CPU。
       400 条约覆盖最近 20~40 轮，往上翻再按需补。 */
    initialEvents: 400,
    /* [运行态单一真相源 2026-10-21] 收口去抖：done/error/turn_end 到达后先等这么久。
       为什么去抖：自动续轮的下一轮 run_start 可能紧跟在上一轮收口之后（毫秒级），
       不去抖的话主键/运行条会「收 → 起」闪一下。窗口内来了 run_start 就取消收口。 */
    settleDebounceMs: 400,
    /* [性能批次二·任务二 · A/B 对照旗标] 两例同码、B 侧注入
       ``__FLOW_BOARD__ = {boundedMount:0, prependIncr:0}`` 即回到改前
       行为（全量挂载＋前插整窗重放）。 */
    boundedMount: 1, prependIncr: 1 },
  (typeof window !== "undefined" && window.__FLOW_BOARD__) || {}
);

  function fmtData(data) {
    try { return JSON.stringify(data, null, 1); } catch (e) { return String(data); }
  }

  function logInfo(msg) {
    try { if (window.console && console.info) console.info(msg); } catch (e) { /* 日志零阻断 */ }
  }

  function clip(s, n) {
    const t = String(s == null ? "" : s);
    return t.length > n ? t.slice(0, n) + "…" : t;
  }

  /** 真实字段名值（逐个 emit 调用点实读，不是照清单编的说明） */
  function fld(k, v) {
    if (v === undefined || v === null || v === "") return "";
    return ' <span class="f">· <span class="k">' + esc(k) + "</span>=" + esc(clip(v, 80)) + "</span>";
  }

  /** 行为类型（Ⅴ：config/behavior_registry.json）→ 中文显示名 */
  function btLabel(type) {
    return String(type) === "think" ? "思考" : "执行";
  }

  /** 卡间消息类型（Ⅰ：config/message_type_registry.json）→ 中文显示名 */
  // [2026-10-26] 补齐新增的卡间消息类型（原来只有 ask/answer/notify，
  // 导致 msg_sync / msg_report / msg_directive / worker_done 显示成原始类型码）
  const CARD_MSG_DISPLAY = { msg_ask: "询问", msg_answer: "应答", msg_notify: "通知",
                             msg_sync: "同步", msg_report: "汇报",
                             msg_directive: "指令", coder_done: "完工回报", worker_done: "完工回报" };

  function chatEl() {
    return document.getElementById("chatArea");
  }

  /* [画板四机制 T1 2026-10-16] 统一内容列＝**本会话自己的**画板容器。
     [对话流照抄 dsh v3] 容器里装的是 flow/chat-view 的视图骨架（滚动口/跟随/
     回底/运行条），本文件只负责「节点键 → 元素」。 */
  function boardOf(st) {
    if (!st) return null;
    if (!st.board) viewOf(st);
    return st.board;
  }

  function msgsEl(st) {
    return boardOf(st);
  }

  /* [对话流照抄 dsh v3 · §三 退役清单] 原 scrollBottom(st)（每帧强制滚到底）
     已删除：滚动跟随改由 flow/chat-view 的 24px 阈值 ＋ 读者滚动台账负责
     （ChatView.tsx:264-299），程序不再无脑抢滚动位置。 */

  /* ==================================================================
     一、纯元素构造器（无状态、不定位、不 append）
     —— 从旧 renderEvent 的 switch 拆出：原来「造行」和「插到哪」是一件事，
        那是归位缝合的根。现在造与放分离，放由快照位置决定。
     ================================================================== */

  /** 一条过程行：事件名徽标 ＋ 说明（含真实字段） ＋ 行尾状态槽。
      cls：ok/fail/err/void/content；detail：点开看的原始载荷。 */
  function makeRow(type, txtHtml, subHtml, detail, cls) {
    const row = document.createElement("div");
    row.className = "step-row" + (cls ? " " + cls : "");
    row.dataset.ev = type;
    row.innerHTML = '<span class="ev">' + esc(type) + "</span>" +
                    '<span class="txt">' + txtHtml + "</span>" +
                    (subHtml ? '<span class="sub">' + subHtml + "</span>" : "");
    if (detail) {
      const det = document.createElement("pre");
      det.className = "step-detail";
      det.textContent = detail;
      row.appendChild(det);
      row.classList.add("has-detail");
      row.onclick = (e) => {
        if (e.target.tagName === "PRE") return;
        det.style.display = det.style.display === "block" ? "none" : "block";
      };
    }
    return row;
  }

  /** 缩进行（层级用 padding 表现，不加容器元素）。 */
  function makeSubRow(type, txtHtml, subHtml, detail, cls, lv) {
    return makeRow(type, txtHtml, subHtml, detail, (cls ? cls + " " : "") + (lv || "lv2"));
  }

  /** 计划步骤清单（plan_created 的真实 steps[] 载荷）。 */
  function makePlanSteps(steps) {
    const wrap = document.createElement("div");
    wrap.className = "psteps";
    wrap.innerHTML = steps.map(s =>
      '<div class="pstep"><span class="bt">' + esc(btLabel(s.type)) + "</span>" +
      "<span>" + esc(s.id) + " · " + esc(clip(s.prompt, 70)) + "</span>" +
      '<span class="f">id=' + esc(s.id) + " criteria=" + esc(clip(s.criteria, 40)) + "</span></div>"
    ).join("");
    return wrap;
  }

  /* ── Think 行（dsh ReasoningRow 规格）──────────────────────────────
     折叠单行＝图标 ＋ 标题「Think」 ＋ 分隔点 ＋ **摘要** ＋ 计时。
     摘要：运行中取**最新一行**（跟着思考走），完成取**第一行**（一眼知主题）。
     点击展开全文（灰斜体，22px 缩进）。
     dsh 依据：ui-conversation ReasoningRow.tsx / ReasoningRow.module.css。 */
  function thinkSummary(text, running) {
    const lines = String(text == null ? "" : text).split("\n").map(s => s.trim()).filter(Boolean);
    if (!lines.length) return "";
    return running ? lines[lines.length - 1] : lines[0];
  }

  /* [5715 · 性能] 思考渲染器的**构造**搬进 esm/flow/think-stream.js：直播时每帧
     思考都会让那一行重渲染，而行里含**累积全文** ⇒ 一次思考 N 帧 ⇒ 写入量 O(N²)
     ⇒ 长思考把主线程打满（页面卡死的一半原因；另一半在落盘侧，已由
     event_stream 的「按轮合并落一条」解决）。
     新件在文本是**前缀扩展**时只追加增量（O(增量)），并保留用户的折叠态。 */
  const _thinkRenderer = createThinkRenderer({ summaryOf: thinkSummary });
  /* [5715 · 性能] 席位并排卡里的思考（``.tk``）同样是逐帧增长的整块文本 ⇒
     同样走增量文本器（否则三席并发时又是一个 O(N²)）。 */
  const _seatText = createTextUpdater();
  /* [5715 · 性能] 同一节点的重渲染最小间隔（正文是 Markdown ⇒ 只能节流不能增量）。 */
  const _renderGate = createRenderGate({ minMs: 100 });

  /** 三席并排卡片（seats 节点：三席各一卡，思考与输出同卡）。 */
  function makeSeats(members, nodeKey) {
    const host = document.createElement("div");
    host.className = "seats";
    for (const key of Object.keys(members)) {
      const m = members[key] || {};
      const card = document.createElement("div");
      card.className = "seat-card";
      card.dataset.seat = key;
      card.innerHTML =
        '<div class="sc-head"><span class="m"></span><span class="st">思考中</span></div>' +
        '<div class="sc-body"><span class="tk"></span></div>' +
        '<div class="sc-foot"><span class="ok"></span><span class="meta"></span></div>';
      card.querySelector(".sc-head .m").textContent = m.model || key;
      // [5715 · 性能] 席位的思考也是**逐帧增长**的整块文本 ⇒ 整块重写同样是 O(N²)
      // ⇒ 走增量文本器（键＝节点键+席位键）。
      _seatText.set((nodeKey || "seats") + "|" + key,
        card.querySelector(".tk"), m.thinking || "");
      const end = m.end;
      if (end) {
        if (end.text) {
          const o = document.createElement("div");
          o.className = "ot";
          o.textContent = end.text;
          card.querySelector(".sc-body").appendChild(o);
        }
        const st = card.querySelector(".sc-head .st");
        st.textContent = (end.ok ? "✓ " : "✗ ") + "已返回";
        if (!end.ok) st.classList.add("fail");
        card.querySelector(".sc-foot .ok").textContent = "ok=" + (end.ok ? "true" : "false");
        card.querySelector(".sc-foot .meta").textContent = end.ok
          ? ((end.latency_ms || 0) / 1000).toFixed(1) + "s · " + (end.chars || 0) + "字"
          : clip(end.error || "失败", 40);
      } else if (m.start) {
        card.querySelector(".sc-head .st").textContent = "思考中";
      }
      host.appendChild(card);
    }
    return host;
  }

  /* ==================================================================
     二、按 kind 的节点渲染器
     ================================================================== */

  /* [消息底座收尾 2026-10-14 · 件2] 老卡环节块降级显示的判定集。
     迁移来的老卡环节块 `data` 只有 `{content, behavior}`，缺 verdict/steps/
     criteria_met/result 等结构化字段——**不解析历史自由文本去补字段**，
     直接降级成一条「历史记录（旧格式）」＋ content 原文。
     活跃事件这四类从不带 content，故「data.content 为非空串」＝老格式。 */
  const LEGACY_CONTENT_TYPES = { judgment: 1, plan_created: 1, step_advanced: 1, synthesize: 1 };

  function legacyRow(node) {
    const d = node.data || {};
    const row = makeRow(node.type,
      "历史记录（旧格式）" + fld("behavior", d.behavior),
      null, d.content, "void");
    const det = row.querySelector(".step-detail");
    if (det) det.style.display = "block";   // 原文默认展开可见（降级＝照示原文）
    return row;
  }

  /** chain：judgment / plan_created / step_start / step_advanced。
      计划步骤清单是同节点的附属块，故返回数组。 */
  function renderChain(node) {
    const d = node.data || {};
    if (LEGACY_CONTENT_TYPES[node.type] && typeof d.content === "string" && d.content) {
      return [legacyRow(node)];
    }
    const out = [];
    switch (node.type) {
      case "judgment":
        out.push(makeRow(node.type,
          "判断：" + (d.verdict === "direct" ? "直答" : "拆解上板") + fld("verdict", d.verdict)));
        break;
      case "plan_created": {
        out.push(makeRow(node.type,
          "计划上板：<b>" + esc(d.name || "计划") + "</b>" + fld("total", d.total) + fld("prompt", d.prompt),
          (d.total || 0) + " 步", fmtData(d)));
        const steps = Array.isArray(d.steps) ? d.steps : [];
        if (steps.length) out.push(makePlanSteps(steps));
        break;
      }
      case "step_start":
        out.push(makeSubRow(node.type,
          "步 " + esc(d.index || "") + "/" + esc(d.total || "") +
          ' <span class="bt">' + esc(btLabel(d.type)) + "</span> · " +
          esc(clip(d.prompt, 70)) + fld("step_id", d.step_id) + fld("criteria", d.criteria),
          null, fmtData(d), null, "lv2"));
        break;
      case "step_advanced": {
        const done = d.all_done;
        out.push(makeSubRow(node.type,
          /* step_id 不编进主文案：它已在本行细节里（fld step_id），主文案再说一遍
             「步 step_x 完成」＝同一句要在两处出现，且主文案还被更多人看到。 */
          (done ? "全部步骤完成，计划收口" : "步骤完成") +
          fld("step_id", d.step_id) +
          fld("criteria_met", d.criteria_met) + fld("all_done", d.all_done) +
          fld("result", d.result) + fld("next_prompt", d.next_prompt),
          '<span class="mk ok">✓</span>' + (done ? "收口" : "→ 下一步"),
          fmtData(d), done ? "ok" : null, "lv2"));
        break;
      }
      default:
        out.push(sysRow(node));   // 未识别的 chain 类型兜底
    }
    return out;
  }

  /** sys：run_start / context / round_start / deliver / proposal / done / error /
      rescue / synthesize / card_message / triage_verdict / card_op / round_end / ping /
      未识别类型（C5 兜底）。 */
  function sysRow(node) {
    const d = node.data || {};
    const t = node.type;
    if (LEGACY_CONTENT_TYPES[t] && typeof d.content === "string" && d.content) return legacyRow(node);
    switch (t) {
      case "run_start":
        return makeRow(t, "一轮开始" + fld("pair_id", d.pair_id) + fld("chars", d.chars));
      case "context":
        return makeRow(t,
          "装配上下文" + fld("regions", (d.regions || []).join("、")) + fld("bytes", d.bytes),
          (d.regions || []).length + " 区 · " + Math.round((d.bytes || 0) / 1024) + "KB");
      case "round_start":
        return makeRow(t, "第 " + esc(d.round || "") + " 轮" + fld("phase", d.phase), null, null, "lv3");
      case "rescue":
        return makeRow(t, "文本抢救：截取可用片段续跑" + fld("count", d.count),
          esc(d.count || 0) + " 字符", fmtData(d));
      case "deliver":
        // 0KB 时不再显示体积（拼接为空是常态，挂个 0KB 只是噪音）
        return makeRow(t, "交付拼接" + fld("branch", d.branch) + fld("bytes", d.bytes),
          (d.bytes || 0) > 0 ? Math.round((d.bytes || 0) / 1024) + "KB" : null);
      // [超长会话漏调专项 2026-11-20 · 用户复验] 系统结果独立行——执行事实
      // 与模型正文分开显示；实时（SSE）与刷新（timeline）同一条渲染路。
      // status：none=未执行工具 / done=全部成功 / partial / fail。
      case "system_result": {
        if (!d.text) return null;
        const srCls = d.status === "none" ? "warn" :
          (d.status === "fail" ? "fail err" :
            (d.status === "partial" ? "warn" : "ok"));
        return makeRow(t, "<b>系统结果</b>：" + esc(d.text),
          d.status === "none" ? "本轮未执行工具" : null,
          (d.items && d.items.length) ? JSON.stringify(d.items, null, 1) : null,
          srCls);
      }
      case "goal_wait_dispatch":
        return null; // 目标派工由宿主记录，用于按版本核对等待。
      case "goal_wait_child_stalled":
        return makeRow(t, (d.task_outcome === "failed" ? "派工失败" : "派工停滞")
          + fld("子卡", d.from) + fld("派工", d.dispatch_task_id),
          null, d.reason ? esc(d.reason) : null, "warn");
      // [按回执交付] 绑定动作回合收口核对未满足——「没有执行却显示完成」
      // 的系统对账行。
      case "action_not_executed":
        if (d.text) {
          return makeRow(t, esc(d.text), null, fmtData(d),
            d.severity === "warn" ? "warn" : "fail err");
        }
        return makeRow(t, "<b>系统回执</b>：本回合任务未执行" +
          fld("detail", d.detail), null, fmtData(d), "fail err");
      // [定向补救续跳] 零派发＋完成声明 → 一次定向续跳（事件面可数）。
      case "remediation_jump":
        return makeRow(t, "定向补救续跳（欠动作，续跳一次）" +
          fld("rounds", d.rounds), null, fmtData(d), "warn");
      // [原生协议失败] 端点声称调了工具但网关没拿到有效调用——与「模型没调」
      // 分开的计数面。
      case "native_protocol_error":
        return makeRow(t, "原生协议失败：端点报告了调用但未收到有效调用" +
          fld("finish_reason", d.finish_reason),
          "缺名 " + esc(d.native_dropped || 0) + " · 截断 " + esc(d.native_truncated || 0),
          fmtData(d), "fail err");
      // [正文伪调用拒绝] 验收模式（TOOL_CALL_STRICT=1）下原生端点正文伪
      // 调用不代执行。
      case "pseudo_call_refused":
        return makeRow(t, "正文伪调用已拒绝（只认标准调用通道）" +
          fld("names", (d.names || []).join("、")), null, fmtData(d), "warn");
      // [伪调用未解析] 写了形似调用的文本但解析不出——机械事实落账，纠偏
      // 归 harness 策略（2026-11-12 harness 化）。
      case "pseudo_call_unparsed":
        return makeRow(t, "正文伪调用未解析（未执行）" + fld("chars", d.chars),
          null, fmtData(d), "warn");
      case "pseudo_receipt":
        return makeRow(t, "模型自写回执（未获执行确认）" + fld("count", d.count),
          null, fmtData(d), "warn");
      case "text_proto_refused":
        return makeRow(t, "正文协议调用已拒绝（当前协议仅支持只读工具）" +
          fld("name", d.name), null, fmtData(d), "warn");
      case "proposal":
        if (!(d.count > 0)) return null;
        return makeRow(t, "建卡 " + esc(d.count) + " 张" + fld("cards", (d.cards || []).join("、")),
          esc(d.count) + " 卡", fmtData(d));
      case "card_message":
        return makeRow(t,
          "卡间消息：<b>" + esc(CARD_MSG_DISPLAY[d.type] || d.type || "") + "</b>" +
          fld("msg_id", d.msg_id) + fld("from", d.from),
          esc(d.type || ""), fmtData(d));
      case "triage_verdict":
        return makeRow(t, "旧判断事件（已退役）" + fld("verdict", d.verdict), "不会出现", fmtData(d), "void");
      case "done":
        if (d.stopped) return makeRow(t, "已停止", null, null, "");
        return makeRow(t, "完成" + fld("rounds", d.rounds) + fld("model_calls", d.model_calls),
          esc(d.rounds || 0) + " 轮 · " + esc(d.model_calls || 0) + " 调用", null, "ok");
      case "error":
        return makeRow(t, "失败" + fld("error", d.error) + fld("rounds", d.rounds),
          '<span class="mk no">✗</span>失败', fmtData(d), "fail err");
      case "ping":
        // SSE 保活帧：注册表认它（不加会掉进 C5 兜底刷一屏「未识别事件」），
        // 但它不是给用户看的内容——照旧 renderEvent 的 default:break，不出行。
        return null;
      // [角色机制 5710] 巡检判词 / 警报：台账里的两类关键事件，给可读行
      case "role_judged": {
        const speak = d.decision === "speak";
        return makeRow(t,
          "角色巡检" + fld("sources", (d.sources || []).join("、")) + fld("reason", d.reason),
          speak ? "发言" : "沉默", fmtData(d), speak ? "ok" : null);
      }
      case "role_alarm":
        return makeRow(t,
          "角色警报：" + fld("severity", d.severity) + fld("title", d.title) +
          fld("detail", d.detail),
          esc(d.severity || "warn"), fmtData(d),
          d.severity === "critical" ? "fail err" : (d.severity === "warn" ? "warn" : null));
      case "reasoning":
        // 该轮有思考却始终没有正式回复（run 以 error 收尾、或被后续轮顶替）：
        // 旧实现在这里直接丢弃思考文本，此处照示出来，不丢。
        return makeRow("reasoning", "思考（该轮无正式回复）", null, d.text || "", "void");
      // [wb_exec 2026-10-23/24] WorkBuddy 执行体委派。
        // **必须认它**：不认 ⇒ 掉进 C5 兜底 ⇒ 卡面一屏「未识别事件」
        //   ⇒ 人只看到"一堆看不懂的行" ⇒ **误判成卡死**（2026-10-24 实跑反馈）。
        //   认了之后能直接看见"派给谁 / 换了谁 / 为什么失败" ⇒ 一眼看穿真假。
      case "wb_exec_queued":
        // 槽满 ⇒ **排队等**（在 WorkBuddy 侧等，不花钱）⇒ 看得见才不是"卡死"
        return makeRow(t, "排队中（等 agent 槽）" + fld("executor", d.executor) +
          fld("model", d.model) + fld("waiting_for", d.waiting_for),
          '<span class="mk">…</span>排队', fmtData(d), "warn");
      case "wb_exec_start":
        return makeRow(t, "派给 WorkBuddy 执行体" + fld("executor", d.executor) +
          fld("model", d.model), '<span class="mk">WB</span>派发', fmtData(d), "lv3");
      case "wb_exec_model":
        return makeRow(t, "执行体已就位" + fld("executor", d.executor) +
          fld("model", d.model) + fld("Key 槽", d.credential_alias),
          '<span class="mk ok">✓</span>就位', fmtData(d), "lv3");
      case "wb_exec_cost":
        return makeRow(t, (d.decision === "paid" ? "本轮启用付费兜底" : "免费档返回计费数据") +
          fld("executor", d.executor) + fld("model", d.model),
          '<span class="mk">$</span>计费', fmtData(d), "warn");
      case "wb_exec_done":
        return makeRow(t, "执行体完成" + fld("executor", d.executor) +
          fld("model", d.model) + fld("tool_calls", d.tool_calls) +
          fld("elapsed_sec", d.elapsed_sec),
          '<span class="mk ok">✓</span>完成', fmtData(d), "ok");
      case "wb_exec_fallback":
        // 换候选：说明"这个槽被占/这个模型不行" ⇒ **不是卡死**，是自适应。
        return makeRow(t, "换候选：" + esc(d.from || "") + " → " + esc(d.to || "") +
          fld("reason", d.reason), '<span class="mk">↻</span>换候选', fmtData(d), "warn");
      case "wb_exec_resume":
        return makeRow(t, "断线续跑 第 " + esc(d.attempt || "") + " 次" +
          fld("error", d.error), '<span class="mk">↻</span>续跑', fmtData(d), "warn");
      case "wb_exec_wait":
        return makeRow(t, "等网关空闲" + fld("waited_sec", d.waited_sec),
          '<span class="mk">…</span>等待', fmtData(d), "warn");
      case "wb_exec_unavailable":
        return makeRow(t, "执行体暂不可用" + fld("reason", d.reason),
          '<span class="mk no">✗</span>不可用', fmtData(d), "fail err");
      case "wb_exec_interrupted":
        return makeRow(t, "被中断" + fld("error", d.error),
          '<span class="mk no">⊘</span>中断', fmtData(d), "warn");
      case "wb_exec_error":
        return makeRow(t, "执行体失败" + fld("error", d.error),
          '<span class="mk no">✗</span>失败', fmtData(d), "fail err");
      // [评审可读 2026-10-29] 这四类原来掉进 C5 兜底，评审卡上一屏「未识别事件」
      case "card_created":
        return makeRow(t, "建卡" + fld("title", d.title) + fld("card_type", d.card_type),
          "<span class=\"mk\">＋</span>创建", fmtData(d), "ok");
      case "card_block_edited":
        return makeRow(t, "卡面编辑" + fld("block", d.block) + fld("by", d.by),
          "<span class=\"mk\">✎</span>编辑", fmtData(d), "");
      case "review_batch_opened":
        return makeRow(t, "评审批次开启" + fld("members", (d.members || []).length)
          + fld("focus", d.focus),
          "<span class=\"mk\">◎</span>评审", fmtData(d), "ok");
      case "review_round_start":
        return makeRow(t, "评审开始一轮" + fld("draft", d.draft) + fld("criteria", d.criteria)
          + fld("pending", (d.pending || []).length),
          "<span class=\"mk\">▶</span>评审", fmtData(d), "");
      case "review_spoke":
        return makeRow(t, (d.name || d.role || "") + " 发言" + fld("model", d.model)
          + fld("chars", d.chars) + (d.approve ? " · 通过" : ""),
          "<span class=\"mk\">◆</span>评审", fmtData(d), d.approve ? "ok" : "");
      case "review_revise":
        // [2026-10-29] 评审是「一边评一边改」：被评卡按意见改草稿这一步也要看得见，
        // 否则用户只看到发言、看不到"谁把稿子改了"。
        return makeRow(t, (d.name || d.target || "") + " 改草稿" + fld("model", d.model)
          + fld("chars", d.chars) + (d.changed ? " · 已改" : " · 未改"),
          "<span class=\"mk\">✎</span>评审", fmtData(d), d.changed ? "ok" : "");
      case "review_all_passed":
        return makeRow(t, "评审全员通过", "<span class=\"mk ok\">✓</span>通过", fmtData(d), "ok");
      case "review_batch_closed":
        return makeRow(t, "评审批次收口", "<span class=\"mk\">■</span>收口", fmtData(d), "");
      // [类型补齐 2026-11-07] 注册表落后事件类型增长——以下原都掉 C5 兜底
      // 刷一屏「未识别事件」。harness_message/review_round_done 是万级量，
      // turn_end 按既有约定是运行态内部帧（live 路径 1212 已滤），此处置 null。
      case "turn_end":
      case "reasoning_chunk":   // 逐字增量，落盘已由合并 reasoning 承载
      case "content_chunk":
        return null;
      case "harness_message":
        return makeRow(t, "条件集消息" + fld("to", d.to) + fld("kind", d.kind),
          '<span class="mk">⇄</span>值守', fmtData(d), "lv3");
      case "review_round_done":
        return makeRow(t, "评审一轮收口" + fld("batch", d.batch) +
          fld("all_passed", d.all_passed ? "是" : "") +
          fld("pending", (d.pending || []).length) + fld("reason", d.reason),
          d.all_passed ? '<span class="mk ok">✓</span>收口' : '<span class="mk">◐</span>收口',
          fmtData(d), d.all_passed ? "ok" : "lv3");
      case "review_speaking":
        return makeRow(t, (d.name || d.role || "") + " 评审发言中" + fld("batch", d.batch),
          '<span class="mk">◌</span>评审', fmtData(d), "lv3");
      case "review_target_turn_end":
        return makeRow(t, "被评方回合收口" + fld("round", d.round),
          '<span class="mk">◌</span>评审', fmtData(d), "lv3");
      case "review_dispatch":
        return makeRow(t, "评审派活" + fld("kind", d.kind) + fld("to", d.to)
          + fld("seat", d.seat),
          '<span class="mk">▶</span>评审', fmtData(d), "");
      case "review_target_responded":
        return makeRow(t, "被评方应答" + fld("kind", d.kind) + fld("seq", d.seq),
          '<span class="mk">◀</span>评审', fmtData(d), "");
      case "review_draft_drift":
        return makeRow(t, "评审草稿漂移" + fld("reason", d.reason),
          '<span class="mk">⚠</span>漂移', fmtData(d), "warn");
      case "msg_sync":
        return makeRow(t, "消息同步" + fld("count", d.count) + fld("to", d.to),
          '<span class="mk">⇄</span>消息', fmtData(d), "lv3");
      case "msg_notify":
        return makeRow(t, "消息提醒" + fld("from", d.from) + fld("kind", d.kind),
          '<span class="mk">✉</span>消息', fmtData(d), "");
      case "msg_directive":
        return makeRow(t, "消息指令" + fld("from", d.from) + fld("kind", d.kind),
          '<span class="mk">✉</span>指令', fmtData(d), "");
      case "msg_report":
        return makeRow(t, "消息回报" + fld("from", d.from) + fld("kind", d.kind),
          '<span class="mk">✉</span>回报', fmtData(d), "");
      case "model_resume":
        return makeRow(t, "模型续跑" + fld("attempt", d.attempt) + fld("reason", d.reason),
          '<span class="mk">↻</span>续跑', fmtData(d), "warn");
      case "goal/change":
      case "goal_round":
        return makeRow(t, "目标回合" + fld("round", d.round) + fld("state", d.state),
          '<span class="mk">◎</span>目标', fmtData(d), "");
      case "card_halted":
        return makeRow(t, "卡已暂停" + fld("reason", d.reason),
          '<span class="mk">⏸</span>暂停', fmtData(d), "warn");
      case "card_unhalted":
        return makeRow(t, "卡已恢复", '<span class="mk">▶</span>恢复', fmtData(d), "");
      case "coder_done":
        return makeRow(t, "coder 完工" + fld("summary", d.summary),
          '<span class="mk ok">✓</span>完工', fmtData(d), "ok");
      case "card_archived":
        return makeRow(t, "卡已归档", '<span class="mk">▣</span>归档', fmtData(d), "void");
      case "user_message":
        return makeRow(t, "用户消息" + fld("chars", d.chars),
          '<span class="mk">👤</span>用户', fmtData(d), "");
      default:
        // C5 兜底：注册表没有的类型照示出来，不丢不炸。
        return makeRow(t, "未识别事件" + fld("data", clip(JSON.stringify(d || {}), 60)),
          esc(t), fmtData(d), "void");
    }
  }

  function renderSys(node) {
    const el = sysRow(node);
    return el ? [el] : [];
  }

  /** injection：上下文注入四类（行样式由 type 标识，绝不渲染成聊天气泡）。 */
  function renderInjection(node) {
    const d = node.data || {};
    switch (node.type) {
      case "context_preamble":
        return [makeRow(node.type,
          "上下文注入·固定总领" + fld("source_kind", d.source_kind) +
          fld("source_ref", typeof d.source_ref === "string" ? d.source_ref : ""),
          null, fmtData(d), "lv3")];
      case "context_injection": {
        const ref = d.source_ref || {};
        const refTxt = (typeof ref === "string")
          ? ref
          : [ref.script_name || ref.plan_name || "", ref.step_id || ""].filter(Boolean).join(" · ");
        return [makeRow(node.type,
          "上下文注入·当前步骤 " + esc(refTxt) +
          fld("source_kind", d.source_kind) + fld("step_id", d.step_id) +
          fld("index", d.index) + fld("total", d.total),
          null, fmtData(d), "lv3")];
      }
      case "judgment_protocol":
        return [makeRow(node.type, "判断协议（轮首注入）" + fld("source_kind", d.source_kind),
          null, fmtData(d), "lv3")];
      case "context_seat_identity":
        return [makeRow(node.type, "三席身份注入" + fld("source_kind", d.source_kind),
          null, fmtData(d), "lv3")];
      // [更新现状按钮改造 2026-10-16] 「更新现状」专用回合的轮首任务注入。
      case "status_update_task":
        return [makeRow(node.type, "现状更新（轮首注入）" + fld("source_kind", d.source_kind),
          null, fmtData(d), "lv3")];
      // [需求确定按钮改造 2026-10-29] 【需求确定】两种专用回合的轮首任务注入：
      // 根卡＝这一轮直接改需求文档正稿；其他卡＝拟草稿后开评审。
      case "requirements_final_task":
        return [makeRow(node.type, "需求确定·定正稿（轮首注入）" + fld("source_kind", d.source_kind),
          null, fmtData(d), "lv3")];
      case "requirements_draft_task":
        return [makeRow(node.type, "需求确定·拟草稿（轮首注入）" + fld("source_kind", d.source_kind),
          null, fmtData(d), "lv3")];
      default:
        return renderSys(node);
    }
  }

  /** 把工具结果对象摊成可读内容块（展开体里逐块渲染）。
      result 典型形态（真实数据实读）：
        {ok:false, error:{code,message}}   → 红色错误块
        {ok:true, content:"..."}           → 内容段（正文）
        {ok:true, files:[...]}             → 文件列表
        其余字段                           → 键值对逐行
      escape-first：所有文本经 esc()，绝不 innerHTML 塞未转义内容。 */
  function renderResultContent(d) {
    const out = [];
    if (!d || typeof d !== "object") {
      const p = document.createElement("pre");
      p.className = "tr-pre";
      p.textContent = d == null ? "" : String(d);
      out.push(p);
      return out;
    }
    const err = d.error;
    if (err) {
      const e = document.createElement("div");
      e.className = "tr-err";
      e.textContent = (err.code ? "[" + err.code + "] " : "") + (err.message || "调用失败");
      out.push(e);
    }
    if (d.content != null && d.content !== "") {
      const c = document.createElement("div");
      c.className = "tr-content";
      /* [5702 · C-1] 不截断（dsh tool-node-reader 读全文）：事件层早已无 8KB 闸，
         这里再切 4000 字＝用户看不到完整结果。折叠态不构建，展开才付代价。 */
      c.textContent = String(d.content);
      out.push(c);
    }
    if (Array.isArray(d.files) && d.files.length) {
      const ul = document.createElement("ul");
      ul.className = "tr-files";
      for (const f of d.files) {
        const li = document.createElement("li");
        li.textContent = String(f);
        ul.appendChild(li);
      }
      out.push(ul);
    }
    if (Array.isArray(d.items) && d.items.length) {
      const ul = document.createElement("ul");
      ul.className = "tr-files";
      for (const it of d.items) {
        const li = document.createElement("li");
        li.textContent = typeof it === "object" ? fmtData(it) : String(it);
        ul.appendChild(li);
      }
      out.push(ul);
    }
    // 其余键值对逐行（不含已提取的）
    const rest = {};
    const objs = [];
    for (const k of Object.keys(d)) {
      if (k === "ok" || k === "error" || k === "content" || k === "files" || k === "items") continue;
      if (d[k] === null || d[k] === "") continue;
      /* [5715 · 修] 对象型字段原来**整条丢弃**（continue）⇒ 工具结果里只有对象字段时
         展开体是**一片空白**（实测 create_card 的结果只有 card 对象 ⇒ 点开什么都没有，
         用户以为点坏了）。改为给一段截断 JSON 摘要。 */
      if (typeof d[k] === "object") { objs.push([k, d[k]]); continue; }
      rest[k] = d[k];
    }
    const rks = Object.keys(rest);
    if (rks.length) {
      const kv = document.createElement("div");
      kv.className = "tr-kv";
      kv.innerHTML = rks.map(k =>
        "<span class='f'><span class='k'>" + esc(k) + "</span> = <span class='v'>" + esc(String(rest[k])) + "</span></span>"
      ).join(" ");
      out.push(kv);
    }
    for (const pair of objs) {
      const o = document.createElement("div");
      o.className = "tr-kv tr-kv-obj";
      /* 截断到 2000 字：对象字段是附属信息（正文在 content 字段，不截断），
         整份 card/meta JSON 可能上万字，全量倒出来会淹没结果区。 */
      o.innerHTML = "<span class='f'><span class='k'>" + esc(pair[0]) + "</span> = <span class='v'>"
        + esc(clip(fmtData(pair[1]), 2000)) + "</span></span>";
      out.push(o);
    }
    /* [5715 · 修] 实在没有可展示的字段 ⇒ 明说"没有"，别留一片空白让人以为点坏了。 */
    if (!out.length) {
      const e = document.createElement("div");
      e.className = "tr-empty";
      e.textContent = "（该结果没有可展示的字段）";
      out.push(e);
    }
    return out;
  }

  /** 工具参数摘要（dsh ToolRow 的 FILL 截断摘要）。
      正文类字段不参与摘要：把 content 摊在工具行里既读不懂、又把真正的
      关键参数（path / card_id / title）挤没了。 */
  const ARG_SKIP = new Set(["content", "body", "text", "mission", "status_block", "requirements", "requirements", "prompt"]);
  function argSummary(args) {
    if (!args || typeof args !== "object") return "";
    const parts = Object.keys(args)
      .filter((k) => !ARG_SKIP.has(k))
      .map((k) => k + "=" + args[k]);
    return clip(parts.join(" "), 76);
  }

  /** 工具结果一句话摘要（折叠态可见；完整内容点开才看——dsh 两段式）。 */
  function resultSummary(res, hasResult, ok) {
    if (!hasResult) return "调用中…";
    const d = res || {};
    const err = d.error;
    if (err) return clip((err.code ? "[" + err.code + "] " : "") + (err.message || "调用失败"), 100);
    if (d.content != null && d.content !== "") {
      const first = String(d.content).split("\n").find(s => s.trim()) || "";
      return clip(first, 100);
    }
    if (Array.isArray(d.files) && d.files.length) return d.files.length + " 个文件";
    if (Array.isArray(d.items) && d.items.length) return d.items.length + " 条";
    const META_KEYS = new Set(["ok", "tool", "target", "card_id", "tool_call_id", "call_id", "duration", "at", "ts"]);
    const rk = Object.keys(d).filter(k =>
      !META_KEYS.has(k) && typeof d[k] !== "object" && d[k] !== "" && d[k] != null);
    return rk.length ? clip(rk.map(k => k + "=" + d[k]).join(" "), 100) : (ok ? "完成" : "失败");
  }

  /** tool：call 与 result 已在装配器合成一条节点（两态终态呈现）。
      dsh ToolRow 规格（ui-tool ToolRow.tsx / ToolRow.module.css）：
        恒一行 ＝ 前导槽（工具图标／运行中扫光／错误红点） ＋ 工具名 ＋
        参数摘要 ＋ 状态（运行中动画／✓ 耗时／✗ 错误）；下一行是结果首段摘要；
        点整行展开完整内容（IN/OUT 卡，max-height 内滚）。默认折叠。 */
  function renderTool(node, st) {
    const call = node.call || {};
    const res = node.result || {};
    const hasResult = !!node.result;
    const ok = !!res.ok;
    const toolName = res.tool || call.tool || "";
    const args = argSummary(call.arguments);
    const row = document.createElement("div");
    row.className = "step-row tool-row" + (hasResult ? (ok ? " ok" : " fail") : " running");
    row.dataset.ev = hasResult ? "tool_result" : "tool_call";
    row.innerHTML =
      '<span class="ev">' + esc(hasResult ? "tool_result" : "tool_call") + "</span>" +
      '<span class="txt"><i class="tool-ico"></i><b>' + esc(toolName) + "</b>" +
        (args ? '<span class="targs">' + esc(args) + "</span>" : "") + "</span>" +
      '<span class="sub"></span>';
    const sub = row.querySelector(".sub");
    if (!hasResult) {
      sub.innerHTML = '<span class="mk run">调用中</span>';
    } else {
      sub.innerHTML = '<span class="mk ' + (ok ? "ok" : "no") + '" title="' + (ok ? "成功" : "失败") + '"></span>' +
        (node.duration ? esc((node.duration / 1000).toFixed(1) + "s") : "");
    }
    /* 结果摘要：只有**有实质内容**时才占第二行。
       全是「完成」的工具行（read_card/edit_card 这些）若每个都挂一行「完成」，
       工具区会变成一片 48px 的空壳卡片——状态点在第一行已经说了。 */
    const summary = resultSummary(res, hasResult, ok);
    if (summary !== "完成" && summary !== "失败" && summary !== "调用中…") {
      const sum = document.createElement("div");
      sum.className = "tool-sum";
      sum.textContent = summary;
      row.appendChild(sum);
    }
    // 完整内容：默认折叠（点整行展开）；**首次展开才构建**（dsh 两段式）。
    // 折叠态不预构建的原因：工具结果不截断（见 renderResultContent），
    // 大结果若在折叠时就建 DOM，等于白烧一次。
    const body = document.createElement("div");
    body.className = "tool-body" + (ok ? "" : " err");
    let bodyBuilt = false;
    row.appendChild(body);
    row.classList.add("has-detail");
    /* [窄投影 2026-11-21] brief 结果（result 字段只回了占位）展开时先按
       _resultSeq 回取完整记录、合并进 node.result 再渲染——首屏不再随
       tail=400 下载 310KB 不渲染的内容（实测占大卡载荷 38%）。 */
    function fillBody() {
      body.textContent = "";
      const cur = node.result || {};
      const parts = renderResultContent(cur.result || cur);
      for (const p of parts) body.appendChild(p);
    }
    function buildBody() {
      if (node._resultBrief && st) {
        body.textContent = "加载完整结果…";
        _fetchTimelineItems(st, [node._resultSeq]).then((resp) => {
          const items = (resp && resp.items) || [];
          const rec = items.find((i) => i.seq === node._resultSeq);
          if (rec && rec.data) {
            node.result = rec.data;
            node._resultBrief = false;
            fillBody();
            return;
          }
          node._resultBrief = false;
          bodyBuilt = false;
          body.textContent = ((resp && resp.revoked) || []).length
            ? "（该结果记录已被撤销）"
            : "（完整结果不可得）";
        }).catch(() => {
          node._resultBrief = true;      // 保持可取：下次展开重试
          bodyBuilt = false;
          body.textContent = "完整结果加载失败（再点开一次重试）";
        });
        return;
      }
      fillBody();
    }
    /* [有界挂载·任务二] 展开态随节点恢复：行被释放重挂后依旧展开，
       已取回的全文在 node.result 上（fetch 时已合并进节点）。 */
    if (node._detOpen) {
      bodyBuilt = true;
      buildBody();
      row.classList.add("open");
    }
    row.onclick = (e) => {
      if (e.target.closest(".tool-body")) return;
      if (!bodyBuilt) {
        bodyBuilt = true;
        buildBody();
      }
      row.classList.toggle("open");
      node._detOpen = row.classList.contains("open");
    };
    return [row];
  }

  /** seats：三席进场行（若有）＋ 席卡容器。 */
  function renderSeats(node) {
    const out = [];
    if (node.entered) {
      const d = node.enter || node.data || {};
      out.push(makeRow("seats_enter",
        "三席进场" + fld("tool_results", d.tool_results) + fld("steps", d.steps),
        "并行质询", null, "lv3"));
    }
    const members = node.members || {};
    if (Object.keys(members).length) out.push(makeSeats(members, node.key));
    return out;
  }

  /* ── 消息类渲染器（默认兜底；workspace 注入富版本）─────────────────
     stream.js 自带最小实现：① 本文件可独立跑（jsdom 取证脚本不依赖
     workspace 的整棵 DOM）；② workspace 注入后由它接管（内容格式化归它）。 */
  function fallbackMsgRenderer(kind) {
    return (node) => {
      const d = node.data || {};
      const el = document.createElement("div");
      el.className = "msg " + (kind === "user" ? "user" : (kind === "cardmsg" ? "cmsg" : "assistant")) +
        (node.pending ? " pending" : "");
      el.dataset.seq = node.seq;
      const text = d.content == null ? "" : String(d.content);
      if (kind === "assistant") {
        const _t0 = (typeof performance !== "undefined") ? performance.now() : 0;
        el.innerHTML = '<div class="md">' + renderMarkdown(text) + "</div>";
        if (typeof window !== "undefined" && window.__PERF_SEG)
          window.__PERF_SEG.md += performance.now() - _t0;
      }
      else el.textContent = text;
      return el;
    };
  }

  const FALLBACK_MSG_RENDERERS = {
    user: fallbackMsgRenderer("user"),
    assistant: fallbackMsgRenderer("assistant"),
    cardmsg: fallbackMsgRenderer("cardmsg"),
  };
  let _msgRenderers = FALLBACK_MSG_RENDERERS;

  /* [性能批次二 · 探针] 首屏分段账：md＝消息行构建（含 Markdown 格式化）、
     mount＝座位落位、scroll＝滚动测量/校正（后两者在 chat-view.js 记）。
     performance.now() 每调用 ~微秒级，埋点成本可忽略。 */
  const _SEG = (typeof window !== "undefined")
    ? (window.__PERF_SEG = window.__PERF_SEG || { md: 0, mount: 0, scroll: 0 })
    : { md: 0, mount: 0, scroll: 0 };
  function _timed(fn) {
    return (a) => {
      const t0 = performance.now();
      try { return fn(a); } finally { _SEG.md += performance.now() - t0; }
    };
  }

  /** workspace 注入富消息渲染器（md 渲染 / 卡间信头剥离 / 元信息行）。
      [对话流照抄 dsh v3] user 口改成 `userHtml(text)`：气泡**外壳**归
      flow/message-item（dsh MessageItem 的几何原值），正文 HTML 仍由本项目格式化。 */
  function setMessageRenderers(m) {
    if (m && m.userHtml && m.assistant && m.cardmsg) {
      _msgRenderers = {
        userHtml: _timed(m.userHtml),
        assistant: _timed(m.assistant),
        cardmsg: _timed(m.cardmsg),
      };
    }
  }

  /** 用户气泡＝flow/message-item（dsh MessageItem 移植件）。 */
  const _messageItem = createMessageItem({
    renderUserHtml: (text) => (_msgRenderers.userHtml ? _msgRenderers.userHtml(text) : esc(text)),
  });

  function withDate(node, elOrEls) {
    if (!node || !node.__showDate) return elOrEls;
    const div = dateDivider(node.ts);
    return [div].concat(Array.isArray(elOrEls) ? elOrEls : [elOrEls]);
  }

  function renderUser(node) {
    const row = _messageItem.renderUser(node);
    if (node.pending) row.classList.add("is-pending");   // 乐观上屏未认领

    /* [对话界面商业化 2026-10-17] 用户消息操作条（hover 浮出）：
       复制 + 重新发送。重发不直接调 workspace——stream 不持有发送闭包，
       用一次自定义事件把「用户要求重发这段原文」交给宿主，避免反向依赖。
       [5715 · 抽模块] 两个按钮的逻辑搬进 esm/flow/message-actions.js
       （原先长在渲染闭包里 ⇒ 不可单测、且剪贴板回退逻辑写了两份）。 */
    const actions = document.createElement("div");
    actions.className = "msg-actions";
    const bubble = row.querySelector(".flow-user-bubble");

    const t = document.createElement("span");
    t.className = "msg-time";
    const when = fmtClock(node.ts);
    if (when) { t.textContent = when; t.title = String(node.ts); actions.appendChild(t); }

    const getUserText = () => (bubble ? bubble.innerText : "");
    actions.appendChild(createCopyButton({ getText: getUserText, title: "复制" }));

    if (!node.pending) {
      actions.appendChild(createResendButton({ getText: getUserText }));
    }

    /* 挂进气泡容器而不是行容器：行是全宽 flex 列，挂行上只能排在气泡下方，
       会**永久占掉 24px**（hover 只是把它变透明），于是每条用户消息下面都多一段空。
       挂进 .flow-user-stack（宽度＝气泡宽度）后可用 right:100% 贴到气泡左侧，零占位。 */
    const stack = row.querySelector(".flow-user-stack");
    (stack || row).appendChild(actions);
    return withDate(node, row);
  }

  /** 时刻文案（用户消息 hover 用）：只给 HH:MM，日期由分隔线承担。 */
  function fmtClock(ts) {
    if (!ts) return "";
    const d = new Date(ts);
    if (isNaN(d.getTime())) return "";
    const pad = (n) => String(n).padStart(2, "0");
    return pad(d.getHours()) + ":" + pad(d.getMinutes());
  }
  function renderAssistant(node, st) {
    const el = _msgRenderers.assistant(node);
    if (!el) return null;  // 占位串-only 泡剥完为空 → 整泡不渲染
    // 思考块插在正文之前（位置＝数据的函数：思考属本轮 assistant）
    if (node.reasoning) {
      const md = el.querySelector(".md");
      // [2026-11-07] 占位串剥除兜底：跨 chunk 切开的 REASONING_PLACEHOLDER
      // 后端逐帧剥不干净，累积成串后在这里整体剥。
      const reasoning = String(node.reasoning)
        .split("(系统注入的消息，无模型思考记录)").join("");
      // [5715 · 性能] 走增量渲染器：直播时每帧只**追加**新增部分（不重写整块）。
      if (reasoning) {
        const opts = { done: true };
        /* [窄投影 2026-11-21] 思考含 brief 段 ⇒ 展开时按贡献 seqs 取回原文、
           **按段序重拼**全文（折叠摘要＝首行，预览已满足）。 */
        if (_hasBriefSegs(node) && st) {
          opts.briefLoad = () => _loadFullReasoning(node, st);
        }
        /* [有界挂载·任务二] 展开态记在节点上：行移出窗口被释放后重挂，
           节点仍带着 _thinkOpen ⇒ 恢复成展开（全文在 node.reasoning 上）。 */
        opts.open = !!node._thinkOpen;
        opts.onToggle = (o) => { node._thinkOpen = !!o; };
        const think = _thinkRenderer.row(node.key, reasoning, opts);
        if (md) el.insertBefore(think, md); else el.appendChild(think);
      }
    }
    return withDate(node, el);
  }

  /** [窄投影] 思考是否含 brief 贡献段（含 brief ⇒ 展开要回取原文）。 */
  function _hasBriefSegs(node) {
    const segs = node._reasoningSegs || [];
    for (const s of segs) if (s && s.brief) return true;
    return false;
  }

  /* [窄投影·修 2026-11-21] 思考全文补取——**按贡献段序重拼**，不做子串替换：
     · 两段预览文本相同 ⇒ 段序拼接不会错位（旧实现 .replace 撞首个匹配）；
     · 详情回包 ``revoked`` 列出的 seq ⇒ 该段换占位标记，**旧预览不再冒充全文**；
     · 找不到的 seq（既未命中也未列撤销）⇒ 保留预览文本（缺段如实留预览）；
     · 取回失败 ⇒ promise 拒绝，由 think-stream 复位 _fullLoaded 允许重试；
     · 请求用发起时的会话 st.cid——切走后到达的详情仍归属发起会话与节点。 */
  function _loadFullReasoning(node, st) {
    const segs = node._reasoningSegs || [];
    const seqs = [];
    for (const s of segs) {
      if (s && s.brief && seqs.indexOf(s.seq) < 0) seqs.push(s.seq);
    }
    if (!seqs.length) return Promise.resolve(String(node.reasoning || ""));
    return _fetchTimelineItems(st, seqs).then((resp) => {
      node.reasoning = rebuildReasoningText(
        segs, (resp && resp.items) || [], (resp && resp.revoked) || []);
      /* [64 上限补齐] 已确认段把全文/撤销标记**写回 seg.text 并清 brief**——
         未确认段（分批失败/缺段）仍带 brief：下次展开只重试它们，段序不变、
         已确认全文不丢；全部确认 ⇒ 簿记清空、不再懒取。 */
      const bySeq = new Map(((resp && resp.items) || []).map((i) => [Number(i.seq), i]));
      const rvset = new Set(((resp && resp.revoked) || []).map(Number));
      for (const s of segs) {
        if (!s || !s.brief) continue;
        const it = bySeq.get(Number(s.seq));
        if (rvset.has(Number(s.seq))) { s.text = "〔该段思考已撤销〕"; s.brief = false; }
        else if (it && it.data && it.data.text != null) { s.text = String(it.data.text); s.brief = false; }
      }
      node._reasoningSegs = segs.some((s) => s && s.brief) ? segs : null;
      return node.reasoning;
    });
  }
  function renderCardMsg(node) { return _msgRenderers.cardmsg(node); }

  /** kind → 渲染器；返回元素数组（一个节点可出多块，如 plan_created）。 */
  const KIND_RENDER = {
    user: renderUser,
    assistant: renderAssistant,
    cardmsg: renderCardMsg,
    tool: renderTool,
    chain: renderChain,
    seats: renderSeats,
    sys: renderSys,
    injection: renderInjection,
  };

  function renderNode(node, st) {
    const fn = KIND_RENDER[node.kind] || renderSys;
    /* [性能批次二 · 探针] 按节点类型记行构建耗时——mount 段的归因子表。
       _SEG.nodes = {kind: ms}（µs 级埋点，探针直读）。 */
    const _t0 = (typeof performance !== "undefined") ? performance.now() : 0;
    const out = fn(node, st) || [];
    if (typeof window !== "undefined" && window.__PERF_SEG) {
      const ns = (window.__PERF_SEG.nodes = window.__PERF_SEG.nodes || {});
      ns[node.kind] = (ns[node.kind] || 0) + performance.now() - _t0;
    }
    const els = Array.isArray(out) ? out : [out];
    for (const el of els) {
      if (!el) continue;
      if (el.dataset && el.dataset.seq === undefined) el.dataset.seq = node.seq;
    }
    const keep = els.filter(Boolean);
    /* [窄投影] brief 节点的 step-detail 只装了预览 fmtData——把「点开详情」
       接到按需取回：首次展开时 fetch 完整记录替换 pre 文本。
       孤儿思考节点不走 base（无 _brief）但带 _reasoningSegs，同样接入。 */
    if ((node._brief || _hasBriefSegs(node)) && st) {
      _attachLazyDetail(keep, node, st);
    }
    return keep;
  }

  /* ── 窄投影详情补取（2026-11-21 · 性能批次二）──────────────────
     brief 节点展开时按 seq 回取完整记录（GET timeline/event）。
     失败给「加载失败」并可重试；revoked 如实显示「已撤销」。
     [详情 64 上限补齐 · 性能批次二·任务二] 服务端单次上限 64 个 seq：
     超过就按批并发、按贡献段序合流。部分批次失败 ⇒ 已确认的批次内容
     保留、失败批次的 seq 记入 ``failed``（调用方留其 brief 标记，
     下次展开单独重试）；全灭 ⇒ 按原语义拒绝（允许整体重试）。 */
  const DETAIL_BATCH = 60;                 // 服务端上限 64，留 4 格余量
  function _fetchTimelineItems(st, seqs) {
    const real = String(st.cid).split("@")[0];
    return fetchTimelineBatched(
      (chunk) => API.getTimelineEvent(st.wid, real, chunk, { session: st.cid }),
      seqs);
  }

  /** 补回一条完整记录（sys/injection 类节点：详情＝fmtData(整条 data)）。 */
  function _loadSysDetail(det, node, st) {
    det.textContent = "加载详情…";
    /* 孤儿思考节点的正文来自多条 reasoning 合流——按贡献段序取回重拼
       （与 _loadFullReasoning 同口径：段序拼接、撤销段换标记、缺段留预览）。 */
    const segs = node._reasoningSegs || [];
    const seqs = [];
    if (segs.length) {
      for (const s of segs) {
        if (s && seqs.indexOf(s.seq) < 0) seqs.push(s.seq);
      }
    } else {
      seqs.push(node.seq);
    }
    _fetchTimelineItems(st, seqs).then((resp) => {
      if (!det.isConnected) return;   // 切走/重建后到达：不往孤儿元素写
      const items = (resp && resp.items) || [];
      const revoked = new Set((resp && resp.revoked) || []);
      if (segs.length) {
        const bySeq = new Map(items.map((i) => [i.seq, i]));
        const parts = [];
        for (const s of segs) {
          if (!s) continue;
          const it = bySeq.get(s.seq);
          if (it && it.data && it.data.text != null) parts.push(String(it.data.text));
          else if (revoked.has(Number(s.seq))) parts.push("（该段思考已被撤销）");
          else parts.push(String(s.text || ""));
        }
        det.textContent = parts.length ? parts.join("") : "（完整内容已被撤销或不可得）";
        node._detFull = det.textContent;   // [有界挂载] 随节点恢复展开
        return;
      }
      const rec = items.find((i) => i.seq === node.seq);
      if (rec) { det.textContent = fmtData(rec.data); node._detFull = det.textContent; return; }
      det.textContent = revoked.size
        ? "（该记录已被撤销）"
        : "（完整内容不可得）";
      node._detFull = det.textContent;
    }).catch(() => {
      if (!det.isConnected) return;
      det._fullLoaded = false;            // 允许下次展开重试
      det.textContent = "详情加载失败（再点开一次重试）";
    });
  }

  /** brief 节点的 step-detail 改懒加载：首次展开才取完整记录。
      [有界挂载·任务二] 展开态/已取回文本随节点恢复（行释放重挂不丢）。 */
  function _attachLazyDetail(els, node, st) {
    for (const el of els) {
      if (!el || !el.querySelector) continue;
      const det = el.querySelector(".step-detail");
      if (!det) continue;
      if (node._detOpen) {
        det.style.display = "block";
        det._fullLoaded = true;
        if (node._detFull != null) det.textContent = node._detFull;
        else { det._fullLoaded = true; _loadSysDetail(det, node, st); }
      }
      const orig = el.onclick;
      el.onclick = (e) => {
        if (e.target.tagName === "PRE") return;
        const opening = det.style.display !== "block";
        node._detOpen = opening;
        if (opening && !det._fullLoaded) {
          det._fullLoaded = true;
          _loadSysDetail(det, node, st);
        }
        if (orig) orig(e);
      };
    }
  }

  /* ==================================================================
     三、快照渲染：扁平节点表（dsh chat-snapshot-builder 形态）
     —— 一切可见物＝一个节点座位，order 是唯一位置来源。
        结构变了（order 引用变了）⇒ 全序落位；只有内容变了 ⇒ 只换那一行。
        **没有任何一处读 DOM 现状做位置推算**；既有座位永不因别处变化被搬动。
     [对话流照抄 dsh v3 · §三 退役] 轮分组三道（user→过程→reply）、组视图
        ensureGroupView / renderGroup / pruneGroups / 组级折叠开关，全部删除。
     ================================================================== */

  /** 每会话的视图骨架（滚动口 / 24px 跟随 / 回底钮 / 运行条 / 分页）。 */
  function viewOf(st) {
    if (st.view) return st.view;
    const holder = document.createElement("div");
    holder.className = "msgs";
    st.board = holder;
    st.view = createChatView({
      mount: holder,
      renderRow: (key) => {
        const node = st.asm.snapshot().nodes.get(key);
        return node ? renderNode(node, st) : [];
      },
      onLoadOlder: () => { loadEarlier(st); },
      runningStart: () => st.turnStart,
      isRunning: () => !!st.busy,
      // [对话流分页 2026-10-20] 内存窗口还有 ⇒ 有；窗口到顶但后端还有 ⇒ 也算有
      hasMore: () => (st.winStart || 0) > 0 || !!st.hasEarlier,
      isLoadingOlder: () => !!st.loadingOlder,
    });
    st.view.setUserKeyTest((key) => {
      const node = st.asm.snapshot().nodes.get(key);
      return !!node && node.kind === "user";
    });
    /* [有界挂载·任务二] 行移出窗口 ⇒ 宿主侧渲染缓存同步释放
       （思考渲染器按键持有元素，不放＝DOM 白释放）。 */
    st.view.setOnUnmount((key) => { _thinkRenderer.drop(key); });
    return st.view;
  }

  /** 分页窗口起点（单位＝节点）。窗口下端恒为最后一节点（新节点追加不裁切）。 */
  function winStartOf(st, total) {
    let start = (st.winStart == null) ? Math.max(0, total - BOARD_CFG.pageNodes) : st.winStart;
    if (start >= total) start = Math.max(0, total - BOARD_CFG.pageNodes);
    st.winStart = start;
    return start;
  }

  /** 往前插一页：锚点由 chat-view 在点击时先记好，这里只改窗口并重画。 */
  function loadEarlier(st) {
    if (!st) return false;
    /* ① 内存窗口里还有 ⇒ 零网络前移一页（改前行为，逐字保留） */
    if ((st.winStart || 0) > 0) {
      st.winStart = Math.max(0, st.winStart - BOARD_CFG.pageNodes);
      renderSnapshot(st, st.asm.snapshot());
      return true;
    }
    /* ② 窗口已到顶，但后端还有更早的 ⇒ 拉一段更早的**前插增量装配**。
       [对话流分页 2026-10-20] 这就是「首次只拉尾部」的配套：不补这一段，
       往上翻就翻不到历史了（功能退化）。
       [性能批次二·任务二 2026-11-22] 改前 ``asm.rebuild(merged)`` 每次翻页
       都重放**全部**已装记录 ⇒ 翻到第 N 页成本 ∝ N²。现在 ``asm.prepend``：
       只装配本页记录＋受影响既有节点（跨页工具配对/同轮思考归位由装配器
       内部按前插语义处理），DOM 侧照旧整窗交给 render() 复用座位——
       有界挂载落地后新行也只进窗口区。 */
    if (!st.hasEarlier || st.loadingOlder) return false;
    st.loadingOlder = true;
    (async () => {
      /* [任务二收尾] 两道闸：
         ① 世代闸——等待期间会话可能重建（resync/replayTrace 整窗重装）或换绑；
            回包先验「同会话同世代」再碰游标/装配，迟到旧页直接弃（游标写在
            fetchTimeline 内同闸，见 _epoch）。
         ② 失败≠到头——HTTP 错误 fetchTimeline 返 null：保内容/游标/
            hasEarlier（按钮仍可用＝重试入口）；**空数组**才是真到头。 */
      const epoch = (st.asmEpoch = (st.asmEpoch || 0) + 1);
      const stAsm = st.asm;
      const fresh = () => sessions.get(skey(st.wid, st.cid)) === st
        && st.asm === stAsm && (st.asmEpoch || 0) === epoch;
      try {
        const before = st.firstSeq || 0;
        if (!before) { st.hasEarlier = false; return; }
        const older = await fetchTimeline(st, st.wid, st.cid, undefined,
          { tail: BOARD_CFG.initialEvents, before: before, _epoch: epoch });
        if (!fresh()) return;                    // 迟到：弃（游标未写，见 _epoch 闸）
        if (older === null) return;              // 失败：全留，可再翻重试
        if (!older.length) { st.hasEarlier = false; return; }
        /* 对照旗标 ``prependIncr === false`` ⇒ 走改前整窗重放（A/B 对照臂）；
           缺省走前插增量装配。 */
        if (!BOARD_CFG.prependIncr) {
          const prevItems = st.loadedItems || [];
          const seen = new Set(prevItems.map((x) => x.seq));
          const merged = older.filter((x) => !seen.has(x.seq)).concat(prevItems);
          st.loadedItems = merged;
          const totalBefore = st.asm.snapshot().order.length;
          st.asm.rebuild(merged);
          st.asmEpoch = (st.asmEpoch || 0) + 1;
          const addedNodes = Math.max(0, st.asm.snapshot().order.length - totalBefore);
          st.winStart = Math.max(0, addedNodes - BOARD_CFG.pageNodes);
        } else {
          /* [热路径·任务二收尾] 不再外去重不拷贝 loadedItems：asm.prepend
             内部 seen 去重；loadedItems 只有整窗重放臂与快照恢复用，前插臂
             不背 O(已装) 账。 */
          const res = st.asm.prepend(older);
          if (typeof window !== "undefined" && window.__PERF_SEG) {
            const acc = (window.__PERF_SEG.prepend = window.__PERF_SEG.prepend
              || { records: 0, added: 0, touched: 0, scanned: 0, ms: 0, pages: 0 });
            acc.records += res.records || 0;
            acc.added += res.added.length;
            acc.touched += res.touched.length;
            acc.scanned += res.scanned || 0;
            acc.copied = (acc.copied || 0) + (res.copied || 0);
            acc.ms += res.ms || 0;
            acc.pages += 1;
            (acc.perPage = acc.perPage || []).push(
              { records: res.records, added: res.added.length,
                touched: res.touched.length, scanned: res.scanned,
                copied: res.copied || 0, pairScan: res.pairScan || 0,
                ms: Math.round((res.ms || 0) * 10) / 10 });
          }
          // 视野不跳：窗口起点对齐「新增段的尾部」，锚点保位由视图完成
          st.winStart = Math.max(0, res.added.length - BOARD_CFG.pageNodes);
        }
        renderSnapshot(st, st.asm.snapshot());
      } catch (e) {
        /* 拉不到就保持现状（不静默清空） */
      } finally {
        st.loadingOlder = false;
        /* [任务二收尾] paintOlder 也要刷：失败/弃包路径不经 renderSnapshot，
           按钮停在「载入历史…」且 disabled ⇒ 重试入口实际死掉。 */
        try {
          if (st.view) {
            if (typeof st.view.paintOlder === "function") st.view.paintOlder();
            if (typeof st.view.paintStatus === "function") st.view.paintStatus();
          }
        } catch (e) { /* 零阻断 */ }
      }
    })();
    return true;
  }

  /** 取某节点的内容版本（渲染层据此判「要不要换这一行」）。 */
  function revGetter(snap) {
    return (key) => {
      const n = snap.nodes.get(key);
      return n ? (n.rev || 0) : null;
    };
  }

  /** 全量快照：复用既有座位与既有元素，只建缺的、只换变了的。 */
  /* ── 日期分隔 ──────────────────────────────────────────────────────────
     跨天的会话没有日期锚，用户翻到中间不知道「这是哪天说的」。
     在装配快照上按节点 ts 标一个 __showDate（同一天只在首个节点显示），
     渲染层据它前置一条分隔线。标记打在节点上而不是 DOM 上：
     实时增量只重建单行时，标记仍然在，不会因为重建而丢。 */
  function dayKey(ts) {
    if (!ts) return "";
    const d = new Date(ts);
    if (isNaN(d.getTime())) return "";
    return d.getFullYear() + "-" + (d.getMonth() + 1) + "-" + d.getDate();
  }

  function dayLabel(ts) {
    const d = new Date(ts);
    const now = new Date();
    const same = (a, b) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
    if (same(d, now)) return "今天";
    const y = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    if (same(d, y)) return "昨天";
    if (d.getFullYear() === now.getFullYear()) return (d.getMonth() + 1) + "月" + d.getDate() + "日";
    return d.getFullYear() + "年" + (d.getMonth() + 1) + "月" + d.getDate() + "日";
  }

  function markDates(snap) {
    let prev = "";
    for (const k of snap.order) {
      const n = snap.nodes.get(k);
      if (!n) continue;
      const d = dayKey(n.ts);
      const show = !!d && d !== prev;
      /* [任务二·前插] 接缝节点的日期旗可能翻转（旧页同日记录插到它前面）——
         变了要 rev++，否则那行不重渲染、分隔线就错挂/漏挂。 */
      if (show !== !!n.__showDate) n.rev = (n.rev || 0) + 1;
      n.__showDate = show;
      if (d) prev = d;
    }
  }

  function dateDivider(ts) {
    const el = document.createElement("div");
    el.className = "date-divider";
    el.innerHTML = "<span></span>";
    el.firstChild.textContent = dayLabel(ts);
    return el;
  }

  function renderSnapshot(st, snap) {
    /* [任务二·分账] 布局/渲染段：窗口切片+view.render 主线程耗时。 */
    const _t = (typeof performance !== "undefined") ? performance.now() : 0;
    const v = viewOf(st);
    st._dirty = null;                 // 结构重建：作废尚未落地的增量刷新
    const total = snap.order.length;
    const start = winStartOf(st, total);
    markDates(snap);
    const win = snap.order.slice(start);
    v.render(win, revGetter(snap));
    v.paintOlder();
    v.paintStatus();
    // [5715 · 性能] 思考渲染器的缓存只留**当前还挂着的节点**（防持有旧元素）
    // [有界挂载·任务二] 「还挂着」＝挂载区间内（窗口外的随行释放一起放）
    const _m = (typeof v._mounted === "function") ? v._mounted() : null;
    _thinkRenderer.prune(_m
      ? new Set(snap.order.slice(_m.lo, _m.hi))
      : new Set(snap.order));
    st.renderedOrder = snap.order;
    if (typeof window !== "undefined" && window.__PERF_SEG) {
      const s = (window.__PERF_SEG.render = window.__PERF_SEG.render
        || { ms: 0, calls: 0 });
      s.ms += performance.now() - _t; s.calls++;
    }
    /* [任务三·合源] 解闩判据＝实际可见正文（与探针同口径）：.flow-view-column
       内 .flow-user-bubble/.msg 非空 且 与滚动视口相交，命中后双帧解闩。
       检测整体**不驻渲染路径**：首个快照 arm 一次，之后 150ms 节流自查
       ——IntersectionObserver 异步判相交（getBoundingClientRect 逐行同步
       查会强制 layout，插进流式渲染每快照都付主线程布局钱——实测 P50
       回退来源），文本复查补「先相交、后填字」的时序缺口；
       10s 自查自停（全局 8s 兜底在 api.js）。 */
    if (!st._readableArmed && typeof IntersectionObserver === "function"
        && typeof document !== "undefined") {
      st._readableArmed = true;
      try {
        const sc = document.querySelector(".flow-view-scroll, .flow-view");
        const chk = () => {
          if (st._readableMarked) return true;
          const c = document.querySelector(".flow-view-column");
          if (!c) return false;
          const rows = c.querySelectorAll(".flow-user-bubble, .msg");
          /* 只盯末尾 ≤3 个候选行——新开卡视口恒在尾部，虚拟化卸载不
             拖累相交账（曾全行 observe ⇒ 每帧重算，A 臂 +~150ms） */
          for (let i = Math.max(0, rows.length - 3); i < rows.length; i++) {
            st._readableIO.observe(rows[i]);
            const el = rows[i];
            if (el.__ioSeen && (el.textContent || "").trim()) {
              st._readableMarked = true;
              if (typeof requestAnimationFrame === "function") {
                requestAnimationFrame(() =>
                  requestAnimationFrame(() => API.markReadable()));
              } else { API.markReadable(); }
              return true;
            }
          }
          return false;
        };
        st._readableIO = new IntersectionObserver((ents) => {
          for (const e of ents) { if (e.isIntersecting) e.target.__ioSeen = true; }
          chk();
        }, sc ? { root: sc } : undefined);
        const iv = setInterval(() => {
          try { if (chk()) { clearInterval(iv); st._readableIO.disconnect(); st._readableIO = null; } }
          catch (_) { /* 单拍失败下拍再试 */ }
        }, 150);
        setTimeout(() => {
          clearInterval(iv);
          if (st._readableIO) { try { st._readableIO.disconnect(); } catch (_) { } st._readableIO = null; }
        }, 10000);
      } catch (e) { /* 量不出时靠 8s 兜底放行——不阻断渲染 */ }
    }
    logInfo("[flow-render] snapshot(" + win.length + "/" + total + " nodes)");
  }

  /** 实时增量：结构没变（order 引用未变）⇒ 只换受影响那一行。
      [5702 · C-1] 内容更新按**帧**合并（dsh `publication:"animation-frame"`）：
      逐字流一帧一条，若每条都重渲染 Markdown，主线程会被打满、观感「一顿一顿」。
      同一帧内多次更新只落一次——这是「流畅」的来源。 */
  function renderAffected(st, node) {
    if (!st || !st.asm) return;
    const snap = st.asm.snapshot();
    if (st.renderedOrder !== snap.order) { renderSnapshot(st, snap); return; }
    if (!node) return;
    /* [5715 · 性能] 节点下标**随快照缓存**（原来每帧 order.indexOf(key)＝O(n)：
       一张卡 n 个节点、每帧来一次 ⇒ O(n²) 的纯查找开销，白白吃掉主线程）。 */
    if (st._orderRef !== snap.order) {
      st._orderRef = snap.order;
      st._orderIndex = new Map();
      for (let i = 0; i < snap.order.length; i++) st._orderIndex.set(snap.order[i], i);
    }
    const idx = st._orderIndex.get(node.key);
    if (idx == null || idx < 0) return;
    if (idx < (st.winStart || 0)) return;     // 窗口之上：不进 DOM
    if (!st._dirty) st._dirty = new Map();
    st._dirty.set(node.key, node.rev || 0);
    if (st._raf) return;
    const flush = () => {
      st._raf = null;
      const dirty = st._dirty || new Map();
      st._dirty = null;
      const v = viewOf(st);
      /* [5715 · 性能] 同一节点的**重渲染最小间隔**（100ms）：
         直播时正文逐帧到，行里含**累积全文**且正文要**重跑 Markdown 解析**
         ⇒ 每帧全量重渲 ⇒ 一次长回复 N 帧就是 O(N²) 的写入与解析 ⇒ 主线程被吃满。
         （思考块已改为增量追加，见 esm/flow/think-stream.js；正文是 Markdown
         不能追加，只能节流。）
         ★ 被节流掉的帧**不丢**：留在 _dirty 里，稍后再来一次 ⇒ 最终文本一定落地。 */
      const again = new Map();
      for (const [k, rev] of dirty) {
        if (!_renderGate.allow(k)) { again.set(k, rev); continue; }
        v.refresh(k, rev);
      }
      v.paintStatus();
      if (again.size) {
        st._dirty = again;         // 保留待刷（不丢最终文本）
        schedule();
      }
    };
    const schedule = () => {
      st._raf = (typeof requestAnimationFrame === "function")
        ? requestAnimationFrame(flush)
        : setTimeout(flush, 16);
    };
    schedule();
  }

  /* ==================================================================
     四、装配入口
     ================================================================== */

  /** SSE 帧 → 落盘记录形态（装配器只认一种记录）。
      内存 journal 帧带 pair_id/turn 两个锚（event_stream._attach_anchors），
      落盘七键叫 run_id/round——**这里只做形翻译，不做语义加工**；
      另打 ns="live"：落盘 seq 与 journal seq 是两套计数空间，去重必须隔离。 */
  function frameToRecord(frame) {
    return {
      ns: "live",
      seq: frame && frame.seq,
      run_id: String((frame && frame.pair_id) || ""),
      round: Number((frame && frame.turn) || 0) || 0,
      type: (frame && frame.type) || "",
      data: (frame && frame.data) || {},
      model: (frame && frame.model) || "",
      /* [对话界面商业化 2026-10-17] 帧时间：后端 emit 的 ts 是秒级 float，
         统一折成 ISO 串——与落盘记录同一形态，刷新前后渲染走同一条路径。 */
      ts: frame && frame.ts
        ? (typeof frame.ts === "number" ? new Date(frame.ts * 1000).toISOString() : String(frame.ts))
        : "",
    };
  }

  /** 取/建「某张卡自己的会话」。**不再 stop() 踢人**：切走的卡保留自己的
      装配器/组视图/画板/事件流句柄，后台照写自己那份（T1）。 */
  function ensureRun(wid, cid) {
    const key = skey(wid, cid);
    let st = sessions.get(key);
    if (st) return st;
    st = {
      wid, cid, key,
      /* [P28 · 连接预算 2026-10-26] **一条** SSE 带两路**（过程帧 + 逐字帧）：
         帧顶层的 ``ch`` 标记区分（"e"＝过程事件 / "t"＝逐字）。
         改前是两条（es ＝ /stream、esT ＝ /tokens）⇒ 每张卡占 2 条连接 ⇒
         切 3 张卡就打满浏览器同源 6 条上限 ⇒ 普通请求排队 ⇒ 报「网络错误」。 */
      es: null,
      board: null,              // 本会话画板（.msgs）；未激活时游离
      scrollTop: 0,             // 切走时的滚动位置（切回恢复）
      lastUsed: Date.now(),     // [T3] 最近使用时刻（LRU/静默超时判据）
      busy: false,              // [T3] 本轮在跑（start→resync/stop 之间）——在跑卡永不释放
      asm: createAssembler(), view: null, liveRunId: "", settled: false,
      _epochSync: false,          // [死游标 resync] 落盘重建进行中（epochResync 闸）
      /* [对话流照抄 dsh v3] 扁平节点表的分页窗口与「上一帧的 order 引用」：
         winStart      = 窗口起始**节点下标**
         renderedOrder = 上次落位时的 order 数组引用（引用未变＝结构未变）
         turnStart     = 本轮开始时刻（运行条 15s 时钟的锚） */
      winStart: null, renderedOrder: null, turnStart: null,
      fallbackUsed: false, esDead: false, lastSeq: 0, lastTokenSeq: 0,
      /* [T5 2026-10-16] 两套 seq 分家，**严禁互写**：
         lastSeq   = 内存 journal seq（SSE 续传游标；event_stream._seq_counters，重启归零）
         diskSeq   = 已见的最大**落盘** events seq（event_log 从文件尾 +1 续号，重启不归零）
         pullSeq   = pullUserBubble 的增量游标（**落盘空间**；初值播种自 diskSeq） */
      diskSeq: 0, pullSeq: null,
    };
    sessions.set(key, st);
    return st;
  }

  /** 激活某会话：把它的画板挂到 #chatArea，并把上一个会话的画板摘下为游离节点
      （装配状态、组视图、滚动位置全留——不重建）。**同步执行**：点下去画板立刻翻页。 */
  function activate(wid, cid) {
    const prevKey = activeKey;
    const key = skey(wid, cid);
    const st = ensureRun(wid, cid);
    const ca = chatEl();
    if (activeKey === key) {
      // 已是当前会话：确保画板在位（首帧/状态重建后可能尚未挂）
      if (ca && st.board && st.board.parentNode !== ca) ca.appendChild(st.board);
      st.lastUsed = Date.now();
      return st;
    }
    if (activeKey) {
      const prev = sessions.get(activeKey);
      if (prev && prev.board) {
        /* [滚动位置 · 视图独占 2026-11-20 · 性能批次一]
           真正的滚动容器是**视图里的 .flow-view-scroll**（overflow-y:auto）；
           #chatArea（.chat）是 overflow:hidden 的画框 ⇒ 读它的 scrollTop
           恒为 0 ⇒ 改前「记下滚动位置 / 切回恢复」**一直是 no-op**
           （热切回对话跳回顶部）。现在由视图自己存取。
           注：读 scrollTop 在布局干净时是零成本（不会强制重排）。 */
        if (prev.view && typeof prev.view.getScrollTop === "function") {
          prev.scrollTop = prev.view.getScrollTop();
        } else if (ca) {
          prev.scrollTop = ca.scrollTop;
        }
        if (prev.board.parentNode) prev.board.parentNode.removeChild(prev.board);   // 摘下
      }
    }
    /* [连接上限 2026-10-22 · 实测「连续切三次卡必报网络错误」]
       浏览器同域 HTTP/1.1 只有 **6 条**连接，而每张卡占 **2 条** SSE
       （`/stream` ＋ `/tokens`）。切 3 张卡就 6 条占满 ⇒ 第 3 次切卡的普通请求
       （getCard / timeline）根本拿不到连接 ⇒ fetch 抛 TypeError ⇒ 弹「网络错误」。
       之前 stopES 只关**自己这张**，别的卡的两条流一直挂着不关。
       ⇒ 切卡时把**其他会话**的 SSE 全关掉，只留当前这张：
         · 左栏「运行中」走 /api/nav/running 轮询，不依赖 SSE，转圈不受影响；
         · 切回来时 replayTrace 按 lastSeq 断点续传，不丢帧。 */
    for (const [otherKey, otherSt] of sessions) {
      if (otherKey !== key) stopES(otherSt);
    }
    const board = boardOf(st);
    if (ca) {
      // #chatArea 只承载当前会话的画板：游离画板不进文档流（不变量 1）
      for (const ch of Array.from(ca.children)) if (ch !== board) ca.removeChild(ch);
      ca.appendChild(board);
      /* [滚动位置 · 视图独占 2026-11-20] 切回恢复：交给**视图**（它知道
         滚动容器是 .flow-view-scroll，不是 #chatArea）。
         画板刚重新挂回文档 ⇒ 布局失效 ⇒ 视图内部读一次 scrollHeight 是
         必要的（且只此一次）；改前这里是 `void ca.scrollHeight` —— 对着
         **画框**读高度，白白强制一次整棵画板的排版。 */
      if (st.view && typeof st.view.restoreScrollTop === "function") {
        st.view.restoreScrollTop(st.scrollTop || 0);
      } else {
        void ca.scrollHeight;                 // 兜底：无视图时按老口径
        ca.scrollTop = st.scrollTop || 0;
      }
    }
    activeKey = key;
    st.lastUsed = Date.now();
    // 换卡（prevKey 非空且不同）：整块淡入，明确「这是另一张卡」
    if (prevKey && st.view && typeof st.view.playEnter === "function") st.view.playEnter();
    return st;
  }

  /** 取某会话的内容列（供 workspace 把系统行写进**该卡自己的**容器）。
      [对话流照抄 dsh v3] 返回的是视图的**节点列**（.flow-view-column），
      系统行因此落在对话流内部、而不是对话流外面。
      缺 cardId 时回落当前会话。 */
  function board(wid, cid) {
    if (wid && cid) return viewOf(ensureRun(wid, cid)).columnEl;
    const st = activeKey ? sessions.get(activeKey) : null;
    return st ? viewOf(st).columnEl : null;
  }

  /* ==================================================================
     [画板四机制 T3 2026-10-16] 常驻与释放
     —— 加载过的画板留内存；切换＝挂上/摘下（activate），**不重建** ⇒ 切回即时、滚动位置还在。
        释放＝静默超时 ＋ LRU 硬上限。
        **铁律：当前在看的不释放；有任务在跑的不释放。**
        释放只丢 DOM ＋ 装配状态；数据在 timeline（不变量 10），切回按 timeline 重建（兜底）。
     ================================================================== */

  /** 有任务在跑：本轮在飞（busy）或事件流还开着——二者任一即视为在跑。
      [P28] 合并成一条 SSE 后只需看 st.es。 */
  function isBusy(st) {
    return !!st && (!!st.busy || !!st.es);
  }

  /** 释放一个会话：只丢 DOM ＋ 装配状态，不丢数据。铁律两道闸都在这里。 */
  function releaseSession(key) {
    const st = sessions.get(key);
    if (!st) return false;
    if (key === activeKey) return false;   // 当前在看：永不释放
    if (isBusy(st)) return false;          // 有任务在跑：永不释放
    stopES(st);
    _cancelSettle(st);                     // 待收口的去抖定时器一并作废（不留悬空回调）
    if (st.board && st.board.parentNode) st.board.parentNode.removeChild(st.board);
    sessions.delete(key);
    logInfo("[flow-board] release " + key);
    return true;
  }

  /** 释放扫描：① 静默超时（**已关闭**：idleReleaseMs=0 时不启用）② 硬上限（LRU，最旧先丢）。返回扫描后的常驻数。 */
  function sweepSessions() {
    const now = Date.now();
    /* [治「切回还要重载」· 2026-10-24] 时间闸只在 idleReleaseMs>0 时启用。
       0 ＝关闭（用户裁定：不按时间释放，只按内存封顶）。
       保留这个分支是为了：① 现场可用 window.__FLOW_BOARD__.idleReleaseMs 临时开启；
       ② 老配置/调试时能改回来；③ 语义不变，删了反而看不出历史。 */
    if (BOARD_CFG.idleReleaseMs > 0) {
      for (const [key, st] of Array.from(sessions)) {
        if (key === activeKey || isBusy(st)) continue;
        if (now - (st.lastUsed || 0) >= BOARD_CFG.idleReleaseMs) releaseSession(key);
      }
    }
    let over = sessions.size - BOARD_CFG.residentMax;
    if (over > 0) {
      const idle = Array.from(sessions.keys())
        .filter((k) => k !== activeKey && !isBusy(sessions.get(k)))
        .sort((a, b) => (sessions.get(a).lastUsed || 0) - (sessions.get(b).lastUsed || 0));
      for (const k of idle) {
        if (over <= 0) break;
        if (releaseSession(k)) over--;
      }
    }
    return sessions.size;
  }

  /* 扫描定时器。Node/jsdom 下 setInterval 返回 Timeout（有 unref）——unref 掉，
     免得取证脚本被这个「永不清理」的定时器吊住不退出；浏览器返回数字、无 unref，照常跑。 */
  const _sweepTimer = setInterval(sweepSessions, Math.max(50, BOARD_CFG.sweepMs));
  if (_sweepTimer && typeof _sweepTimer.unref === "function") _sweepTimer.unref();

  /** 实时帧入装配：applyRecord → 只 upsert 受影响组。
      装配器**全程同一个实例**（不是每轮换一个）：重建走 rebuild()（清空后重灌），
      增量走 applyRecord()；两者共用一套去重与到达序。
      结算（resync）后置 settled：此后到达的实时帧一律不收——否则重建后的
      落盘记录与迟到帧会在同一组里长出重复行（实测已踩，见 pullUserBubble 注）。 */
  function applyLiveFrame(st, frame) {
    if (st.settled) return;
    const rec = frameToRecord(frame);
    if (!rec.type) return;
    /* [运行态单一真相源 2026-10-21] turn_end 是**运行态专用**帧（后端回合 finally
       无条件发一次），它不承载任何可展示内容——不进装配器，否则会话流里会多出
       一行谁都看不懂的「turn_end」。它的用途只有 _observeRunFrame 那一条。 */
    if (rec.type === "turn_end") return;
    if (rec.run_id) st.liveRunId = rec.run_id;
    const node = st.asm.applyRecord(rec);
    renderAffected(st, node);
  }

  /** 乐观上屏（T1）：点发送瞬间把用户气泡落进扁平表，不等 POST/timeline。 */
  let _localSeq = 0;
  function optimisticUser(wid, cid, content) {
    const st = ensureRun(wid, cid);
    const localKey = "u" + (++_localSeq);
    const node = st.asm.applyRecord({
      ns: "local", seq: 0, local_key: localKey, type: "user_message",
      run_id: "", round: 0, data: { content: String(content == null ? "" : content) }, model: "",
    });
    renderAffected(st, node);
    return localKey;
  }

  /** 发送失败回退：撤下未被认领的本地轮（幽灵气泡不留在屏上）。 */
  function dropOptimisticUser(wid, cid) {
    const st = ensureRun(wid, cid);
    if (st.asm.dropLocal()) renderSnapshot(st, st.asm.snapshot());
  }

  /* ==================================================================
     [刷新快照 2026-11-09 · 用户令「加载进内存的东西不要轻易释放」]
     —— sessionStorage 存每卡的尾部窗口快照（刷新生效、关标签页才清）。
        刷新时先贴快照（秒出、无骨架等待），**后台仍拉 tail 权威窗口**：
        · timeline 永不回传 revoke 记录 ⇒ 增量追新会漏掉改史，快照追新不可信；
        · 所以快照只做「第一帧」，权威数据到手后有差异才重渲——
          正确性不变、网络成本不变，消掉的只是「白等」体感。
        · 拉取失败：保留快照画面（同一数据源的旧态），不再落空屏。
     ================================================================== */
  const SNAP_PREFIX = "flowsnap.v1:";
  const SNAP_BUDGET = 2.5 * 1024 * 1024;   // 单卡快照字节预算（tool_result 单条可达数 MB）

  function _snapKey(wid, cid) { return SNAP_PREFIX + wid + ":" + cid; }

  function _snapLoad(wid, cid) {
    try {
      const raw = sessionStorage.getItem(_snapKey(wid, cid));
      if (!raw) return null;
      const o = JSON.parse(raw);
      return (o && Array.isArray(o.items) && o.items.length) ? o : null;
    } catch (e) { return null; }
  }

  function _snapSave(st, wid, cid, items) {
    try {
      if (!items || !items.length) return;
      // 从尾部往前收，收满字节预算为止——宁可少存，也不塞爆 sessionStorage
      const kept = [];
      let bytes = 0;
      for (let i = items.length - 1; i >= 0; i--) {
        let s;
        try { s = JSON.stringify(items[i]); } catch (e) { continue; }
        bytes += s.length;
        if (bytes > SNAP_BUDGET) break;
        kept.push(items[i]);
      }
      if (!kept.length) return;
      kept.reverse();
      const trimmed = kept.length < items.length;
      // first_seq 锚定留存片的**首条**（before= 翻页从它往更早走，不重不漏）；
      // 截过 ⇒ 前方必有内容 ⇒ has_earlier 强制真。
      const firstSeq = trimmed ? (kept[0].seq || 0) : (st.firstSeq || kept[0].seq || 0);
      const payload = JSON.stringify({
        v: 1, first_seq: firstSeq,
        has_earlier: trimmed || !!st.hasEarlier,
        items: kept,
      });
      try {
        sessionStorage.setItem(_snapKey(wid, cid), payload);
      } catch (e) {
        // 配额爆 → 清掉其他卡的快照（本卡的算最新的一页）再写一次
        for (let i = sessionStorage.length - 1; i >= 0; i--) {
          const k = sessionStorage.key(i);
          if (k && k.indexOf(SNAP_PREFIX) === 0 && k !== _snapKey(wid, cid)) {
            try { sessionStorage.removeItem(k); } catch (e2) {}
          }
        }
        try { sessionStorage.setItem(_snapKey(wid, cid), payload); } catch (e3) {}
      }
    } catch (e) {}
  }

  /** 刷新/换卡恢复：快照先贴 → 后台 tail 权威窗口 → 有差异才重渲。
      ★ 断 timeline 时保留快照画面（同源旧态），不落空屏。
      [取消 2026-11-20] opts.signal：切卡时把**这条卡的**时序拉取真取消
      （改前旧请求一直飞着，占连接、回来还要装配一遍没人看的卡）。 */
  async function replayTrace(wid, cid, opts) {
    // [T1] 前台「打开/换卡恢复」＝激活该卡画板（open() 已先行同步 activate，此处幂等）。
    // 后台结算回流走 resync()——**不激活**，结果落该卡自己的（可能游离的）画板（§五.5）。
    const st = activate(wid, cid);
    stopES(st);
    /* [5715 · 修] 骨架必须在**任何**结局下收起：原来 markLoaded 只在末尾调，
       fetchTimeline 抛错 ⇒ 骨架永久停留（用户看到"一直在加载"却什么也没发生）。 */
    try {
      const saved = _snapLoad(wid, cid);
      if (saved) {
        st.firstSeq = saved.first_seq || 0;
        st.hasEarlier = !!saved.has_earlier;
        st.loadedItems = saved.items;
        st.asmEpoch = (st.asmEpoch || 0) + 1;
        renderSnapshot(st, st.asm.rebuild(saved.items));
        if (st.view && typeof st.view.markLoaded === "function") st.view.markLoaded();
      }
      // [对话流分页 2026-10-20] 首次只拉尾部 initialEvents 条（不是全量）。
      // 全量时 card_004 要装配 1185 个节点、打开耗 2.8 秒 CPU；尾部 400 条约 200 节点。
      const signal = opts && opts.signal;
      if (signal && signal.aborted) return;      // 切卡了 ⇒ 这一轮不必再跑
      const items = await fetchTimeline(st, wid, cid, undefined,
        { tail: BOARD_CFG.initialEvents, signal, silent: true });
      if (signal && signal.aborted) return;
      if (items === null) return { ok: false, hasSnapshot: !!saved };
      st.loadedItems = items;
      /* [切卡零重建 2026-10-21 · 用户令「最近对话都在内存态」] 成功加载一次就打标记：
         切回这张卡时直接用内存里的画板（零网络、零装配），不再重拉 400 条事件。 */
      st.loadedOnce = true;
      // 快照已上屏时：末条 seq 与条数都没变 ⇒ 权威窗口与快照同貌 ⇒ 不重渲（零闪烁）
      let sameView = false;
      if (saved && saved.items.length === items.length && items.length) {
        const a = saved.items[saved.items.length - 1], b = items[items.length - 1];
        sameView = (a && a.seq) === (b && b.seq);
      }
      if (!saved || !sameView) { st.asmEpoch = (st.asmEpoch || 0) + 1; renderSnapshot(st, st.asm.rebuild(items)); }
      _snapSave(st, wid, cid, items);
      return { ok: true };
    } finally {
      if (!opts?.signal?.aborted && typeof st.view?.markLoaded === "function") st.view.markLoaded();
    }
  }

  /** 已落盘会话的增量投影。数据源可直接提供标准事件，仍走同一装配与视图。 */
  function applyStoredTimeline(wid, cid, records) {
    const st = ensureRun(wid, cid);
    let updated = false;
    for (const record of records) {
      if (record.seq <= (st.storedSeq ?? -1)) continue;
      st.asm.applyRecord(record);
      st.storedSeq = record.seq;
      updated = true;
    }
    if (updated || !st.loadedOnce) renderSnapshot(st, st.asm.snapshot());
    st.loadedOnce = true;
    viewOf(st).markLoaded();
  }

  /** 结算后回流：与刷新同一条路（唯一数据源仍是 timeline）。
      POST 返回＝本轮事件已全部落盘，此刻拉 timeline 必然含 assistant_text。
      返回 {ok, done}：done＝最后一轮已出现 assistant 节点或 done/error 收口
      （workspace 的断线自愈轮询据此判「已结算」，不再读 /session 数条数）。

      〔P24 · 2026-10-26 · 治「切卡卡死／请求超时」〕**先判「实时表已完整」再决定要不要拉落盘**。
      原来是无条件**先拉全量** timeline：
        · 大卡的全量是「每卡一份事件文件」——实测 card_021：**8277 条 / 109.5MB**，
          生产上服务端要 **20~32 秒**（IO 忙时；本地空载 3 秒）；
        · 客户端 15 秒超时 ⇒ 弹「请求超时」⇒ **拉取被 abort** ⇒ 内存态**建不起来**
          ⇒ 切回来还要重拉 ⇒ 用户观感就是「内存态被释放了」⇒ 整页卡住只能刷新；
        · 那 20~32 秒还抢 GIL ⇒ 同期所有请求排队（实测 nav/version 2.7s、rule 2.7s、
          unread 3.0s，连带 tail=400 都被拖成 13.8s）。
      而绝大多数情况下 SSE 已经把 done/error 帧送全了（liveComplete）⇒ **根本不需要拉**。
      ⇒ 现在：liveComplete ⇒ **零请求**；否则拉**尾部窗口**（与打开卡同一条路、同口径），
        **不用全量**（全量是「刷新整页」的活）。 */
  async function resync(wid, cid, opts = {}) {
    const st = ensureRun(wid, cid);
    // [5702 · 2026-10-20] 实时表**已完整**（SSE 活着且已收到 done/error）⇒ 不重建。
    //   重建会把运行中按轮分开的 assistant 节点抹成落盘的一条（后端每 run 只落一条
    //   assistant_text）——文本不丢但结构塌陷。只有「流断了 / 实时没收到收口」才重建。
    const liveSnap = st.asm.snapshot();
    const liveComplete = !st.esDead && liveSnap.order.some((k) => {
      const n = liveSnap.nodes.get(k);
      return n && n.ns === "live" && (!opts.runId || n.run_id === opts.runId)
        && (n.type === "done" || n.type === "error");
    });
    let items = null;
    let snap = liveSnap;
    if (!liveComplete) {
      // 实时没送全 ⇒ 去落盘取**尾部窗口**（与打开卡同款），不拉全量。
      items = await fetchTimeline(st, wid, cid, undefined, { tail: BOARD_CFG.initialEvents });
      if (items !== null) {
        st.loadedItems = items;
        st.asmEpoch = (st.asmEpoch || 0) + 1;
        snap = st.asm.rebuild(items);
        _snapSave(st, wid, cid, items);
      } else {
        // 请求期间实时流仍可能上屏，读取失败要保留当前画板。
        snap = st.asm.snapshot();
      }
    }
    st.settled = !opts.follow;   // 常驻订阅继续接收独立会话的后续事件。
    renderSnapshot(st, snap);
    if (st.view && typeof st.view.markLoaded === "function") st.view.markLoaded();
    setRunning(wid, cid, false); // 结算＝本轮结束（运行条收、主键回发送态）
    // 收口判据：本轮已出现 assistant 节点，或已见 done/error
    const done = snap.order.some((k) => {
      const n = snap.nodes.get(k);
      return n && (n.kind === "assistant" || n.type === "done" || n.type === "error");
    });
    // ok＝「这一轮的数据已经到位」：实时表已完整时**没有发请求**，也算到位。
    return { ok: items !== null || liveComplete, done, runId: st.liveRunId };
  }

  /** 拉 timeline。`from` 省略＝全量（刷新/结算）；给值＝只取 seq>=from 的增量（T5）。
      ★ 无论全量还是增量，都把本次 items 的**末条 seq** 记进 `st.diskSeq`（落盘水位）——
      这是增量游标唯一的播种源；**绝不与 `st.lastSeq`（内存 journal seq）互写**。 */
  async function fetchTimeline(st, wid, cid, from, opts) {
    try {
      /* [席位会话] cid＝会话键（card 或 card@N）：URL 路径取真卡号、
         时序按 session 参数分账。 */
      const real = String(cid).split("@")[0];
      /* [窄投影 2026-11-21 · 性能批次二] view=brief：折叠类事件的重字段
         只回预览（折叠渲染零可见变化），展开时按 seq 走 timeline/event
         按需补全文。旧后端忽略此参照常回全文 ⇒ 前端无 _brief 标记、
         沿旧路径出图（兼容语义不变）。 */
      /* [任务二收尾·迟到回包] ``opts._epoch``＝发起时的装配世代；响应落地时
         世代已变（会话重建/换绑）⇒ **游标也不许写**（旧页 first_seq 会盖掉
         新世代的游标）。省略 _epoch 的调用方按原语义直写。 */
      const epoch = opts && opts._epoch;
      const o = Object.assign({}, opts || {}, { session: cid, view: "brief" });
      delete o._epoch;
      const resp = await API.getTimeline(wid, real, from, o);
      if (o.signal?.aborted || !Array.isArray(resp?.items)) return null;
      const epochOk = epoch === undefined
        || (st && (st.asmEpoch || 0) === epoch);
      const items = resp.items;
      if (st && items.length && epochOk) {
        /* [2026-11-07 · 写乱序] items 现按 (ts,seq) 时间序排——末条是「最新」
           但未必是最大 seq（晚写的事件拿大号）。游标语义＝「已见最大落盘号」，
           取全表最大值，否则增量拉取会漏掉刚乱序落盘的高号记录。 */
        let mx = 0;
        for (const x of items) { const s = (x && x.seq) || 0; if (s > mx) mx = s; }
        st.diskSeq = Math.max(st.diskSeq || 0, mx);
      }
      /* [对话流分页 2026-10-20] 窗口边界记在会话状态上：
           hasEarlier — 后端是否还有更早的（决定「加载更早」是否可用）
           firstSeq   — 已加载的最早 seq（下次 before 的锚点） */
      if (st && resp && epochOk) {
        st.hasEarlier = !!resp.has_earlier;
        if (typeof resp.first_seq === "number" && resp.first_seq > 0) st.firstSeq = resp.first_seq;
      }
      return items;
    } catch (e) {
      return null;     // 拉不到＝没有数据源，如实空屏（不兜底、不静默保留旧 DOM）
    }
  }

  /** 乐观上屏的对账（T1）：把 timeline 里已落盘的 user_message 灌进装配器——
      pending 节点按内容**原地升级**（不新增节点、不出双气泡），其余记录去重跳过。
      ★ 只补这一类记录，**不整表重建**：整表 rebuild 会抹掉并行的实时帧
        （ns="live"），本轮过程行会闪没。 */
  async function pullUserBubble(wid, cid) {
    const st = ensureRun(wid, cid);
    /* [T5 2026-10-16] 增量游标播种：取「会话已见的落盘水位」与既有游标的较大者。
       ★ 任务书 §六 T5 原写「初值＝`st.lastSeq`」——那是**内存 journal seq**，与 /timeline
         的落盘 seq 是两个空间（journal 重启归零、落盘从文件尾续号），用它当起点会
         ①首次（lastSeq 常为 0）仍是整卡全量拉；②同进程第二轮起 lastSeq 可能大于落盘
         seq ⇒ 拉取返回空、**漏掉要找的那条 user_message**。故改用 `st.diskSeq`。
         详见 `_画板四机制_T5_施工回报_20261016.md`。 */
    st.pullSeq = Math.max(st.pullSeq || 0, st.diskSeq || 0);
    for (let i = 0; i < 6; i++) {
      // 每次循环只拉游标**之后**的新记录：首拉通常只有本条 user_message 一两条，
      // 不再是整卡历史（P6）。6×500ms 循环保留＝SSE 断连时的对账兜底。
      const items = await fetchTimeline(st, wid, cid, st.pullSeq);
      if (items === null) return false;
      // 游标推进：取本次 items 的**最大** seq（时间序排后末条未必最大号）
      if (items.length) {
        for (const x of items) {
          const s = (x && x.seq) || 0;
          if (s > st.pullSeq) st.pullSeq = s;
        }
      }
      let confirmed = false;
      for (const rec of items) {
        if (!rec || rec.type !== "user_message") continue;
        const node = st.asm.applyRecord(Object.assign({ ns: "disk" }, rec));
        renderAffected(st, node);
        if (node && node.kind === "user" && !node.pending) confirmed = true;
      }
      if (confirmed) return true;
      await new Promise((r) => setTimeout(r, 500));
    }
    return false;
  }

  /* ==================================================================
     五、逐字流：/tokens 帧 → 装配器（dsh `assistant/chunk` 语义）
     —— 正文按 run:round 累积进**同一个** assistant 节点；轮界只换轮次、
        **不清字**；渲染走统一节点渲染器（workspace 注入的 assistant 渲染器）。
        旧「旁挂 live 气泡 ＋ 100ms 定时重排 ＋ round_start 清字」整段退役：
        它正是「中间轮文字被吞 / 流式与落盘两套数据」的根因。
     ================================================================== */

  function onTokenFrame(st, evt) {
    if (evt && typeof evt.seq === "number" && evt.seq > st.lastTokenSeq) st.lastTokenSeq = evt.seq;
    const type = (evt && evt.type) || "";
    if (!type) return;
    /* [5702 · C-1] 轮界帧只更新轮锚（后端 emit 已写），**不再清字**——清字是
       「中间轮文字被吞」的直接原因。正文/思考增量统一走装配器：
       按 run:round 累积进同一个 assistant 节点（dsh assistant/chunk 语义）。 */
    if (type === "run_start" || type === "round_start") return;
    if (type === "content_chunk" || type === "reasoning_chunk") {
      applyLiveFrame(st, evt);
    }
  }

  /* ==================================================================
     六、流启停
     ================================================================== */

  function stopES(st) {
    if (!st) return;
    /* [P28] 合并成一条 SSE 后只有 st.es（过程帧与逐字帧同一条连接）。 */
    if (st.es) { try { st.es.close(); } catch (e) { /* noop */ } st.es = null; }
  }

  /** 收流：只关两路 SSE，**保留渲染状态**（装配器 ＋ 节点座位 ＋ DOM 归属）。
      [T1] 换卡不再经过这里——会话表按 (wid,cid) 各留一份状态，
      「摘下画板」由 activate() 负责；本函数只管停流。可传 (wid,cid) 精确停某会话；
      不传＝停当前会话（向后兼容既有调用点）。 */
  function stop(wid, cid) {
    if (wid && cid) {
      const st = sessions.get(skey(wid, cid));
      if (st) { stopES(st); setRunning(wid, cid, false); }
      return;
    }
    const st = activeKey ? sessions.get(activeKey) : null;
    if (st) { stopES(st); setRunning(st.wid, st.cid, false); }
  }

  /* ══════════════════════════════════════════════════════════════════
     [运行态单一真相源 2026-10-21] 运行态改由**事件流**驱动，宿主只做投影。

     改前的三条病根（用户报的「对话结束页面还在运行中，必须刷新才变完成态」）：
       ① 两套状态单向同步：`workspace.sessionState.running`（UI 唯一读点）与
          本文件的 `st.busy`；只有 workspace→stream，stream 从不回写。
       ② 清除只挂在 send 链上：`setRunState(false)` 只在 POST 成功/失败收口与
          doStop 里调用。**自动续轮、卡间消息调起、刷新接上的回合都不走 send()**
          ⇒ 这些回合结束时没有人清运行态，永远停在 true。
       ③ done/error 帧不参与状态机：`es.onmessage` 只把帧丢给装配器落节点，
          从不据此收口——帧明明到了，状态却没人管。

     现在：run_start ⇒ 起；done / error / turn_end ⇒ 收（400ms 去抖，窗口内来了
     下一轮 run_start 就不收）。收口经 `onRunChange` 回告宿主，宿主只更新自己那份
     投影（不再回写本模块）——单向、无环。宿主主动发起（send/doStop/切卡）仍走
     `setRunning(..., {fromHost:true})`，同样落到这一处，**状态只有一个写入口**。
     ══════════════════════════════════════════════════════════════════ */

  let _runListener = null;
  const _settleTimers = new Map();     // sessionKey → timer

  function _notifyRunChange(st, running) {
    if (typeof _runListener !== "function") return;
    try { _runListener(st.wid, st.cid, !!running); } catch (e) { /* 宿主异常不阻断流 */ }
  }

  function _cancelSettle(st) {
    const t = _settleTimers.get(st.key);
    if (t) { clearTimeout(t); _settleTimers.delete(st.key); }
  }

  /** 收口去抖：窗口内来了新轮的 run_start 就作废（见 BOARD_CFG.settleDebounceMs）。 */
  function _scheduleSettle(st) {
    _cancelSettle(st);
    const t = setTimeout(() => {
      _settleTimers.delete(st.key);
      if (!st.busy) return;
      setRunning(st.wid, st.cid, false, { fromStream: true });
    }, Math.max(0, BOARD_CFG.settleDebounceMs));
    if (t && typeof t.unref === "function") t.unref();
    _settleTimers.set(st.key, t);
  }

  /** 帧 → 运行态。这是「一轮在不在跑」的唯一判据来源。 */
  function _observeRunFrame(st, frame) {
    const t = (frame && frame.type) || "";
    if (t === "run_start") {
      _cancelSettle(st);
      setRunning(st.wid, st.cid, true, { fromStream: true });
      return;
    }
    if (t === "done" || t === "error" || t === "turn_end") _scheduleSettle(st);
  }

  /** 运行态：一条入口管「在跑卡不释放」「运行条」「主键两态」三处。 */
  function setRunning(wid, cid, running, opts) {
    const st = ensureRun(wid, cid);
    const next = !!running;
    const changed = st.busy !== next;
    st.busy = next;
    if (next) { st.turnStart = Date.now(); _cancelSettle(st); }
    const v = viewOf(st);
    v.setRunning(next);
    v.paintStatus();
    // 宿主主动发起（fromHost）不再回传，否则「宿主 → stream → 宿主」成环。
    if (changed && !(opts && opts.fromHost)) _notifyRunChange(st, next);
    return st;
  }

  /** [运行态＝后端事实 2026-10-22] 问一次「这张卡现在在不在跑」，按事实校正。
      事实源＝/api/nav/running（后端 progress 的 active 位，进程重启后为空＝如实）。
      拿不到就按「没在跑」——**事实源不可用时，不冒充运行中**（宁可少一个转圈，
      也不能把已结束的回合显示成在跑、把发送按钮锁死）。 */
  async function _syncRunningFromServer(st) {
    try {
      /* [任务三·合源] 走 API.getNavRunning——与 probeRunning 周期探测
         共用 call() 在途通道：冷开并发时两读合一。回包三态：
         null（查询失败）/完整（含空集）/部分缺失（coverage.missing）——
         本口只按命中**置真**，缺席不清除，三态天然安全。 */
      const d = await API.getNavRunning();
      const hit = (d && d.running ? d.running : []).some(
        (r) => r && r.work_id === st.wid && r.card_id === st.cid);
      if (hit) setRunning(st.wid, st.cid, true, { fromStream: true });
    } catch (e) { /* 保持归零 */ }
  }

  /** 事件流是否已断（供 workspace 的断线自愈判据：健康时**绝不**做整表重建）。 */
  function streamDead(wid, cid) {
    const st = sessions.get(skey(wid, cid));
    if (!st) return true;
    return !!st.esDead;
  }

  /** [切卡零重建 2026-10-21] 这张卡的画板是否已在内存里（切回时免重拉）。
      只认「成功加载过一次」——加载失败不打标记，下次还会重试。 */
  function isLoaded(wid, cid) {
    const st = sessions.get(skey(wid, cid));
    const hit = !!(st && st.loadedOnce && st.view);
    logInfo("[flow-board] " + (hit ? "hit " : "miss ") + skey(wid, cid));
    return hit;
  }

  /** [5702 · 2026-10-20] 某卡是否在跑（按卡查，供输入系统切卡时恢复运行态）。 */
  function sessionRunning(wid, cid) {
    const st = sessions.get(skey(wid, cid));
    return !!(st && st.busy);
  }

  /** [死游标·跨代际 2026-11-09] 服务端 resync 帧 ⇒ 画板从落盘重建。
      journal seq 进程代际间归零，lastSeq 记着上一代序号 ⇒ 不重锚的话
      下次 start() 仍是死游标、再触发一次 resync，永不自愈。
      settled 借作「重建窗口」闸：期间的 live 帧不入板（落盘已带）。 */
  async function epochResync(st) {
    if (st._epochSync) return;
    st._epochSync = true;
    const prevSettled = st.settled;
    st.settled = true;          // 重建窗口内所有 live 帧不入板
    st.lastSeq = 0;
    st.lastTokenSeq = 0;
    try {
      const items = await fetchTimeline(st, st.wid, st.cid,
        undefined, { tail: BOARD_CFG.initialEvents });
      if (items) { st.asmEpoch = (st.asmEpoch || 0) + 1; renderSnapshot(st, st.asm.rebuild(items)); }
    } finally {
      st._epochSync = false;
      st.settled = prevSettled; // 回合原本已结算 ⇒ 保持结算（迟到帧仍不收）
    }
  }

  /** 开始跟踪新一轮：**一条** SSE（过程帧 + 逐字帧合并）。
      过程帧（ch="e"）→ 装配器 → 受影响节点 upsert；
      逐字帧（ch="t"）→ 装配器（正文/思考增量，不走过程记录）。
      onFail 在事件流连不上时回调一次（降级保底）。 */
  function start(wid, cid, onFail, opts) {
    const st = ensureRun(wid, cid);
    const replayTokens = !!(opts && opts.replayTokens);   // [5702] 打开在跑的卡：回放本 run
    stopES(st);
    st.liveRunId = "";        // 新一轮：轮锚随 run_start 帧到达后才落
    st.settled = false;       // 解冻：上一轮的收口状态不带到这一轮
    st.esDead = false;
    st.fallbackUsed = false;
    /* [运行态＝后端事实 2026-10-22 · 用户令「这他妈的需要靠判断机制的吗？」]
       原来这里**无条件** setRunning(true)：只要 start() 被调用（刷新页面、切回
       这张卡、SSE 重连、接上一个早已结束的回合），就显示「回合中」；而收口只靠
       turn_end 帧 —— 帧没到（进程重启 / 断线 / 回合异常中断）就**永远**停在
       运行中，发送按钮一直禁用。
       运行态本来就是后端知道的事实（progress 的 active 位），不该由前端靠
       帧＋去抖＋兜底去推断。改为：先归零，再直接问后端「这张卡现在在不在跑」。 */
    setRunning(wid, cid, false, { fromStream: true });
    _syncRunningFromServer(st);
    try {
      /* [P28 · 连接预算 2026-10-26] **一条连接带两路**。
         病根：浏览器同源 HTTP/1.1 只有 **6 条**并发连接（不是我们设的，是
         HTTP/1.1＋浏览器的硬上限），而这里每张卡占 **2 条**（/stream ＋
         /tokens）⇒ 切 3 张卡就 6 条占满 ⇒ 第 3 次切卡的普通请求（getCard /
         timeline）根本拿不到连接 ⇒ fetch 抛 TypeError ⇒ 弹「网络错误」。
         ⇒ 后端把两条流合并成一条（?tokens=1），每帧带 ``ch`` 标记
         （"e"＝过程事件 / "t"＝逐字）⇒ 这里按 ch 分派，消费语义一字不改。
         两路各自的游标照旧独立（from＝过程、fromT＝逐字）⇒ 断点续传的恢复
         语义与改前**逐字一致**（不因合并而丢帧）。 */
      const sFrom = st.lastSeq > 0 ? st.lastSeq + 1 : 0;
      const tFrom = replayTokens ? 0 : (st.lastTokenSeq > 0 ? st.lastTokenSeq + 1 : 0);
      /* [席位会话] cid＝会话键：URL 路径取真卡号、流按 session 参数分账。 */
      const real = String(cid).split("@")[0];
      const es = new EventSource(
        `/api/works/${wid}/cards/${real}/stream?from=${sFrom}&fromT=${tFrom}&tokens=1`
        + `&session=${encodeURIComponent(cid)}`
        + `${replayTokens ? "&replay=1" : ""}`);
      st.es = es;
      es.onopen = () => {
        if (st.es !== es) return;
        if (st.esDead) _syncRunningFromServer(st);
        st.esDead = false;
        st.fallbackUsed = false;
      };
      es.onmessage = (m) => {
        if (st.es !== es) return;
        try {
          const frame = JSON.parse(m.data);
          // 逐字帧：走逐字上屏（**不进**过程装配器的记录通道）
          if (frame.ch === "t") { onTokenFrame(st, frame); return; }
          /* [死游标·跨代际 2026-11-09] 服务端判本游标来自上一代进程 ⇒
             画板走落盘重建（disk seq 跨重启单调，唯一权威历史源），
             双游标归零重锚新代际。借 settled 闸挡住重建窗口内的 live 帧
             （它们已在落盘尾部、重建自会带上）。 */
          if (frame.type === "resync") { epochResync(st); return; }
          if (typeof frame.seq === "number" && frame.seq > st.lastSeq) st.lastSeq = frame.seq;
          // [5702] 旧 finish(st)（live 槽收尾）已随旁路退役；done/error 由装配器落节点。
          // [运行态单一真相源 2026-10-21] 但**运行态**必须由帧推进——否则自动续轮/
          // 卡间调起/刷新接上的回合结束时，没有任何人把运行态收掉（病根②③）。
          _observeRunFrame(st, frame);
          applyLiveFrame(st, frame);
        } catch (e) { /* 单帧坏不致命 */ }
      };
      es.onerror = () => {
        if (st.es !== es) return;
        st.esDead = true;
        if (!st.fallbackUsed) {
          st.fallbackUsed = true;
          if (typeof onFail === "function") onFail();
        }
      };
    } catch (e) {
      st.esDead = true;
      if (!st.fallbackUsed && typeof onFail === "function") { st.fallbackUsed = true; onFail(); }
    }
    return st;
  }

export const EventFlow = {
  start, stop, replayTrace, resync, pullUserBubble, setMessageRenderers, applyStoredTimeline,
  optimisticUser, dropOptimisticUser, streamDead, sessionRunning,
  // [切卡零重建] 画板已在内存 ⇒ 切回时免重拉
  isLoaded,
  // [对话流照抄 dsh v3] 运行态唯一入口：在跑卡不释放 ＋ 运行条 ＋ 主键两态
  setRunning,
  /* [运行态单一真相源 2026-10-21] 宿主注册「运行态变了」的回告口（单向）：
     (wid, cid, running) => void。宿主在回调里只更新自己那份投影，**不得回写**
     setRunning——否则成环（宿主主动发起时传 {fromHost:true} 即可）。 */
  onRunChange(fn) { _runListener = typeof fn === "function" ? fn : null; },
  // [画板四机制 T1] 会话表对外两口：activate＝把某卡画板挂上 #chatArea（open 用）；
  // board＝取某卡自己的容器（workspace 把系统行写进该卡那份，不再写全局唯一列）。
  activate, board,
  /* [滚动位置 · 视图独占 2026-11-20 · 性能批次一]
     宿主要「回到底部」时走这里 —— **不要**自己碰 #chatArea 的 scrollTop：
     那不是滚动容器（.chat 是 overflow:hidden 的画框），真正的滚动容器是
     视图里的 .flow-view-scroll。写错元素＝写了个 no-op ＋ 白强制一次布局。 */
  toBottom(wid, cid) {
    const st = (wid && cid) ? sessions.get(skey(wid, cid))
      : (activeKey ? sessions.get(activeKey) : null);
    if (st && st.view && typeof st.view.toBottom === "function") {
      st.view.toBottom();
      return true;
    }
    return false;
  },
  /* 切回时恢复滚动位置（视图自己存取，宿主只给一个数）。 */
  restoreScrollTop(wid, cid, v) {
    const st = sessions.get(skey(wid, cid));
    if (st && st.view && typeof st.view.restoreScrollTop === "function") {
      st.view.restoreScrollTop(v);
      return true;
    }
    return false;
  },
  /* [对话界面商业化 2026-10-17] 停止过渡态：停止指令已发、回合尚未收口。 */
  setStopping(wid, cid, bool) {
    const st = sessions.get(skey(wid, cid));
    if (st && st.view && typeof st.view.setStopping === "function") st.view.setStopping(bool);
  },
  // [画板四机制 T3] 释放扫描 ＋ 常驻键只读探针（供取证/联调；不改任何语义）。
  sweepSessions, residentKeys: () => Array.from(sessions.keys()),
  /* [对话界面商业化 2026-10-17] 最后一个 assistant 节点的 seq。
     send() 的异常恢复判据用它做「本轮是否真新增了回复」的前后对比——
     原判据只看「会话里有没有 assistant 节点」，历史卡恒为真，导致请求失败时
     被误判成「后端已完成、只是响应没回来」，草稿被吞、错误条不显示。 */
  assistantSeq(wid, cid) {
    const st = sessions.get(skey(wid, cid));
    if (!st) return 0;
    const snap = st.asm.snapshot();
    let mx = 0;
    for (const k of snap.order) {
      const n = snap.nodes.get(k);
      if (n && n.kind === "assistant") mx = Math.max(mx, Number(n.seq) || 0);
    }
    return mx;
  },
  /* [对话界面商业化 2026-10-17] 空态内容注入：宿主按卡类型给标题/说明/建议，
     视图层只管画（内容与位置分离，同 C2 的既有分工）。 */
  setEmpty(wid, cid, payload) {
    const st = sessions.get(skey(wid, cid));
    if (st && st.view && typeof st.view.setEmpty === "function") st.view.setEmpty(payload);
  },
  /* [5715 · 修] 收首屏骨架：宿主在「确定没有数据」时调用。
     病根：骨架只在 markLoaded() 后收起，而 markLoaded 只在 replayTrace 末尾调
     ⇒ 草稿路径（/work/draft、新建卡）不走 replayTrace ⇒ **骨架永远不收**，
     空态也被 loading 判据挡着 ⇒ 新用户第一屏是"永远在加载"。 */
  markLoaded(wid, cid) {
    const st = sessions.get(skey(wid, cid));
    if (st && st.view && typeof st.view.markLoaded === "function") st.view.markLoaded();
  },
};
