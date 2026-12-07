# CardColony 交互规格全书

> 真源：`docs/prototype-canvas-page-ui-devin-v4-paper.html`（单文件可执行稿，5457 行）。
> 本文档逐条覆盖稿中**每一个交互、每一条动效、每一个功能点**——
> 所有时长/缓动/阈值都是源码实测值，不是约数。每条格式：**触发 → 行为 → 动效 → 边界规则**。
> 视觉令牌见 `visual-spec.md`；页面结构见 `pages-and-interactions.md`；
> 统筹页见 `coordination-page.md`。本文档只管交互与动效。

## 0. 全局交互模型（先读这个，一切按此推理）

1. **单页两视图**：`data-view="canvas"|"chat"`，同一 DOM 树 `display` 切换，无路由、不卸载。
2. **平级面板**：列表/画布/对话/抽屉共享一张 `--bg` 底，**无阴影、无圆角浮卡、无遮罩**；
   推出＝挤占布局（`max-width`/`right` 让位），永不覆盖。
3. **logo 单实例**：通栏顶栏里的同一个元素，三态（列表收/展/对话）位置不动、不重画。
4. **镜头（camera）是拟人化的**：`flyTo` 飞行可以被用户**随时打断**（grab）——用户控制权永远优先。
5. **卡面三态信息铁律**：①无信息＝空白；②运行中＝流式进度尾行；③其他态＝未读消息静态截断
   （`✉ 发送者·类型：正文`）。除此之外卡面不放任何动态内容。
6. **状态双层编码**：颜色（脊条/点）+ 形状/动效（光束/脉冲/跳点）——色盲可辨。
7. **Esc 分层关闭**：抽屉→命令面板→更多菜单→模型浮层→悬停窗→左列表→（对话态）回画布，一次全扫。

---

## 1. 通栏顶栏（`.top`，44px）

### 1.1 brand-zone（宽 272px＝左列表列宽，logo 居左、视图钮顶到右缘）

| 件 | 交互 |
|---|---|
| logo（C 形+双金瞳+天线点，22px） | 纯标识，无点击行为。**恒在 x=14，永不被列表盖** |
| `☰` 列表钮（仅画布态，`#railHandle`） | **hover 即开**左列表（不是必须点击）；也是 hover 链的一环（见 §3.1） |
| `▦` 画布钮（仅对话态，`#canvasEntryBtn`） | 点击 → `backToCanvas()`：关全部抽屉+inspector，切回画布视图 |

### 1.2 画布态顶栏组（`.top-canvas`）

| 件 | 触发 → 行为 → 边界 |
|---|---|
| `全景` 面包屑 | 静态标签，无交互 |
| 统计 `<b>24</b> 卡 · <b>8</b> 运行中 · <b>1</b> 受阻` | **实时重算**（每次 build 后 `updStat`）；受阻>0 才显示红字 `.warn` 段 |
| 缩放滑杆 `#zoom`（range 30–130，默认 72） | input → 立即重算 transform；`py` 重置为 null（重新垂直居中） |
| 百分比 `72%`（`#zpct`） | **点击＝复位**：zoom=100、px=30、py 重居中 |
| `▶ 自动`/`■ 自动`（`#autob`） | 切换自动演示（§2.6 详述）。开启时同时强制镜头=跟随，立即 autoFold+build+生一张卡 |
| `◉ 跟随`/`◌ 手动`（`#camb`） | 切换镜头模式（§2.5）。有未看事件时挂 `.alert` 脉冲环（见动效表 campulse） |
| `⤢` 整幅适配（`#fitb`） | 计算树高/1520 宽的最适缩放，flyTo(780, 树高/2, z)。快捷键 F 同义 |
| `⌕` 搜索（`#searchb`） | 开命令面板（§8.1） |
| `⋯` 更多（`#moreb`） |  toggle 下拉菜单：导出快照/重新布局/快捷键/关于——均为 toast 演示；`重新布局`额外触发 build()。点菜单外任意处关闭 |
| `☾`/`☀` 主题（`#themeb`） | `data-theme` light/dark 互切，图标文字同步换；连线 `stroke` 同步换色 |

### 1.3 对话态顶栏组（`.top-chat`）

