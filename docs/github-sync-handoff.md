# GitHub 同步交接文档（agent 用）

> 用户说「commit 到 github」「commit 一下原型版和新重构版」＝执行本文档的**两条流水线**。
> 这不是普通 git push——两个仓都有清洗/剔除/改名流程，跳过任何一步都会把垃圾或指纹推上公网。

## 一、仓与远端映射

| 本地 | 远端 | 分支 | 推送方式 |
|---|---|---|---|
| `D:\AI_station\推演agent`（本仓，dev 分支，无 remote） | `github.com/CardColony/cardcolony-prototype` | dev→master | **强推**（filter-repo 重写全史，必分叉） |
| `D:\CardColony`（重构版，**没有 .git 的裸目录**） | `github.com/CardColony/cardcolony-base` | master | **普通推送**（历史保留，从不清史） |

重构版没有本地 git——所有推送经由工作副本 `D:\Temp\base-replace`（含 .git，master 分支）。

提交身份（两仓统一）：`ksmwsm <ksmwsm@users.noreply.github.com>`，用
`git -c user.name=ksmwsm -c user.email=ksmwsm@users.noreply.github.com commit` 逐次传，
**不改全局 git config**。

## 二、原型版流水线

### 步骤

```bash
# 1. 本地提交（dev 分支）。pre-commit 钩子会跑事件契约校验（9 项，约 20-30s）
cd /d/AI_station/推演agent
git add -A -- . ':(exclude)trading-workspace' ':(exclude)trading-workspace/**' \
  ':(exclude)_cvbase' ':(exclude)_cvbase/**' ':(exclude)*robocopy*.log' \
  ':(exclude)*.lock' ':(exclude)*.tmp.json' ':(exclude)Temp*.json' ':(exclude)*.bak-*'
git commit -m "feat(原型): <实质内容摘要>"

# 2. 克隆到 Temp（N 递增：ls -d /d/Temp/prototype-push* 看现有编号）
cd /d/Temp && git clone "D:/AI_station/推演agent" prototype-push<N>
cd prototype-push<N> && git checkout dev

# 3. filter-repo 清洗
git filter-repo --force \
  --replace-text /d/Temp/prototype-push-replacements.txt \
  --invert-paths \
  --path-glob 'config/wb_exec*' \
  --path-glob 'docs/workbuddy*' \
  --path-glob 'docs/opencode*' \
  --path-glob 'docs/*wb_exec*' \
  --path 'docs/release-prep/宣发主导方案-v1.md'

# 4. 复核（必须两项都干净才能推）
grep -rIE '<指纹模式>' . | head        # 见下「指纹纪律」，结果应为空
ls config/wb_exec* 2>/dev/null          # 应不存在

# 5. 强推
git push --force https://github.com/CardColony/cardcolony-prototype.git dev:master
```

### 指纹纪律（最重要）

- 替换规则文件在 **`D:\Temp\prototype-push-replacements.txt`**——它**只存在于 Temp，永不入仓**。
  内容是「本机用户名.主机名→user-machine、linux home 路径→/home/user、主机名→testmachine」
  三类机器指纹的逐行映射。**本文档故意不写具体字符串**；文件丢了就自己 grep 仓内
  可疑的本机路径/主机名重建。
- **规则一动，全部历史指纹即变 ⇒ 与远端分叉只能强推。规则要稳定，别随手加行。**
- `src/api/wb_exec/` 源码和 `tests/test_wb_exec*` 按既定口径**保留**——剥的只是
  config 里的 wb_exec 配置和 docs 里的内部文档。
- 若规则没变且新提交不含新指纹，filter-repo 重写是确定性的，推送可能快进成功——正常。

### 事件契约 pre-commit 门

提交时钩子跑 `tests/test_event_catalog_coverage.py`：**`src/**/*.py` 里每个字面量事件类型
必须在 `config/event_catalog.json` 登记**（label/group/source/channel/triggerable + fields 契约）。
常见踩法：某个文件内的私有函数恰好叫 `_emit(...)`，会撞扫描正则产生**误报**——
改名（如 `_append_row`）即可，别为了过门注册假事件。真漏登记的新事件按
`rescue_refused` 同族格式补登。

### 原型仓排除清单（本地提交时）

| 模式 | 理由 |
|---|---|
| `trading-workspace/` | 实验运行垃圾（`_receipt_ab_work_*`） |
| `_cvbase/`、`_baseline/` | 可再生快照（`_baseline` 已在 .gitignore） |
| `*robocopy*.log` | 运行日志 |
| `*.lock` | 0 字节锁文件残留 |
| `*.tmp.json`、`Temp*.json` | 临时落盘 |
| `*.bak-*` | 手工配置备份 |

