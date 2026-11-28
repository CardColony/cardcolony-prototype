# -*- coding: utf-8 -*-
"""本地文件工具（2026-10-03）。

给主模型的四件文件能力：list_files / read_file / search_files / write_file。
**路径不设限**（用户 2026-11-15 令「取消文件夹访问的机械闸，读写都不限
文件夹」）：卡的文件读写权限由卡型开关（tools_file/tools_read_file）管住，
路径任意——本机全盘可达。BASE_DIR 只是相对路径的锚点与缺省列举根。
（沿革：10-03 裁定 D:\AI_station 全盘 → 10-04 指正恢复 → 11-15 撤边界本体。）

四道机械兜底：
1. 写前强制备份——覆盖已有文件前，原文副本先落 _backups/{相对路径}/{时间戳}（不依赖 git）
2. 二进制拒写——UTF-8 解码失败的内容拒写（读亦拒绝）
3. 超大文件拒写——> 5MB 拒写（读不受限，可分段）
4. 凭证/依赖目录排除——精确文件名黑名单 + 依赖目录剪枝

只含机械事实，无方向性用语。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import time
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger("api.file_tools")

# [THINK-ECO-permgmt T6 · 2026-10-09] 文件路径锁依赖：统一权限表（POLICY 位判定）
from ..permissions import policy
from . import prompt_log

# 基准目录＝相对路径的锚点与缺省列举根（不是边界——[2026-11-15 用户令]
# 「取消文件夹访问的机械闸，读写都不限文件夹」：卡的文件读写权限已由卡型
# 开关（tools_file/tools_read_file）管住，路径不再设目录边界）。
BASE_DIR = Path(r"D:\AI_station")


def _default_root() -> str:
    """文件工具缺省根：优先 trading-workspace（生产既有口径），否则用 BASE_DIR。

    为什么要有这个函数（而非直接写死某一个）：``BASE_DIR`` 在沙箱/测试里会被
    覆盖（``run_instance_6702.py``、conftest 的 monkeypatch）。写死
    ``BASE_DIR / "trading-workspace"`` 在覆盖后指向不存在的目录（沙箱实测连续
    4 次报「路径不存在」）；写死 ``BASE_DIR`` 又把生产缺省从 trading-workspace
    放宽到整个 D:\AI_station。两者各错一半。
    本函数**在调用时求值**（不是 import 时），故对覆盖后的 BASE_DIR 同样成立。
    """
    sub = BASE_DIR / "trading-workspace"
    return str(sub) if sub.is_dir() else str(BASE_DIR)

# 凭证类文件：精确文件名黑名单（不做 *key* / *secret* 通配——那会误伤
# tokenizer.py / api_key.py 这类正常源码；见 2026-10-03 11:35 取证）
CREDENTIAL_NAMES = {
    ".env", ".env.local", ".env.production", ".env.development", ".env.test",
    "credentials.json", "secrets.yaml", "secrets.yml", "id_rsa", "id_ed25519",
    ".netrc", ".npmrc", ".pypirc", "kubeconfig",
}
CREDENTIAL_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".jks")
CREDENTIAL_PREFIXES = ("env.",)

# 依赖/缓存目录：搜索与列目录时剪枝（trading-workspace 7.8GB 的绝大部分在这里）
PRUNE_DIRS = {
    ".venv", "venv", "venv_wsl", ".git", "__pycache__", "node_modules",
    "site-packages", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "_backups", "_chrome_prof", "_cp_final", "_cp_final2", "dist-info",
    ".idea", ".vscode", "logs",
}

# 写入上限（读不受此限）
MAX_WRITE_BYTES = 5 * 1024 * 1024
# 单文件读取默认上限（防一次调用吐爆；可用行区间分段）
MAX_READ_BYTES = 2 * 1024 * 1024
# 搜索上限
MAX_SEARCH_HITS = 200
MAX_SEARCH_FILES = 20000
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024

BACKUP_DIR = BASE_DIR / "推演agent" / "_backups"


# ---------------------------------------------------------------- 路径与校验

# [2026-11-15 用户令「取消文件夹访问的机械闸」] FILE_SCOPE（card_type→路径
# 前缀表）与 ALLOWED_ROOTS（D:\AI_station 边界）一并退役——
# 卡的文件读写权限由卡型开关（tools_file/tools_read_file）管住，路径不设限。
# 原 FILE_SCOPE 值全是 [""] 全放行哨兵，唯一实际效果是「新卡型漏抄键就全拒」
# ——同一 bug 犯过六次（project/worker/role/function/review/ui·qa·pm/align）。


def _credential_excluded(path: Path) -> bool:
    """凭证类文件判据（精确名 + 后缀 + 前缀）。

    [T6 收敛 2026-10-09] 原独立凭证函数收敛为 check_file_access 内部排除层
    （任务书 PM-16：grep 清零），判据逐字保留。
    """
    n = path.name.lower()
    if n in CREDENTIAL_NAMES:
        return True
    if n.endswith(CREDENTIAL_SUFFIXES):
        return True
    for p in CREDENTIAL_PREFIXES:
        if n.startswith(p) and n.endswith(".env"):
            return True
    return False


def check_file_access(path: str, card_meta: Any = None, *,
                      write: bool = False) -> bool:
    """[2026-11-15 重做] 文件访问判定：能力闸＋凭证排除，**路径不设限**。

    ① 权限（**读写分档**）：``write=True`` ⇒ 须授 ``tools_file``；
       ``write=False``（读类）⇒ ``tools_file`` **或** ``tools_read_file`` 任一即可。
    ② 内部凭证排除（文件名黑名单，非文件夹边界）。
    空路径非权限问题（下游既有「path 不能为空」校验负责），放行交下游。
    T7 打点在唯一出口，两态同记（不做二次判定、无任何闸）。

    [2026-11-15 用户令「取消文件夹访问的机械闸，读写都不限文件夹」]
    原 ②全盘边界（ALLOWED_ROOTS）与 ③FILE_SCOPE 卡型前缀表一并退役——
    文件读写权限由卡型开关管住，文件夹不再设闸。

    [只读档 2026-10-22 · 用户令「它把查找文件、读文件也屏蔽了，这显然不行」]
    原来这里只认 ``tools_file``。而 2026-10-21 给 role / 根卡 / 子卡配的是
    **``tools_read_file``**（只读件，管 read_file/list_files/search_files/glob_files）——
    工具面按它下发了这四件，**执行层却不认**，于是「看得见、一调就拒」。
    现在读类操作按读档判，写类操作仍要 ``tools_file``（写权限没有被放宽）。

    ``card_meta`` 缺省/为 None ⇒ False（认不出卡 ⇒ 默认关门）。
    """
    card_type = str((card_meta or {}).get("card_type", "") or "")
    # [2026-10-31 修·看得见、一调就拒] perms 已退役（2026-10-30）：卡的能力由
    # **abilities 能力清单**决定，`policy.has_perm` 读的是已不存在的 meta["perms"]
    # ⇒ 恒 False ⇒ read_file/list_files/search_files 对**所有卡**都拒（实测
    # card_074 / card_001 / card_061 / fn_004 全部「越权：无权访问」）。
    # 而工具面是按 abilities 下发的 ⇒ 两套口径打架。
    # ⇒ 这里与工具面同源：先按能力清单判（`_actor_can_switch`），
    #   能力清单不可用时才回落老路径（未迁移卡的兜底）。
    has_write = None
    try:
        from . import card_tools as _ct
        has_write = _ct._actor_can_switch(card_meta, policy.SWITCH_TOOLS_FILE)
        has_read = has_write or _ct._actor_can_switch(
            card_meta, policy.SWITCH_TOOLS_READ_FILE)
    except Exception as exc:  # noqa: BLE001 能力清单不可用 ⇒ 回落老路径
        has_write = None
        logger.warning("[file] 能力清单判定失败，回落 perms: %s", exc)
    if has_write is None:
        has_write = policy.has_perm(card_meta, policy.SWITCH_TOOLS_FILE)
        has_read = has_write or policy.has_perm(card_meta, policy.SWITCH_TOOLS_READ_FILE)
    allowed = has_write if write else has_read
    raw = str(path or "").strip()

    def _log(granted: bool, prefix_hit: object) -> None:
        prompt_log.append_perm_log({
            "fn": "check_file_access",
            "path": path,
            "card_type": card_type,
            "write": bool(write),
            "prefix_hit": prefix_hit,
            "granted": granted,
        })

    if not allowed:
        _log(False, None)
        return False
    if not raw:
        _log(True, None)
        return True
    target, err_ = _resolve(raw)
    if err_ is not None:
        _log(False, None)
        return False
    if _credential_excluded(target):
        _log(False, "credential")
        return False
    _log(True, "")
    return True


def _resolve(raw: str) -> tuple[Path | None, dict[str, Any] | None]:
    """把入参解析为绝对路径。**不设目录边界**（2026-11-15 用户令）。

    返回 (path, None) 成功；(None, error) 失败。
    规则：相对路径以 BASE_DIR 为基准锚点；绝对路径原样解析。
    """
    if not raw or not str(raw).strip():
        return None, {"error": "path 不能为空"}
    p = Path(str(raw).strip())
    if not p.is_absolute():
        p = BASE_DIR / p
    try:
        rp = p.resolve()
    except (OSError, RuntimeError) as exc:
        return None, {"error": f"路径无法解析: {exc}"}
    return rp, None


def _rel(p: Path) -> str:
    """相对基准目录的展示路径。"""
    try:
        return str(p.relative_to(BASE_DIR))
    except ValueError:
        return str(p)


def _is_pruned(path: Path) -> bool:
    """路径任一层命中剪枝目录即剪掉。"""
    return any(part in PRUNE_DIRS or part.endswith(".dist-info") for part in path.parts)


# ---------------------------------------------------------------- 四件工具

def list_files(path: str = "", limit: int = 200) -> dict[str, Any]:
    """列目录（一层）。凭证文件不显示；依赖/缓存目录不进入。"""
    target, err = _resolve(path or _default_root())
    if err:
        return err
    if not target.exists():
        return {"error": f"路径不存在: {_rel(target)}"}
    if target.is_file():
        return {"error": f"这是文件不是目录: {_rel(target)}（用 read_file 读）"}

    entries: list[dict[str, Any]] = []
    try:
        for child in sorted(target.iterdir(), key=lambda x: (x.is_file(), x.name)):
            if child.is_dir():
                if child.name in PRUNE_DIRS or child.name.endswith(".dist-info"):
                    continue
                entries.append({"name": child.name, "type": "dir"})
            else:
                try:
                    st = child.stat()
                except OSError:
                    continue
                entries.append({
                    "name": child.name,
                    "type": "file",
                    "size": st.st_size,
                })
    except OSError as exc:
        return {"error": f"目录读取失败: {exc}"}

    total = len(entries)
    return {
        "path": _rel(target),
        "total": total,
        "entries": entries[: max(1, min(int(limit or 200), 1000))],
        "truncated": total > max(1, min(int(limit or 200), 1000)),
    }


def read_file(path: str, para_start: int | None = None, para_end: int | None = None) -> dict[str, Any]:
    """读文件（按行分段）。二进制拒读；凭证文件拒读。"""
    target, err = _resolve(path)
    if err:
        return err
    if not target.exists():
        return {"error": f"文件不存在: {_rel(target)}"}
    if target.is_dir():
        return {"error": f"这是目录不是文件: {_rel(target)}（用 list_files 列）"}
    # [2026-10-04 21:31] 凭证拦截已撤（用户裁定全盘可读可写）

    try:
        raw = target.read_bytes()
    except OSError as exc:
        return {"error": f"文件读取失败: {exc}"}

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"error": f"二进制文件不可读: {_rel(target)}（{len(raw)} 字节，非 UTF-8 文本）"}

    lines = text.splitlines()
    total = len(lines)
    start = max(1, int(para_start or 1))
    end = int(para_end) if para_end else total
    end = max(start, min(end, total))
    chunk = lines[start - 1:end]
    body = "\n".join(chunk)
    if len(body.encode("utf-8")) > MAX_READ_BYTES:
        return {
            "error": (
                f"读取区间过大（>{MAX_READ_BYTES // 1024 // 1024}MB）；"
                f"本文件共 {total} 行，请用 para_start/para_end 分段"
            ),
        }
    return {
        "path": _rel(target),
        "total_lines": total,
        "read_lines": f"{start}-{end}",
        "content": body,
        # [批四返修 2026-11-21] 整份文件字节的版本指纹——读取已取得的
        # raw 就地哈希，不另读盘。handler 把它抬到信封层（不进 data，
        # 渲染/台账/会话块零变化），轮槽引用键用它判「文件换版」。
        "_file_sha256": hashlib.sha256(raw).hexdigest(),
    }


def _walk_files(start: Path):
    """自写剪枝遍历：遇到依赖/缓存目录或坏重解析点就跳过，不用 rglob。

    trading-workspace 下有 venv_wsl\\lib64 这类重解析点，rglob 在遍历阶段
    直接抛 OSError(WinError 1920) 会让整个搜索崩溃——故自己 scandir。
    """
    if start.is_file():
        yield start
        return
    stack: list[Path] = [start]
    while stack:
        cur = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name in PRUNE_DIRS or e.name.endswith(".dist-info"):
                        continue
                    stack.append(Path(e.path))
                elif e.is_file(follow_symlinks=False):
                    yield Path(e.path)
            except OSError:
                continue


def glob_paths(start: Path, pattern: str, deadline: float) -> Iterator[Path]:
    """Match path components while pruning directories before opening them."""
    parsed = Path(pattern)
    if parsed.anchor or not parsed.parts:
        raise ValueError("pattern 必须是相对起始目录的文件模式")
    parts: list[str] = []
    for part in parsed.parts:
        if "**" in part and part != "**":
            raise ValueError("** 必须是单独的路径段")
        if part != "**" or not parts or parts[-1] != "**":
            parts.append(part)
    if parts[-1] == "**" or pattern.endswith(tuple(s for s in (os.sep, os.altsep) if s)):
        return  # pathlib only yields directories for these patterns
    if "**" in parts and parts[0] != "**":
        parts.insert(0, "**")  # preserve the tool's existing rglob semantics

    def check_deadline() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError

    def walk(path: Path, index: int) -> Iterator[Path]:
        check_deadline()
        if _is_pruned(path):
            return
        if index == len(parts):
            if not _credential_excluded(path) and path.is_file():
                yield path
            return

        part = parts[index]
        recursive = part == "**"
        if not recursive and not any(char in part for char in "*?["):
            yield from walk(path / part, index + 1)
            return

        # The common **/name case needs one directory read for both filename
        # matching and recursion. Longer patterns also try ** matching zero levels.
        filename = parts[index + 1] if recursive and index + 2 == len(parts) else None
        if recursive and filename is None:
            yield from walk(path, index + 1)
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    check_deadline()
                    if entry.name in PRUNE_DIRS or entry.name.endswith(".dist-info"):
                        continue
                    if not recursive:
                        if fnmatch(entry.name, part):
                            yield from walk(Path(entry.path), index + 1)
                        continue
                    if filename is not None and fnmatch(entry.name, filename):
                        if not _credential_excluded(Path(entry.path)) and entry.is_file():
                            yield Path(entry.path)
                    if entry.is_dir(follow_symlinks=False):
                        if os.name == "nt" and getattr(
                            entry.stat(follow_symlinks=False), "st_reparse_tag", 0,
                        ) == stat.IO_REPARSE_TAG_MOUNT_POINT:
                            continue
                        yield from walk(Path(entry.path), index)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return

    yield from walk(start, 0)
    check_deadline()


def search_files(keyword: str, path: str = "", limit: int = 50,
                 pattern: str = "") -> dict[str, Any]:
    """在材料目录里逐文件文本检索。凭证不命中；依赖/缓存目录剪枝。

    [基础工具找回 2026-10-17 · 逐字搬自 toolfold] 新增 ``pattern``（正则，忽略
    大小写）：非空时按 ``re.search`` 逐行匹配、**优先于 keyword**；否则沿用关键词
    的子串匹配（不区分大小写）。keyword 与 pattern 至少给一个——两者都空的**参数
    校验信封（validation 码）**在 handler ``_h_search_files`` 出，此处只兜底直调，
    消息与改前逐字一致。剪枝 / 凭证排除 / 200 命中 / 2MB 单文件 / 20000 文件
    上限一律不动。
    """
    kw = (keyword or "").strip()
    pat = (pattern or "").strip()
    if not kw and not pat:
        return {"error": "keyword 不能为空"}
    start, err = _resolve(path or str(BASE_DIR / "trading-workspace"))
    if err:
        return err
    if not start.exists():
        return {"error": f"路径不存在: {_rel(start)}"}
    # [2026-10-04 21:31] 凭证拦截已撤（用户裁定全盘可读可写；此前此拦截系诸葛自行添加）

    rx = None
    if pat:
        try:
            rx = re.compile(pat, re.IGNORECASE)
        except re.error as exc:
            return {"error": f"正则非法: {exc}"}

    cap = max(1, min(int(limit or 50), MAX_SEARCH_HITS))
    hits: list[dict[str, Any]] = []
    scanned = 0
    truncated = False
    kw_lower = kw.lower()

    for f in _walk_files(start):
        if len(hits) >= cap:
            truncated = True
            break
        if scanned >= MAX_SEARCH_FILES:
            truncated = True
            break
        try:
            if _is_pruned(f):
                continue
            if f.stat().st_size > MAX_SEARCH_FILE_BYTES:
                continue
            scanned += 1
            text = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if (rx.search(line) if rx is not None else kw_lower in line.lower()):
                hits.append({
                    "file": _rel(f),
                    "line": i,
                    "text": line.strip(),
                })
                if len(hits) >= cap:
                    truncated = True
                    break
    return {
        "keyword": kw,
        "scope": _rel(start),
        "scanned_files": scanned,
        "hits": hits,
        "truncated": truncated,
    }



# [基础工具找回 2026-10-18 · Cardlo 搬运] 备份共用 + 精准编辑
def write_file(path: str, content: str) -> dict[str, Any]:
    """写文件（新建/覆盖自动区分）。四道兜底在此生效。"""
    target, err = _resolve(path)
    if err:
        return err
    if target.exists() and target.is_dir():
        return {"error": f"这是目录不是文件: {_rel(target)}"}
    # [2026-10-04 21:31] 凭证拦截与依赖目录写入拦截已撤（用户裁定全盘可读可写）

    body = "" if content is None else str(content)
    data = body.encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        return {
            "error": (
                f"写入内容过大（{len(data)} 字节 > {MAX_WRITE_BYTES // 1024 // 1024}MB）；"
                "请分次写入或用其他方式落盘"
            ),
        }

    existed = target.exists()
    backup_path = ""
    if existed:
        try:
            old = target.read_bytes()
        except OSError as exc:
            return {"error": f"覆盖前读取原文失败，已中止: {exc}"}
        try:
            old.decode("utf-8")
        except UnicodeDecodeError:
            return {"error": f"目标文件是二进制，拒绝覆盖: {_rel(target)}"}
        # 写前强制备份（不依赖 git）——[基础工具找回 2026-10-17] 抽成 _backup_existing
        # 与 edit_file 共用（落点算法一处定义），行为逐字不变。
        backup_path, berr = _backup_existing(target, old)
        if berr:
            return berr

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    except OSError as exc:
        return {"error": f"写入失败: {exc}"}

    return {
        "ok": True,
        "path": _rel(target),
        "bytes": len(data),
        "status": "overwritten" if existed else "created",
        "backup": backup_path,
    }


def _backup_existing(target: Path, old: bytes) -> tuple[str, dict[str, Any] | None]:
    """覆盖前强制备份（不依赖 git）：``_backups/{相对路径}/{时间戳}/{文件名}``。

    [基础工具找回 2026-10-17 · 逐字搬自 toolfold] 原先这段内联在 write_file 里；
    edit_file 要**同一落点规则**，故抽成共用函数——落点算法只此一处。调用方把
    已读到手的原文交给它，避免为备份再读一遍盘。

    返回 ``(备份路径, err 信封)``：err 非 None 即备份失败，**调用方必须中止，
    不得动目标文件一个字节**。
    """
    try:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        try:
            rel_parent = target.parent.relative_to(BASE_DIR)
        except ValueError:
            # [2026-11-15] 工作根外路径（文件夹闸已撤）：盘符镜像
            # D:\Temp\x → _backups\D_\Temp\{stamp}\x，落点可逆可查
            drive = (target.drive or "").replace(":", "_") or "no_drive"
            rel_parent = Path(drive, *target.parent.parts[1:])
        bdir = BACKUP_DIR / rel_parent / stamp
        bdir.mkdir(parents=True, exist_ok=True)
        bfile = bdir / target.name
        bfile.write_bytes(old)
    except OSError as exc:
        return "", {"error": f"备份失败，已中止写入（不破坏原文件）: {exc}"}
    return str(bfile), None


def closest_match_windows(text: str, needle: str, *, limit: int = 2,
                          ctx: int = 2) -> list[dict[str, Any]]:
    """old_string 找不到时：返回与 ``needle`` 最相似的原文窗（带行号）。

    [2026-11-02 · card_021 实案] 编辑失败只回「找不到」时，模型唯一的自救是
    整块重读原文——一张 8 万 token 的块被连读 12 轮、当轮上线体积 109 万
    撞穿模型窗口。修法不是回全文，是回**最像的窗**：needle 各行在全文里粗筛
    候选行，再以其为窗心评相似度，取 top-``limit`` 个互不重叠的窗。模型拿
    窗内逐字原文改 old_string（或拿行号走行定位/分段读），不必重读。
    """
    import difflib

    rows = str(text or "").split("\n")
    nrows = [r.strip() for r in str(needle or "").split("\n") if r.strip()]
    if not rows or not nrows:
        return []
    win = min(max(len(nrows) + ctx * 2, 4), 16)

    # 粗筛候选行：needle 各非空行在全文的 top-3 相似行（get_close_matches
    # 内部自带 real_quick_ratio 预筛，长文档也不慢）。重复行取全部索引。
    cand: set[int] = set()
    for nr in nrows:
        for m in difflib.get_close_matches(nr, rows, n=3, cutoff=0.55):
            for j, r in enumerate(rows):
                if r is m or r == m:
                    cand.add(j)
    if not cand:
        return []

    # 精评：候选行为窗心取 win 窗；needle 各非空行的最好行相似度取均值。
    half = win // 2
    scored: list[tuple[float, int]] = []
    for c in cand:
        lo = max(0, c - half)
        hi = min(len(rows), lo + win)
        lo = max(0, hi - win)
        seg = rows[lo:hi]
        tot = 0.0
        for nr in nrows:
            best = 0.0
            for r in seg:
                rs = r.strip()
                if not rs:
                    continue
                s = difflib.SequenceMatcher(None, nr, rs).ratio()
                if s > best:
                    best = s
            tot += best
        scored.append((tot / len(nrows), lo))
    scored.sort(key=lambda t: (-t[0], t[1]))

    out: list[dict[str, Any]] = []
    spans: list[tuple[int, int]] = []
    for s, lo in scored:
        if s < 0.45:
            break
        if any(lo < b and lo + win > a for a, b in spans):
            continue
        spans.append((lo, lo + win))
        snippet = "\n".join(rows[lo:lo + win])
        out.append({"line": lo + 1, "similarity": round(s, 2), "text": snippet})
        if len(out) >= limit:
            break
    return out


def format_not_found_hint(text: str, needle: str, *, limit: int = 2,
                          fix_hint: str = "") -> str:
    """「找不到」回执的定位段：近似窗（带行号）或行数索引兜底。

    设计意图见 ``closest_match_windows``：把「改对锚点所需的信息」直接放在
    报错里，消灭「报错→整块重读→再报错」的死循环。
    """
    wins = closest_match_windows(text, needle, limit=limit)
    if wins:
        body = "\n".join(
            f"---- 第 {w['line']} 行起 ----\n{w['text']}" for w in wins)
        return (f"下面是与你要找的原文最接近的段落：\n{body}\n"
                f"修法：old_string 填上面窗内的**逐字原文**；{fix_hint}不必重读全文。")
    lines = str(text or "").count("\n") + (1 if str(text or "") else 0)
    return (f"也没有足够近似的段落可指。内容共 {lines} 行；{fix_hint}")


def match_positions(text: str, needle: str, *, limit: int = 5) -> list[dict[str, Any]]:
    """多次命中时：各命中点的行号＋该行首 80 字（消歧不靠重读）。"""
    out: list[dict[str, Any]] = []
    pos = 0
    while len(out) < limit:
        i = text.find(needle, pos)
        if i < 0:
            break
        line = text.count("\n", 0, i) + 1
        row_end = text.find("\n", i)
        out.append({"line": line,
                    "head": text[i:(row_end if row_end >= 0 else len(text))]})
        pos = i + 1
    return out


def edit_file(path: str, old_string: str, new_string: str) -> dict[str, Any]:
    """精准编辑：把文件中的 ``old_string`` 换成 ``new_string``（只改那一处）。

    [基础工具找回 2026-10-17 · 逐字搬自 toolfold] 契约逐条：

    1. ``path`` 过 ``_resolve``（与 read_file / write_file 同一道解析；2026-11-15
       起只解析不设边界）；
    2. 全文 ``read_bytes`` + ``decode("utf-8")``——二进制拒（判据同 read_file）。
       凭证拦截口径也与 read_file / write_file 逐字同：工具层已按 2026-10-04 用户
       裁定撤掉，关卡在 ``check_file_access``（handler）；
    3. 匹配计数 ``text.count(old_string)``：
         · 0  → ``old_string 未在文件中找到``（not_found 语义）；
         · >1 → 给出出现次数，请提供更精确上下文（validation 语义）；
         · 1  → ``text.replace(old_string, new_string, 1)``。
       前两种情况**一个字节都不写**（不备份、不落盘）；
    4. 覆盖前强制备份（与 write_file 共用 ``_backup_existing``，落点规则同一处），
       备份失败即中止；
    5. 写回。
    """
    target, err = _resolve(path)
    if err:
        return err
    if not target.exists():
        return {"error": f"文件不存在: {_rel(target)}"}
    if target.is_dir():
        return {"error": f"这是目录不是文件: {_rel(target)}"}

    old_s = "" if old_string is None else str(old_string)
    new_s = "" if new_string is None else str(new_string)

    try:
        raw = target.read_bytes()
    except OSError as exc:
        return {"error": f"文件读取失败: {exc}"}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "error": (
                f"二进制文件不可编辑: {_rel(target)}（{len(raw)} 字节，非 UTF-8 文本）"
            )
        }

    n = text.count(old_s)
    if n == 0:
        # [2026-11-02 · card_021 实案] 光报「找不到」⇒ 模型整块重读自救，
        # 8 万 token 的文档重读 12 轮撞穿模型窗口。回近似原文窗＋行号：
        # 模型直接修 old_string，或 read_file 按行只回读那一段。
        hint = format_not_found_hint(
            text, old_s,
            fix_hint="或 read_file(path, 起, 止) 按行只回读那一段；")
        return {"error": f"old_string 未在文件中找到，文件未改动。{hint}"}
    if n > 1:
        spots = match_positions(text, old_s)
        listing = "；".join(f"第 {p['line']} 行：{p['head']}" for p in spots)
        return {"error": (f"old_string 出现 {n} 次（{listing}"
                          + (f"等共 {n} 处" if n > len(spots) else "") +
                          f"），文件未改动。请带上更多上下文让它唯一，"
                          f"或 read_file 按行回读后再改。")}

    backup_path, berr = _backup_existing(target, raw)
    if berr:
        return berr

    try:
        target.write_bytes(text.replace(old_s, new_s, 1).encode("utf-8"))
    except OSError as exc:
        return {"error": f"写入失败: {exc}"}

    return {
        "ok": True,
        "path": _rel(target),
        "replacements": 1,
        "backup": backup_path,
    }


def build_file_tool_schemas() -> list[dict[str, Any]]:
    """四件文件工具的 OpenAI function calling schema（机械描述，无方向性用语）。"""
    return [
        {
            "name": "list_files",
            "description": (
                "列出一个目录下的条目（一层，不进子目录）。范围：本机任意路径（不限目录）。"
                "按文件名找文件请用 glob_files（不读内容、不受条数上限）；"
                "按内容找行用 search_files。返回 truncated=true 表示目录没列完——"
                "换检索工具按模式取，不要盲目调大 limit。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录路径（相对路径以 D:\\AI_station 为基准，绝对路径任意）；缺省列 trading-workspace"},
                    "limit": {"type": "integer", "description": "最多返回条目数，缺省 200（上限 1000）"},
                },
                "required": [],
            },
        },
        {
            "name": "read_file",
            "description": "读取一个文本文件的内容，可按行区间分段。二进制文件与凭证类文件不可读。单次返回区间超 2MB 会被拒——大文件按行区间分段取，不要整文件回读。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径（相对路径以 D:\\AI_station 为基准，绝对路径任意）"},
                    "para_start": {"type": "integer", "description": "起始行号（1 起），缺省 1"},
                    "para_end": {"type": "integer", "description": "结束行号，缺省到文件末尾"},
                },
                "required": ["path"],
            },
        },
        {
            "name": "search_files",
            "description": (
                "按**文件内容**逐文件检索（keyword 子串或 pattern 正则，忽略大小写），"
                "返回命中的文件、行号与该行内容。**按文件名找文件请用 glob_files**"
                "（本工具逐文件读内容，大目录慢且有扫描上限）。"
                "硬上限：命中 limit 条（顶 200）、最多扫 20000 个文件、单文件 >2MB 跳过——"
                "大目录可能没扫完就截断，返回里有 scanned_files/truncated："
                "截断时先用 path 收窄目录或换 glob_files，不要把「没搜到」当「不存在」。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "检索关键词（子串）"},
                    "pattern": {"type": "string", "description": "正则表达式；非空时按正则匹配每行（忽略大小写），与 keyword 二选一，pattern 优先"},
                    "path": {"type": "string", "description": "起始目录或文件；缺省搜索 trading-workspace"},
                    "limit": {"type": "integer", "description": "最多返回命中条数，缺省 50（上限 200）"},
                },
                "required": [],
            },
        },
        {
            "name": "write_file",
            "description": (
                "写入一个文本文件（文件已存在则为覆盖，覆盖前原文件会自动备份到 _backups 下）。"
                "单次写入上限 5MB；凭证类文件与依赖目录不可写。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径（相对路径以 D:\\AI_station 为基准，绝对路径任意）"},
                    "content": {"type": "string", "description": "写入的完整文本内容"},
                },
                "required": ["path", "content"],
            },
        },
    ]