| 件 | 交互 |
|---|---|
| 面包屑 `#chatCrumb` | `根 › … › 当前卡`，`.cseg` 段点击跳该祖先卡对话；**首段（root）点击＝回画布**。末段 `.cur` 不可点语义。所有段+`›`分隔符同高 26px flex 垂直居中 |
| 过程细节钮（`#procToggleBtn`） | toggle `.proc-off`：一键收起全部 step/think/tool 过程件（`aria-pressed` 同步） |
| 主题钮 | 同 1.2 |
| 详情钮（`#topInspBtn`） | toggle inspector（右 352px 让位面板）开合 |

---

## 2. 画布视图（`.view-canvas`）

### 2.1 舞台平移/缩放（裸交互）

| 交互 | 行为 |
|---|---|
| **按住空白拖拽** | 整树平移：`drag` 状态跟踪 px/py，cursor 变 `grabbing`。**任何按下都先调 `grab()`**（切断镜头飞行+转手动，见 2.5） |
| **滚轮** | 以**指针位置为锚点**缩放：因子 1.12/÷1.12，钳位 [0.3, 1.3]；`px/py` 按锚点比例重算——缩放逐字对准光标不跑偏。`preventDefault` 拦页面滚动 |
| 缩放 < 0.52 | stage 加 `.far` 类：**tok 执行卡的运行脉冲动画停掉**（远景省渲染+降噪） |
| 点按空白 | 同时收起所有开着的抽屉（`openDr(null)`）和左列表 |

### 2.2 卡面交互（`.card` 三级卡 / `.tok` 执行卡）

**单击/双击分辨**（230ms 判定窗）：

| 动作 | 行为 |
|---|---|
| **单击**（230ms 内无第二击） | `openConv(id)` 开右侧对话抽屉 |
| **双击**（230ms 内第二击） | **折叠/展开子树**（仅当有子卡；无子卡双击无操作）。展开时子卡按 45ms/张 阶梯 spawn 生长（见动效表）。用户双击折叠过的子树**上锁** `collapsedLock`——自动折叠策略永不碰它 |

**拖拽改归属**（整棵子树跟着搬）：

| 阶段 | 行为 |
|---|---|
| 按下 | `button!==0` 或命中钮/折叠徽标/模型徽标 ⇒ 不启动。位移 > **6px** 才进入拖拽（防误触），卡加 `.dragging`（z-index 70、opacity .95、阴影升级、transition:none 跟手） |
| 拖动中 | 卡 `translate(dx,dy)` 跟手；`elementFromPoint` 实时探测落点卡 |
| 落点判定 | **绿框 `drop-ok`**（2px 实线金 outline）/ **红框 `drop-bad`**（2px 虚线红 outline）。非法 toast 原文按优先级：`打包条不是卡，不能当父卡` / `不能挂到自己的子树底下` / `挂这里层级太深，画布放不下`（判式 `dep(目标)+heightOf(卡) > XW.length`，XW 共 4 列）/ `根卡不能动`（`c.p==null`） |
| 松手 | 合法 → `reparent`（重算统计+build+toast `X 归属 → Y`）；非法 → toast 原因；位移 <6px → 按单击处理 |

**悬停操作条 `.c-acts`**（卡面悬停浮现，opacity .12s 过渡，四枚 12px 图标钮）：

| 钮 | 行为 |
|---|---|
| 打开对话 | `openConv` |
| 暂停/继续 | `s` 在 run↔pau 间切换，重算统计+build+toast |
| 归档 | toast 演示 |
| 编辑 | `openConv` |

**其他卡面件**：

| 件 | 交互 |
|---|---|
| 折叠徽标 `.c-n`（chevron+子卡数） | 点击＝折叠/展开子树（同双击）；chevron 旋转 `.15s`；展开态 class `op` |
| 模型徽标 `.c-mdl`（等宽小字） | 点击开模型浮层（§8.2），作用域＝**只改这一张卡** |
| 继续钮 `▶`（仅 pau 态 tok，`resumebtn`） | 一键 run+build+toast |
| **悬停快捷回复窗**（`#tip`，见 §2.4） | mouseenter 260ms 后弹出 |
| 场务签 `.c-venues` | 点击 → `openVenue`（§6） |
| 打包条 `.tok.pack`（`N 已交付`） | 点击展开/收回 done 卡组；展开时各卡 45ms 阶梯生长 |

### 2.3 卡面视觉状态机（`.s-run/.s-blk/.s-pau/.s-qed/.s-done`）