## 三、重构版流水线

### 步骤

```bash
# 1. 清空工作树（保留 .git）
cd /d/Temp/base-replace
find . -mindepth 1 -maxdepth 1 ! -name '.git' -exec rm -rf {} +

# 2. tar 灌入（排除清单见下；约 10-15 分钟，3 万+文件）
cd /d/CardColony && tar cf - <排除参数> . | (cd /d/Temp/base-replace && tar xf -) && echo FILLED-OK

# 3. 后处理
cd /d/Temp/base-replace
git checkout -- LICENSE                                   # 源仓无 LICENSE，恢复 Apache-2.0
fd -HI '^aux\.txt$' | while read f; do mv "$f" "${f%.txt}_.txt"; done   # aux 是 Windows 保留名
# 删掉所有 nul 文件（见地雷 2）
fd -HI '^nul$' | while read f; do rm -f "$f"; done

# 4. 暂存 + 核垃圾（计数必须为零或全是误报）
git add -A
git status --porcelain | grep -E '<垃圾模式>' | head

# 5. 提交 + 普通推送
git -c user.name=ksmwsm -c user.email=ksmwsm@users.noreply.github.com commit -m "重构基线同步：<实质内容>"
git push https://github.com/CardColony/cardcolony-base.git HEAD:master
```

### tar 排除参数（2026-12 版全量，按需增删）

```
--exclude='./cardcolony'          # ★ 符号链接指向仓自身，不排除=无限递归
--exclude='./tmp' --exclude='./tmp/*'        # Go 测试二进制 27M
--exclude='./mnt' --exclude='./mnt/*'        # 路径镜像副本事故
--exclude='./reference' --exclude='./reference/*'   # 第三方 pi 仓整份克隆 797M
--exclude='./D*' --exclude='./D*/*'          # D<PUA冒号> 递归副本（不影响小写 docs/deploy）
--exclude='./_before' --exclude='./_before/*' --exclude='./_acc1*' --exclude='./_acc1*/*'
--exclude='./_824_*' --exclude='./_scratch*' --exclude='./_tmp*'
--exclude='./.gocache' --exclude='./.gocache/*' --exclude='./.pytest_cache' --exclude='./.pytest_cache/*'
--exclude='./%TEMP%*' --exclude='./auditdbg*' --exclude='./_closure*'
--exclude='./.a14r2_scratch' --exclude='./.a14r2_scratch/*' --exclude='./.s7fdprobe' --exclude='./.s7fdprobe/*'
--exclude='./-p' --exclude='./.tmp' --exclude='./$null' --exclude='./-'
--exclude='./bin' --exclude='./bin/*' --exclude='*/bin' --exclude='*/bin/*'
--exclude='./components/shell/web/node_modules' --exclude='./components/shell/web/node_modules/*'
--exclude='./test/shell/node_modules' --exclude='./test/shell/node_modules/*'   # 第二处 node_modules，漏过一次 4894 文件
--exclude='./components/shell/web/dist' --exclude='./components/shell/web/dist/*'
--exclude='*__pycache__*' --exclude='*.pyc' --exclude='*.exe'
--exclude='./nul' --exclude='./components/shell/web/nul'
--exclude='card266_qa_test_*.txt' --exclude='./cmd/harnessprobe/_head.txt'
--exclude='*_gate_*_now.txt' --exclude='./_c1376_*' --exclude='./_e2e570_*'
--exclude='./components/shell/web/evidence.txt'
--exclude='./components/harness/_*.txt'      # 草稿 17 个
--exclude='*_spike*' --exclude='./robocopy*.log' --exclude='./Temprobocopy*.log'
--exclude='./time_std*.bin'                   # time 命令重定向事故（29 字节时间戳，混进过一次提交）
```

### 绝不能排除的（有过误伤教训）

- **`evidence/**/*.log` 和 `evidence/**/*_head.txt` 是正式证据**——曾因 `*.log` 宽排除
  误删 358 个证据文件。只允许精确排除 `./cmd/harnessprobe/_head.txt` 这一个草稿。
- `test/`、`tools/`、`works/`、`testdata/`、`decisions/` 里的内容是正式入库物
  （`works/work_073` 的报告、`.probe-tmp` 测试套件等都跟踪）。
- `README.md`/`LICENSE` 保留；`_` 前缀在 evidence/ 下的 `.txt` 是合法证据。

