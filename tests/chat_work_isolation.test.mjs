/* tests/chat_work_isolation.test.mjs —— 跨 work 隔离与切页失败恢复
 * （2026-11-20 返工项 #1 / #3）
 *
 * 用法：node tests/chat_work_isolation.test.mjs <baseUrl> <workA> <cardA> <workB> <cardB>
 *
 * 覆盖两条：
 *   W1 **右栏不串到另一个 work**：A 的卡详情（正文）延迟返回，期间切到 B 的
 *      **同号卡**（卡号只在项目内唯一）⇒ A 的正文不得盖到 B 的当前卡上。
 *      ⇒ 详情请求按 (work_id, card_id) 隔离；写入 currentCard 与渲染右栏前
 *         都要核对当前选择。
 *   W2 元数据失败留在目标卡，禁用发送，原地重试成功。
 *   W3 过期的中间卡响应不覆盖最终失败的目标。
 *   W4 时序响应失败显示重试，重试成功后正文可读。
 * 全程只读，发送请求由 CDP 拦截。
 */
import { spawn, spawnSync } from "node:child_process";
import os from "node:os";
import path from "node:path";
import fs from "node:fs";

const BASE = process.argv[2] || "http://127.0.0.1:5707";
const WORK_A = process.argv[3] || "work_073";
const CARD_A = process.argv[4] || "card_007";
const WORK_B = process.argv[5] || "work_001";
const CARD_B = process.argv[6] || "card_007";
const INTERMEDIATE_CARD = process.argv[7] || "card_049";
const CHROME = process.env.CHROME_PATH ||
  "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const PORT = 9600 + Math.floor(Math.random() * 150);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const results = [];
function check(id, name, ok, detail) {
  results.push({ id, name, ok: !!ok, detail: String(detail == null ? "" : detail) });
  console.log(`${ok ? "PASS" : "FAIL"}  ${id}  ${name}${detail ? "  —— " + detail : ""}`);
}
function killTree(child) {
  try {
    if (process.platform === "win32" && child.pid) {
      spawnSync("taskkill", ["/T", "/F", "/PID", String(child.pid)],
        { stdio: "ignore", timeout: 15000 });
      return;
    }
  } catch (e) { /* 默认 */ }
  try { child.kill("SIGKILL"); } catch (e) { /* 已死 */ }
}

/* ── CDP ─────────────────────────────────────────────────── */
const profileDir = path.join(os.tmpdir(), "workiso_" + Date.now());
const child = spawn(CHROME, [
  "--remote-debugging-port=" + PORT, "--headless=new", "--disable-gpu", "--no-sandbox",
  "--hide-scrollbars", "--window-size=1440,900", "--no-first-run",
  "--user-data-dir=" + profileDir, "about:blank",
], { stdio: "ignore" });
let target = null;
for (let i = 0; i < 100 && !target; i++) {
  try {
    const r = await fetch(`http://127.0.0.1:${PORT}/json/new?about:blank`, { method: "PUT" });
    if (r.ok) target = await r.json();
  } catch { /* wait */ }
  if (!target) await sleep(200);
}
if (!target) { killTree(child); throw new Error("Chrome 未起来"); }
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((res) => { ws.onopen = res; });
let id = 0; const pending = new Map();
/** 被扣住的请求：{url, requestId} —— 放行时 continueRequest。 */
const held = [];
/** 被拦下/放行过的所有 /api 请求（诊断用）。 */
const seenUrls = [];
/** 被拦下的写请求（不落库）：记录 URL。 */
const blockedWrites = [];
let holdDetail = false;
let holdIntermediate = false;
let failOnce = null;
let holdNavVersion = true;
const heldVersions = [];