| 态 | 视觉 | 动效 |
|---|---|---|
| run 运行中 | 状态脊蓝色+卡边框 conic 光束巡边 | `beam 2.8s linear infinite` 巡边 + `pillp 2.6s` 脊脉冲；`.far` 远景 tok 停 |
| blk 受阻 | 红底 9%+红字+红脊 | 脊 pillp 脉冲；**子树含受阻 ⇒ 连线段红**（一路红到根） |
| pau 暂停 | 灰脊 | tok 尾部出 `▶` 继续钮 |
| qed 排队 | 快脉冲+三跳点 | `qb 1.2s` 三跳点循环 |
| done 完成 | 收单条+`done` 小签；≥2 个 done 叶卡**自动合并**成 `N 已交付` 打包条 | 展开打包条时 45ms/张 spawn 阶梯 |

### 2.4 悬停快捷回复窗（`#tip`）

| 规则 | 值 |
|---|---|
| 触发延迟 | mouseenter **260ms** 后弹出（扫过不误弹） |
| 内容优先级 | ①run 态：流式尾行+光标 `▍`+`输出中`标 ②有未读：`✉ 发送者·类型`+正文+`未读`标 ③都没有：`无新消息 · 双击对话 · ⌄ 折子树` 提示行 |
| 消失 | mouseleave **160ms** 后收（移到窗上可留住——窗自身 mouseenter 清计时） |
| 输入框 | focus 锁窗（不消失）；Enter 发送（toast 演示）+关窗；blur 恢复消失逻辑 |
| 定位 | 默认卡右侧 12px；右缘放不下换左侧；钳位视口内 8px 边距 |

### 2.5 镜头导播（camera）

| 机制 | 逻辑 |
|---|---|
| `flyTo(cx,cy,z,dur=680)` | 缓动飞行：`transition: transform {dur}ms cubic-bezier(.3,.7,.25,1)`，结束后清 transition 恢复跟手。缩放钳位 [0.3,1.3]，目标点居视口中心 |
| **用户打断** `grab()` | 任何画布 mousedown/滚轮 ⇒ 立即 `camCut()`（清 transition+计时器）+ 若在跟随模式则转**手动**——不抢控制权 |
| 跟随模式 | 全局取景：可见树外接框适配视口（外接框+40px 余量、视口留 110/130px 边）；**只在 fitDirty 时评估**；**3.6s 驻留防抖**（lastMove 后 3.6s 内不再飞）；变化量小（Δz<.06 且中心位移<90px）不动；refit 飞行用 820ms（比默认 680 更缓） |
| 手动→跟随自动回 | 手动模式下 **12s 无操作**自动切回跟随（仅自动演示开着时） |
| 调度节拍 | 400ms setInterval 检查上述条件 |
| 未看事件提示 | follow 模式下发生事件但镜头在 manual ⇒ `#camb` 挂 `.alert`：`campulse 1.5s` 金环脉冲 |

### 2.6 自动演示（`▶ 自动`）

事件池每 **2.8s** 走一步（随机洗牌后取第一个能执行的）：

| 事件 | 逻辑 |
|---|---|
| 生卡 simSpawn | 选一个 run 态非叶卡，挂新卡（unit/worker 轮换，run/qed 轮换）；`spawn` 生长+`fring` 金环余晖（见动效表） |
| 跑完 simFinish | run>3 时随机一张转 done |
| 受阻 simBlock | 随机 run 转 blk+toast |
| 解阻 simResolve | blk 转 run |
| 新消息 simUnread | 给非 run/done 卡挂 unread（卡面出静态截断行） |
| 临时链路 simSync | 非父子两卡拉 sync 虚线，**7 秒后自动消失**（送达即撤） |
| 自动折叠 autoFold | 每次状态变化后跑：子树内 run+blk+qed **全 0 ⇒ 收起成单卡**；含活跃后代自动展开。**用户锁（collapsedLock）豁免** |
| 全部事件 | 就地写入事件抽屉日志 `logEv` |

### 2.7 连线系统（`#wires` SVG）