## 四、地雷清单（每个都实际炸过）

1. **符号链接递归**：源仓根目录有 `cardcolony -> /d/CardColony` 的 symlink，
   tar 会跟随它把整树无限复制进自身（`cardcolony/cardcolony/...`）。必须 `--exclude='./cardcolony'`。
   另有一个无害的 `deploy/assembly/config -> ../config`（小循环不可能，2 个小文件重复拷贝，可接受）。
2. **`nul` 文件让 git 崩**：`nul`/`aux` 是 Windows 保留设备名。`git add` 打开 `nul` 会 mmap 崩溃，
   整个暂存失败。灌入后先 `fd -HI '^nul$'` 全删（内容都是 stderr 重定向事故），
   `aux.txt` 改名 `aux_.txt`（内容合法，evidence 原件）。
3. **管道退出码掩盖 tar 失败**：`tar cf - ... | tar xf -` 的退出码只看最后一个命令——
   生产端崩了也会"成功"。**只信 `FILLED-OK` 标记出现 + 拷完后的文件计数**，别在拷贝中途下结论
   （文件按遍历顺序出现，evidence 拷一半时 tools/test 还不存在是正常的）。
4. **`D<PUA冒号>` 目录**：源仓有个目录名是 `D`+Unicode 私有区冒号（U+F03A），看着像 `D:`。
   是递归副本垃圾。`./D*` 排除能挡住，但 git 输出里它转义成 `D\357\200\272`，
   复核时用 `git ls-files | grep 357` 查。
5. **测试落盘混入**：`test/memory/mark/D;\AI_station\...` 这种路径编码目录是某次测试对
   真实 store 跑出的落盘，混进过提交。灌入后查 `git ls-files | grep -E 'D;'`，应为零。
6. **`file changed as we read it` 警告**：活系统在写证据导致，非致命，可继续。
7. **`nul` 不止根目录有**：子目录、甚至 evidence 树副本里都长（`contracts/record/nul`、
   `evidence/card_007/.../mut-c1/.../nul`）。灌入后用 `fd -HI '^nul$'` 全树扫，别只扫根。
   evidence 树副本内的 nul 一样删——git 在 Windows 上物理无法索引它，没有第二个选择。
8. **evidence 树副本是合法巨物**：root-acceptance 类证据会把整棵源码树拷进 evidence
   （单批 7000+ 文件），体量暴涨是正常的；但副本里的 `nul`/`node_modules` 仍按上面规则剔。
   evidence 内嵌套的小 `tmp/`（几十 K 的 .raw/.stdout 探针输出）是证据本体，**保留**。

## 五、网络抖动

推送偶发 `curl 55 Send failure` / connect timeout——先 `curl -o /dev/null -w %{http_code} https://github.com`
确认通（200），然后直接重试，历来重试即成功。

## 六、验证清单（推完后对照）

- [ ] 原型：推送输出 `dev -> master`；`git log` 确认新 hash 与本地 filter-repo 后 HEAD 一致
- [ ] 原型：指纹 grep 零残留、`config/wb_exec*` 不存在
- [ ] 重构：推送输出 `HEAD -> master` 且**没有** force 字样（普通推送）
- [ ] 重构：暂存垃圾复核为零（或逐条确认误报）；`D;`、`nul`、`aux.txt`、`cardcolony/cardcolony` 均为零
- [ ] 两仓提交信息写的是实质内容（改了什么模块/工具/证据），不是「增量同步」这种空话

## 七、源目录遗留垃圾（提醒用户清理，别自己动手删源仓）

`D:\CardColony`：`cardcolony` symlink（最危险）、`tmp/`、`mnt/`、`nul`×3、`_closure_build_*`、
`.a14r2_scratch`、`.s7fdprobe`、`D<PUA>`、`test/memory/mark/D;...`、`_before/`、`_acc1_*`、
`reference/`、`.gocache`。

`D:\AI_station\推演agent`：`trading-workspace/`、`_cvbase/`、robocopy 日志、`*.tmp.json`、
`Tempnavtest.json`、`config/*.lock`、`config/models.yaml.bak-*`。

## 八、推送副本管理

- `D:\Temp\prototype-pushN`：一次性，推完可删。
- `D:\Temp\base-replace`：**长期复用**（保留 .git，省得每次重新克隆+全量 objects）。
  每轮清空工作树重灌即可。
- `D:\Temp\prototype-push-replacements.txt`：**丢了要立刻重建**（grep 仓内指纹），
  否则下次推送会把机器指纹带上公网。