ws.onmessage = (e) => {
  const m = JSON.parse(e.data);
  if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); return; }
  if (m.method === "Fetch.requestPaused") {
    const p = m.params;
    const url = p.request.url;
    seenUrls.push(url.replace(BASE, ""));
    if (holdNavVersion && new URL(url).pathname === "/api/nav/version") {
      heldVersions.push(p.requestId);
      return;
    }
    if (failOnce?.(new URL(url))) {
      failOnce = null;
      send("Fetch.fulfillRequest", {
        requestId: p.requestId, responseCode: 503,
        responseHeaders: [{ name: "content-type", value: "application/json" }],
        body: Buffer.from('{"error":"controlled failure"}').toString("base64"),
      });
      return;
    }
    const isDetailA = holdDetail &&
      url.endsWith(`/api/works/${WORK_A}/cards/${CARD_A}`);   // ★ 精确等值：别把 /timeline 也扣住
    const isIntermediateTimeline = holdIntermediate &&
      new URL(url).pathname === `/api/works/${WORK_A}/cards/${INTERMEDIATE_CARD}/timeline`;
    if (isDetailA || isIntermediateTimeline) {
      held.push({ id: p.requestId, url });
      return;                                   // 扣住：等切到 B 之后再放行
    }
    if (p.request.method === "POST" && url.includes("/messages")) {
      blockedWrites.push(url);                  // 记下来但**不放行**（不写库）
      send("Fetch.failRequest", { requestId: p.requestId, errorReason: "Aborted" });
      return;
    }
    send("Fetch.continueRequest", { requestId: p.requestId });
  }
};
const send = (m, p = {}) => new Promise((res) => {
  const i = ++id; pending.set(i, res); ws.send(JSON.stringify({ id: i, method: m, params: p }));
});
const ev = async (x) => {
  const r = await send("Runtime.evaluate", { expression: x, returnByValue: true, awaitPromise: true });
  return r.result && r.result.result ? r.result.result.value : undefined;
};
await send("Page.enable"); await send("Runtime.enable"); await send("Network.enable");
await send("Page.addScriptToEvaluateOnNewDocument", { source: `
  window.__probeWorkEvents = new Set();
  window.addEventListener("ui:card-changed", event => {
    window.__probeOpenedCard = event.detail.cardId;
  });
  window.EventSource = class extends window.EventSource {
    constructor(url, options) {
      super(url, options);
      if (/^\\/api\\/works\\/[^/]+\\/events$/.test(new URL(url, location.href).pathname)) {
        window.__probeWorkEvents.add(this);
      }
    }
    close() {
      window.__probeWorkEvents.delete(this);
      super.close();
    }
  };
` });
await send("Fetch.enable", { patterns: [{ urlPattern: "*/api/*" }, { urlPattern: "*/api/nav*" }] });
await send("Emulation.setDeviceMetricsOverride", { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });

/* 右栏正文在**textarea 里**（可编辑区）⇒ innerText 读不到 ⇒ 指纹要连
   textarea 的 value 一起算。 */
const FINGERPRINT = `(() => {
  const b = document.getElementById("inspBody");
  if (!b) return "";
  const ta = [...b.querySelectorAll("textarea")].map(t => t.value || "").join("\\n");
  return (b.innerText || "") + "\\n" + ta;
})()`;

const api = async (path) => {
  const r = await fetch(`${BASE}${path}`);
  return await r.json();
};
async function waitFor(cond, timeoutMs = 30000, step = 200) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    if (await ev(cond)) return true;
    await sleep(step);
  }
  return false;
}

/* ══════════════ 取两份卡的正文当「指纹」 ══════════════ */
const aFull = await api(`/api/works/${WORK_A}/cards/${CARD_A}`);
const bFull = await api(`/api/works/${WORK_B}/cards/${CARD_B}`);
const bEvents = (await api(`/api/works/${WORK_B}/cards/${CARD_B}/timeline?tail=400&session=${CARD_B}&view=brief`)).items;
const aMark = String((aFull.body && (aFull.body.mission || aFull.body.requirements || aFull.body.status_block)) || "").trim().slice(0, 40);
const bMark = String((bFull.body && (bFull.body.mission || bFull.body.requirements || bFull.body.status_block)) || "").trim().slice(0, 40);
console.log(`A=${WORK_A}/${CARD_A} 指纹="${aMark}"\nB=${WORK_B}/${CARD_B} 指纹="${bMark}"`);
if (!aMark || !bMark || aMark === bMark) {
  console.log("（两张卡的正文指纹不可区分 ⇒ 本用例无法判定，见报告）");
}