| 线型 | 生成逻辑 | 动效 |
|---|---|---|
| 正交肘线（父子） | `M 父右缘 H 中点-r Q 圆角 V 子高度 H 子左缘`，r=6 | 静态 `--wire` 色 |
| **受阻红线下行** | 子树含 blk ⇒ 该段 `wire-blk`（红，opacity .6，1.6px 粗）——**一路红到根** | 红色**上行**脉冲 `animateMotion 3.4s keyPoints 1;0`（求助信号往回传） |
| **活动蓝脉冲** | 子树含 run ⇒ 蓝色**下行**脉冲 `2.6s`（任务往下派） | 双圆点（光晕 r4.5 opacity .18 + 芯 r1.8 opacity .9） |
| direct/report 发光包 | direct 亮白**下行快** 1.9s；report 雾蓝**上行** 3.0s；多跳每跳错相 0.55s | 沿树脉 animateMotion 无限循环 |
| sync 临时虚线 | 非父子对：二次贝塞尔绕顶/绕侧+双箭头 | `sigw 6.5s` 呼吸闪现 + 双向 `sigpv` 脉冲；**送达（7s）即消失** |
| 直属挂列线 | master 下执行卡：父下缘一根竖线+逐根短横 | 静态 |
| spawn 生长连线 | 新卡连线 `pathLength:1` + `wdraw .34s` 描边画线 | 延迟 = 卡 spawn 延迟+60ms（先长卡后画线） |

**卡顶信号 chip `.c-sig`**：有信号关系的卡顶部浮小签（`→令`/`←报`/`⇄同`+对方卡号），
位置 `-24px` 起每条间隔 20px 叠放；`sigin 9s` 呼吸浮入，相位按卡号尾数×0.9s+序×1.2s 错开。

---

## 3. 左列表（`.navw`，272px）

### 3.1 开合逻辑（hover 链三方防抖）

| 规则 | 值 |
|---|---|
| 呼出 | `mouseenter` 左缘 **14px 隐形热区** `#navEdge` 或顶栏 ☰ ⇒ 即开（仅画布态；对话态常开） |
| 收起 | railHandle/navEdge/navw **三者都不 hover** 后 **120ms** 防抖收起 |
| 强制收 | 画布任意 mousedown / Esc |
| 动画 | `max-width 0→460px .22s ease`（列内容宽 272，过渡余量到 460） |

### 3.2 树行（30px 行高，几何=nav_geo.js 原值）

行结构：树线 segs → 折叠 chevron → 类型图标 → 中文徽标（编程/QA/PM/UI）→ `#001` 卡号+标题 → 尾槽。

- **树线几何**：indentOf(d)=6+d×10px；iconX(d)=indent+24+9；行中横线/竖线/底部延伸线
  按 first/last/openKids 四态计算（`rowSegs`），保证线穿过图标的视觉连续。
- **尾槽三态优先级**：运行 spinner（`navspin .8s` 转圈）> 标记（断连橘点/完工蓝点）> 相对时间；
  hover 时尾槽浮出 `⋯`（更多）`＋`（新建子卡）两枚隐形钮。
- **当前行**：`--selbg` 洗底+左缘金条；图标配底同色（树线穿叠连续）。
- **chevron**：无子卡置灰（leaf）；点击折叠/展开（`navFold` 覆盖优先于画布镜像）；
  **当前卡的祖先链强制展开**（navShow 语义——你在哪，路就亮到哪）。
- 点击行 → 开该卡对话页。
- 直属挂列卡行降级置灰（`nav-quiet`）。

### 3.3 项目头行 `.nav-phead` + 尾部场务行

- 项目头：`＋新项目` 主钮（toast 演示）；文件夹图标+项目名；chevron 折叠整树。
- **尾部场务行**（卡树之下，不进 cards 表，顺序固定 评审→对齐→职能）：
  - `评审` 紫徽标+目标卡名+`2/4` 计数 → 点击 openVenue 全幅评审窗
  - `对齐` 青徽标+议题+`1/3` → 全幅对齐窗
  - `职能` 蓝徽标+**斜体名**；撤岗的置灰+`已撤岗`标 → 点击开职能档案（§7）

### 3.4 搜索框

- 输入即过滤：**命中行+到根的路径行**保留（命中 `<mark>` 高亮、路径行不标）；
  自动展开命中路径。清空按钮 ×（有值时才显示 has-value）。
- 底部 `设置` 钮：toast 演示。

---

## 4. 右缘书签 + 抽屉系统

### 4.1 书签组 `.re-group`（右缘竖排三枚）

事件（计数 5）/规则卡（5）/归档（1）。点击互斥开合对应抽屉；
开抽屉时书签组**贴到抽屉接缝**（right 让位 362px `.18s`），当前书签高亮 `.on`。

