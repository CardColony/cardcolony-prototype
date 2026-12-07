# 项目统筹页（coordination）规格

> 真源：`static/esm/coordination_chat.js` + `coordination_board.js` + `coordination.js`
> （这不是 mock——是已在跑的实现，本文档是其实测结构与样式值）。
> 统筹页复用对话页骨架（`templates/card.html`），**不是独立页面**。

## 1. 定位与形态

项目统筹 = 一个"项目级 agent"（`coordination`）的对话席。它**复用对话页全套骨架**
（通栏顶栏/面包屑/信息流/输入卡/右侧 inspector），区别在：

| 件 | 普通卡对话页 | 统筹页 |
|---|---|---|
| 面包屑末段 | 卡标题 | `项目统筹`（子会话态为 `项目统筹 › 巡检子会话`） |
| 输入卡左区 | 需求/现状胶囊 | 隐藏（`flowInputLeft` 收起） |
| 右侧 inspector | 卡详情 | **统筹详情**：三页签 `计划板 / 运行设置 / 巡检记录` |
| inspector 缘签 | ⓘ 卡详情 | ⓘ 统筹详情 |
| 输入框旁模型徽标 | 单模型 | **双槽**：强模型（对话+接手巡检）/ 弱模型（仅巡检） |

URL：`/work/{wid}/coordination`（主会话）；`/work/{wid}/coordination?run={run_id}`（巡检子会话）。
`?tab=board|settings|archive` 记住 inspector 当前签。

## 2. 三页签（inspector 内，`session-tabs` 横排签）

### 2.1 计划板（board）

同一份 `plan.items` 的结构化编辑面——**读走 GET 面板（只读不唤醒模型），
写走 `POST op=board_apply`**（与强模型 `coord_plan_board` 同一版本保存入口，CAS 冲突 409）。

- 板头：`rev.N` 版本号 + `未完成 x｜已完成 y` 计数 + `＋新增事项` + 执行回执链接。
- 条目卡（`.board-item`，`border:1px solid var(--line); border-radius:8px`）头行：
  `P{优先级}`（等宽粗体 min-width 38px）+ 状态丸 + 标题（600）+ 责任卡 +
  依赖 `⇐id` + `item_id`（11px dim 右推）+ `编辑 / 标完成|重开` 钮。
- 状态丸（12px、圆角 10px、描边文字同色）：
  `todo` 待办（默认描边色）｜`doing` `#d8a02a` 琥珀｜`blocked` `#d05a5a` 红｜`done` `#4a9e5c` 绿。
- 责任卡缺省显示 `责任卡待核`（琥珀警示 `board-owner-miss`）。
- 条目体：`下一结果：…` / `说明：…` / 证据坐标链接行（`receipt:cmsg-…` → 新窗打开执行回执）。
- 编辑态：头行下展开网格表单（`repeat(auto-fit,minmax(200px,1fr))`，顶缘虚线分隔）——
  标题/优先级(正整数，小者优先)/状态下拉/责任卡/下一结果/依赖/需求引用/证据坐标/
  完成或受阻说明（**标完成必填**）/调整理由（入历史）。
- 已完成收进 `<details>已完成（n）</details>` 折叠区；`重开` 逆向。
- **版本冲突**：409 时板头下红条（`#d05a5a` 描边）`版本冲突：服务器已是 rev.N`，
  给 `放弃并刷新` / `基于最新重编` 两钮——不静默覆盖。

### 2.2 运行设置（settings）

- 未配置时状态行提示：`请从输入框旁的模型选择器配置强模型和弱模型。`
- 模型徽标选择器（`initModelBadge`，挂输入框旁）双槽位：
  **强模型**＝与用户对话+接手巡检；**弱模型**＝仅按计划巡检。
  首次配置两槽都选齐才提交 `op:configure`；已配置后单槽改即存 `op:set_models`。
- 已配置时下方渲染卡区（`renderCardRegion`：观察范围/发令范围/状态等授权面）。
- 未激活（paused/未配置）时输入框禁用——`setWritable(state==="active")`。

### 2.3 巡检记录（archive）

- 已归档子会话列表：`巡检 · {时间}` / `统筹核查 · {时间}` 链接（跳 `?run=` 子会话）。
- 空态 `暂无已归档子会话。`
- 旧版计划（任命在普通卡上的历史形态）收 `<details>旧版计划 · {卡名}</details>`，
  展开懒读 `?history=1` 展示 plan JSON。

## 3. 主对话流（复用 flow 组件）

- 消息源 `GET /coordination/agent/chat`，3s 轮询增量（子会话态同样 3s，archived 后停）。
- actor 映射：human→用户泡；decision→统筹答复（assistant_text）；
  `inspection_call`/`strong_tool_call`→**工具调用块**（tool 名+参数）；
  `inspection_result`/`strong_tool_result`→工具结果块（`ok` 由 status/正文前缀判定，
  调用-结果按 `tool_call_id` 配对；旧记录无 id 时用正文里的 coord_ 工具名回配）。
- 空态文案：`项目统筹 / 可以询问项目计划或进展。`；未配置时换成配置引导。
- 发送：`POST chat {content, assignment_id, expected_rev}`——CAS 带版本，
  409 则重读后提示。发送成功 `flow.resync(follow:true)`。

## 4. 巡检子会话（?run=）

- 只读转写页：隐藏输入区（`composerSeat`）与 inspector，顶栏详情钮也藏。
- 面包屑：`项目统筹`（链回主会话）`› 巡检子会话`。
- 相位标签（末段标题实时换）：`checking 巡检中` / `waiting 等待强模型` /
  `working 强模型处理中` / `archived 已归档`；`checking|working` 期间 flow 显示 running 态。
- `archived` 后停止轮询。

## 5. 令牌口径（注意：与 v4-paper 画布令牌不同名！）

统筹页在 `.pz` 对话域，用**实现侧真实令牌**（`static/ui.css` 内是别名映射）：

| 统筹页引用 | 实际指向 | 对应 v4-paper 令牌 |
|---|---|---|
| `--text` | `--ui-text` | `--tx` |
| `--dim` | `--ui-text-3` | `--tx3` |
| `--panel` | `--ui-surface-1` | `--surface` |
| `--line` | `--ui-line`（同色系） | `--line` |
| `--accent`（fallback `#4f8cff`） | 主题强调 | ≈`--sendbg` 蓝 |

页签组件 `session-tabs`/`session-tab` 是**公共样式**（`ui.css` `body.page-chat` 域），
横排滚动、`.on` 为当前签——新增 inspector 页签场景复用这套，别另造。

## 6. 交互要点清单

1. 计划板编辑**永远带 expected_rev**；409 不自动覆盖，给用户两条路。
2. 读面板/读记录不唤醒任何模型——只读路径是硬约束（后端同样保证）。
3. 未配置双模型前输入禁用+空态引导；配置入口**只在输入框旁徽标**，不在设置页里再做一个表单。
4. 责任卡空 = `责任卡待核` 琥珀警示，不留白。
5. 标完成必须写完成依据（result_note），前端必填、后端同样校验。
6. 子会话是纯只读转写——没有输入框、没有编辑钮，相位只由后端推进。
7. `?tab`/`?run` 都进 URL，刷新/分享后原位恢复。