/* ══════════════ W1：右栏不串到另一个 work ══════════════ */
holdDetail = true;
await send("Page.navigate", { url: `${BASE}/work/${WORK_A}/card/${CARD_A}` });
const navReady = await waitFor(
  `!!document.querySelector('#navTree [data-cid="${CARD_A}"]')`, 8000);
check("W0", "冷开时卡树可用，导航版本请求仍未放行", navReady);
holdNavVersion = false;
for (const requestId of heldVersions.splice(0)) {
  await send("Fetch.continueRequest", { requestId });
}
await waitFor("document.querySelectorAll('.flow-view-column > *').length > 3", 60000);
// 展开右栏 ⇒ 触发「详情整卡」读口（A 的这条要被扣住）
await ev("(() => { const t = document.getElementById('inspTab'); if (t) t.click(); return true; })()");
await sleep(1500);
const heldCount = held.length;
const inspCls = await ev("document.getElementById('inspector').className");
console.log(`已扣住 A 的详情请求：${heldCount} 条；inspector class="${inspCls}"`);
console.log("  期间见到的 /api 请求：" + seenUrls.slice(0, 14).join("\n    "));

// 切到 B 的**同号卡**
await ev(`window.__openCard(${JSON.stringify(CARD_B)}, ${JSON.stringify(WORK_B)})`);
await waitFor(`window.__WORK_ID__ === ${JSON.stringify(WORK_B)}`, 30000);
await sleep(2500);                       // 让 B 的右栏也渲染完

// 放行 A 的迟到详情 ⇒ 它必须**进不了** B 的当前卡
holdDetail = false;
for (const h of held.splice(0)) {
  await send("Fetch.continueRequest", { requestId: h.id });
}
await sleep(2500);

const state = await ev(`JSON.stringify({
  wid: window.__WORK_ID__,
  cid: window.__CARD_ID__,
  insp: (document.getElementById("inspBody") || {}).innerText || "",
  inspAll: (() => { const b = document.getElementById("inspBody"); if (!b) return ""; return (b.innerText||"") + "\\n" + [...b.querySelectorAll("textarea")].map(t=>t.value||"").join("\\n"); })(),
})`);
const st = JSON.parse(state || "{}");
const insp = String(st.inspAll || st.insp || "");
const hasA = aMark ? insp.includes(aMark) : false;
const hasB = bMark ? insp.includes(bMark) : false;
check("W1a", "跨 work 切卡后 WORK_ID 停在 B", st.wid === WORK_B, `WORK_ID=${st.wid}`);
check("W1held", "切换前确实扣住了 A 的详情回包", heldCount > 0);
check("W1b", "右栏**不含**另一个 work 的正文", !hasA,
  `右栏含 A 的指纹=${hasA}（含 B 的指纹=${hasB}）`);
/* ★ 反向断言：右栏**必须**显示 B 的正文 —— 否则「不含 A」是空断言
   （右栏空着也算通过）。 */
check("W1c", "右栏显示的是 **B** 的正文（断言非空）", hasB,
  `含 B 的指纹=${hasB}（右栏长度 ${insp.length}）`);

const open = (wid, cid) => ev(`window.__openCard(${JSON.stringify(cid)}, ${JSON.stringify(wid)})`);
const errorVisible = "!!document.querySelector('#cardOpenError button')";
const readReady = "!!document.querySelector('.flow-user-bubble, .flow-view-column .msg')";
const targetState = () => ev(`({
  wid: window.__WORK_ID__, cid: window.__CARD_ID__, path: location.pathname,
  sendDisabled: document.querySelector(".flow-input-primary")?.disabled,
  error: document.getElementById("cardOpenError")?.textContent,
  sse: [...window.__probeWorkEvents].map(es => new URL(es.url).pathname),
})`);
const retry = () => ev("document.querySelector('#cardOpenError button').click()");