### 4.2 抽屉 `.drawer`（362px，右让位非浮层）

**同级停靠**：画布右缘收 362px 让位（`stage transition: right .18s`），无阴影无遮罩。

| 抽屉 | 内容与交互 |
|---|---|
| 对话 `dr-conv` | 头部：卡名+`卡号·状态·模型`+`⤢完整对话`（跳对话页）+✕。体：未读消息或「暂无未读消息」。底：输入框 Enter/发送钮发消息（演示不回执）。**打开即清该卡未读**（卡面预览行消失） |
| 事件 `dr-ev` | 项目级事件流水（彩点+文+相对时间），自动演示的动作实时入账（顶部插入，只留 8 条）；对话不进这里 |
| 规则卡 `dr-rule` | 5 条规则每条 `§标题`+textarea 可直接编辑；保存钮 toast |
| 归档 `dr-arch` | 归档卡行+`回档`钮（toast）；脚注「归档≠删除」 |

点窗外任意处/✕/Esc 关闭。

---

## 5. 对话页（`.view-chat`）

### 5.1 信息流件（`.flow-view-column` 内，逐件规格）

| 件 | 结构与交互 |
|---|---|
| 日期分隔 `.date-divider` | `今天` 居中弱签 |
| **用户泡** `.flow-user-bubble` | 右对齐、白底+金细边、≤84%/720px；hover 浮出 `.msg-actions`：**复制**（图标钮）+**重发**（图标钮）+时间 |
| **卡回复** `.msg.assistant` | 裸文本左排；meta 独立行（模型徽标+mtime，hover 提亮）；run 态末条 `pending` 带光标 `▍` |
| **卡间信** `.msg.cmsg` | `--selbg` 浅灰底+**左条色**（ask 金/answer 绿/bad 红）；头行 `msg_ask·询问`+`须回应`红签+`from → to`；answer 尾部 `回应 cm_221` 引用行 |
| **Think 折叠** `.think` | 头行：图标+`Think`+摘要+`0:07` 时长；**点击头行折叠/展开**正文；thinking 态图标 `spin 1.1s` 旋转 |
| **过程行** `.step-row` | `事件名`（悬停露全称）+参数 kv 段+右侧 mk 标记；`has-detail` 的**点击展开** `<pre>` 载荷（再点收起）。mk 状态：ok 绿✓/fail 红/run 蓝点 `ui-blink 1.1s` 闪烁 |
| **工具行** `.tool-row` | step-row 变体：工具图标+工具名粗体+参数截断+耗时徽标；`tool-sum` 摘要行+`tool-body` 载荷，点击展开 |
| **轮分隔** `round_start` | `第 2 轮` lv3 弱行 |
| **回合状态** `.flow-turn-status` | `Deep diving...`+计时 `0:32`（run 态页尾） |
| **排队条** `.flow-queue-dock` | run 态出现在输入卡上方：`2 条排队消息`+chevron，**点头行展开**消息预览列表 |
| 回到底部 `.flow-view-to-bottom` | 滚动离底时浮出；点击回底（`hidden` 默认） |

### 5.2 输入卡 `.flow-input-card`（22px 圆角）

- **三层镜像结构**（真实 input-bar.js 口径）：textarea 透明只有 caret 可见 →
  `.flow-input-backdrop` 层显示文字 → `.flow-input-mirror` 隐形层量尺寸撑高度。
  每次 input 三层同步（值+零宽空格 `\u200b` 保底）。
- `Enter` 发送、`Shift+Enter` 换行；发送后清空+滚到底+toast。
- 下排左：`需求确定`（起草本卡需求文档）/`更新现状`（起草现状块）/`手动模式`⇄`自动模式` toggle（toast 演示）。
- 下排右：模型徽标+**32px 圆形蓝发送钮**（`--sendbg`，白箭头）。

### 5.3 inspector 卡详情（右侧 352px 让位面板）

- 顶栏详情钮或缘签 `ⓘ 卡详情` toggle 开合。
- 内容：块标题+`ws-title`+字段表（类型 type-badge/状态/模型/父卡/子卡数/挂列数）。
- 切卡/回画布自动收起。

---

## 6. fwin 评审/对齐浮窗（平级原则的**唯一例外**）

> 设计上"临时场"保持浮窗形态，不并成平级面板。

| 规则 | 逻辑 |
|---|---|
| **收缩态 compact** | 右上小窗（对话页内）：脉冲点 `fwinPulse 1.8s`+`评审 2/4`+事件流水 3 条+live 行。**本卡有进行中场 ⇒ 进对话页自动出现**（updateFwins） |
| **全幅态 full** | 向左长到 `min(56vw,900px)` **挤正文**（`.rv-full`/`.al-full` 让位 padding-right `.18s`）；内容＝场自己的对话流（批次摘要行+评审过程行+卡间信+pending+turn-status） |
| 头行 | `⤢` 收缩→全幅（openVenue）；`×` 关闭；full 态头行 cursor default |
| **互斥** | 评审全幅 ⇒ 对齐窗藏起（那块地方归评审窗）；反之亦然——同时只有一个 full |
| **错位** | 两窗同开且都 compact ⇒ 对齐窗顶到评审窗底缘下 8px（alPlace 语义） |
| 进入方式 | ①画布场务签点击 ②左栏场务行点击 ⇒ **开目标卡对话页+该场直接全幅** |
| done 态 | 点变绿、停脉冲、外加 ok-lo 光环 |

评审流件独有：`rv-batch` 批次摘要行（`第 1 批次`+目标+`4 席 · 通过 2/4 · 评审中`）、
`review_batch_opened/review_dispatch/review_spoke/review_revise/review_all_passed` 过程行族、
席位卡间信（`风控席 → card_206`）。

---

## 7. 职能档案 `.nav-fn-panel`（360px 浮层）

- 触发：左栏职能行点击。
- 结构：头行 职能名+状态丸（`在岗`/`已撤岗` 置灰）→ 字段行 职能号/派驻（挂点卡名）→
  职责书整段 → 迷你对话串（`你`/`职能` 两侧小泡）。
- 定位：锚行右侧 10px，**钳位视口内**（`min(x, innerWidth-380)`、`min(y, innerHeight-400)`）。
- 点面板外任意处关闭（一次性 mousedown 监听）。

---

## 8. 浮层件

### 8.1 命令面板 `.pal`（⌘K/Ctrl+K）

| 规则 | 值 |
|---|---|
| 开合 | `Ctrl+K` toggle；点遮罩/Esc 关闭；打开即 focus 输入框 |
| 过滤 | 输入即滤（卡名+卡号），首行高亮 `.hot` |
| 跳转 | Enter＝跳首行；点击任意行＝`gotoCard`——`flyTo` 飞到卡位（缩放至少 0.8） |
| 行结构 | 状态彩点+卡名+右侧卡号 |
| 底行提示 | `↑↓ 选择 · Enter 跳转 · Esc 关闭 · F 整幅适配` |

### 8.2 模型浮层 `.mpop`

- 两个入口作用域不同：**底栏 mslot 点击＝改这一类全部卡**（`worker 类全部卡 → 选模型`）；
  **卡面徽标点击＝只改这一张**。
- 列表 5 模型（opus-4.5/sonnet-4.5/gpt-5.2/gemini-3-pro/deepseek-v4），当前挂 ✓。
- 选中即生效+toast+build 重绘（卡面徽标即时换）。
- 定位：锚点上方 8px；视口右/上钳位，上方放不下转锚点下方。
- 底栏 `mbar` 七槽（master/manager/unit/worker/qa/pm/ui）：类型图标+当前模型名常驻。

### 8.3 toast `.toast`

- 右下浮层，`tin .18s` 弹入（opacity+translateY 8px）；**2200ms** 后 300ms 淡出移除。
- 所有演示动作的统一回执通道。

---

## 9. 键盘全表

| 键 | 上下文 | 行为 |
|---|---|---|
| `Esc` | 任意 | 分层全关：抽屉→命令面板→菜单→模型浮层→悬停窗→左列表；对话态追加回画布 |
| `Ctrl/⌘+K` | 任意 | 命令面板 toggle（preventDefault） |
| `F` | 非输入框焦点 | 整幅适配 |
| `Enter` | 抽屉输入/tip/命令面板/对话输入卡 | 发送/跳转（对话输入卡 Shift+Enter 换行） |
| 点击/滚轮/拖拽画布 | — | 隐式：grab() 切手动镜头 |

---

## 10. 动效逻辑全表（逐条：触发/时长/缓动/语义）