await open(WORK_A, CARD_A);
failOnce = url => url.pathname === `/api/works/${WORK_B}/cards/${CARD_B}`
  && url.searchParams.get("projection") === "meta";
await open(WORK_B, CARD_B);
const metaError = await waitFor(errorVisible, 8000);
const failed = await targetState();
check("W2a", "元数据失败留在目标 work 和卡", metaError && failed.wid === WORK_B
  && failed.cid === CARD_B && failed.path === `/work/${WORK_B}/card/${CARD_B}`, failed.path);
blockedWrites.length = 0;
await ev("document.querySelector('.flow-input-primary')?.click()");
check("W2b", "元数据失败期间不发消息", failed.sendDisabled === true && !blockedWrites.length);
if (metaError) await retry();
// 纯卡事件的会话没有正文气泡，装载出的事件行也是有效恢复。
const bViewReady = bEvents.some(e => e.type === "user_message" || e.type === "assistant_text")
  ? readReady
  : `document.querySelectorAll("#chatArea .flow-view-column > *").length > ${bEvents.length ? 3 : 0}`;
const metaRecovered = await waitFor(`!(${errorVisible}) && (${bViewReady})
  && document.querySelector(".flow-input-ta")?.disabled === false
  && window.__probeOpenedCard === ${JSON.stringify(CARD_B)}`, 8000);
check("W2c", "原地重试恢复目标会话和输入区", metaRecovered && (await targetState()).wid === WORK_B);

await send("Page.navigate", { url: `${BASE}/work/${WORK_A}/card/${CARD_A}` });
const originalReady = await waitFor(`window.__probeOpenedCard === ${JSON.stringify(CARD_A)} && (${readReady})`, 15000);
holdIntermediate = true;
await ev(`(() => {
  window.__probeIntermediate = window.__openCard(${JSON.stringify(INTERMEDIATE_CARD)}, ${JSON.stringify(WORK_A)});
  return true;
})()`);
const intermediateReady = await waitFor(`window.__probeOpenedCard === ${JSON.stringify(INTERMEDIATE_CARD)}`, 12000);
check("W3a", "中间卡元数据已发布，时序请求仍在途", originalReady && intermediateReady && held.length > 0);
const missing = "card___nope__";
await open(WORK_B, missing);
holdIntermediate = false;
for (const h of held.splice(0)) await send("Fetch.continueRequest", { requestId: h.id });
await ev("window.__probeIntermediate");
const final = await targetState();
check("W3b", "迟到响应后地址、工作级 SSE 和失败提示仍属于最终目标",
  final.path === `/work/${WORK_B}/card/${missing}`
    && final.sse.length === 1 && final.sse[0] === `/api/works/${WORK_B}/events` && !!final.error,
  JSON.stringify(final));
check("W3c", "最终目标元数据缺失，发送仍禁用", final.sendDisabled === true);

failOnce = url => url.pathname === `/api/works/${WORK_A}/cards/${INTERMEDIATE_CARD}/timeline`;
await open(WORK_A, INTERMEDIATE_CARD);
const timelineError = await waitFor(errorVisible, 8000);
check("W4a", "时序读取失败显示重试入口", timelineError
  && (await targetState()).error.includes("对话暂未取到"));
if (timelineError) await retry();
check("W4b", "时序原地重试后正文可读",
  await waitFor(`!(${errorVisible}) && (${readReady})`, 8000));

/* ══════════════ 收尾 ══════════════ */
ws.close();
killTree(child);
try { fs.rmSync(profileDir, { recursive: true, force: true }); } catch (e) { /* 临时目录 */ }
const bad = results.filter((r) => !r.ok);
console.log(`\n通过 ${results.length - bad.length}/${results.length}`);
process.exit(bad.length ? 1 : 0);