| keyframe | 时长/缓动 | 用在 | 语义 |
|---|---|---|---|
| `pillp` | 2.6s ease-in-out ∞ | run/qed 卡状态脊 | 呼吸脉冲（opacity 50% 谷 .35）＝"活着" |
| `beam` | 2.8s linear ∞ | run 卡边框 | conic 光束沿边框巡边一周＝"正在跑" |
| `qb` | 1.2s/1.6s/1s steps(1) ∞ | qed 三跳点/场务签 live 点/pending 光标 | 跳点-闪烁 |
| `spawn` | .3s（卡 .35s fresh）cubic-bezier(.2,.75,.3,1) | 新卡/展开子树 | 从 x-10 滑入淡入＝"长出来"；展开子树/打包条时子卡 45ms/张阶梯延迟（`i*45`）；**首次进页**整树按深度 ×90ms 阶梯铺开 |
| `wdraw` | .34s ease-out | 新卡连线 | stroke-dashoffset 描边画线，延迟=卡 spawn+60ms（先卡后线） |
| `fring` | 2.2s ease-out（delay .35s） | fresh 新卡 | 金环 box-shadow 0→18px 扩散余晖＝"刚出生的高亮" |
| `sigw` | 6.5s ease-in-out ∞ | sync 虚线 | 呼吸闪现（0→.55→0 opacity） |
| `sigpv` | 6.5s ∞ | sync 脉冲点 | 沿虚线双向跑+呼吸 |
| `sigin` | 9s ease-in-out ∞ | 卡顶信号 chip | 浮入呼吸，相位按卡号错开 |
| `tin` | .18s | toast | 弹入 |
| `campulse` | 1.5s ease-in-out ∞ | `#camb.alert` | 金环 box-shadow 脉冲＝"有未看事件" |
| `navspin` | .8s linear ∞ | 左栏运行 spinner | 转圈 |
| `ui-blink` | 1.1s ease-in-out ∞ | step-row run 态 mk 点/turn-status | 蓝点闪烁＝"进行中" |
| `spin` | 1.1s/.9s linear ∞ | think 图标/其他 spinner | 旋转 |
| `sk-shimmer` | 1.4s ease ∞ | 骨架屏 | 微光扫过 |
| `view-enter` | 160ms | 对话视图进场 | 整页淡入 |
| `fwinPulse` | 1.8s ease-in-out ∞ | fwin 收缩态脉冲点 | live 呼吸 |
| 连线 animateMotion | direct 1.9s/report 3.0s/run 2.6s/blk 3.4s/sync 3s | `#wires` | 方向=语义（下行派活/上行求助）；begin 错峰 `(pulseN%8)×0.33s`；多跳路由跳间错相 0.55s |
| `flyTo` 镜头 | 680ms cubic-bezier(.3,.7,.25,1) | 舞台 transform | 飞行结束后立即清 transition——**用户拖拽永远零延迟跟手** |
| 面板推出 | max-width .22s ease（列表）/right .18s（抽屉） | navw/drawer | 挤占非覆盖 |
| fresh 卡 | spawn .35s + fring 2.2s 串联 | 自动演示生卡 | 生长+余晖两段 |

## 11. 状态机与边界规则汇总

1. **单击/双击**：230ms 判定窗；无子卡的卡双击无操作。
2. **拖拽**：6px 启动阈值；非法落点四种原因各有 toast 文案；根卡不可动；层深 ≤4。
3. **打包条**：done 叶卡 ≥2 自动合并；点开 45ms 阶梯展开；打包条不能当父卡、无 hover 窗。
4. **自动折叠**：子树 run+blk+qed 全 0 才收；用户锁豁免；含活跃后代自动展开。
5. **镜头**：3.6s 驻留防抖；12s 无操作回跟随；用户一碰即手动。
6. **未读**：开对话（抽屉或页面）即清——卡面预览+左栏未读泡同消。
7. **sync 虚线**：送达 7s 自毁。
8. **场务实体**：评审挂目标卡/对齐挂议题/职能挂派驻点——永不进 cards 表、不占树位；
   画布挂签、左栏占尾行、对话页占浮窗三处同实体。
9. **远景降噪**：z<0.52 tok 脉冲停。
10. **hover 链**：railHandle/navEdge/navw 三区域联名保活，120ms 防抖——
    从热区斜移到列表不经过真空所以不会误收。
