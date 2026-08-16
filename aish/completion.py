"""Tab 补全的纯逻辑：命令名 Trie + 路径补全 + 频次排序（与行编辑库无关）。

两类补全：
  1. 行首（命令位）：补**命令名**——来自 $PATH 里的可执行文件 + shell 内建命令。
     数据结构用**前缀树（Trie）**：补全每次按键都触发，Trie 的前缀查找是 O(L)
     （L=已输前缀长度），与命令总数无关——这是命令补全的最优结构（用户点名）。
  2. 非行首（参数位）：补**文件/目录路径**——目录结尾补 /，文件结尾补空格。

性能考量：$PATH 命令列表（Trie）构建一次后**缓存**（模块级），不每次按键重扫
磁盘；路径补全只列当前目录一层（os.listdir），不递归。首次按 Tab 懒触发构建。

接入方式：本模块只做「怎么算候选」的纯逻辑，不碰行编辑库。由 input 模块的
AishCompleter（prompt_toolkit）包装这些函数注册成补全器。频次数据源是
input 模块的 prompt_toolkit 历史（InMemoryHistory），不再是 readline。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from typing import Dict, List, Optional

from .config import CMD_INDEX_FILE

# shell 内建命令（不全在 $PATH，但应可补全）。与 router 的 _SHELL_BUILTINS 呼应，
# 这里只列「用户会敲」的常见内建，保持补全候选干净。
_BUILTINS = (
    "cd", "pwd", "echo", "export", "alias", "unalias", "set", "unset",
    "source", "history", "jobs", "fg", "bg", "kill", "wait", "exit",
    "type", "which", "umask", "test", "true", "false", "read", "eval", "exec",
)


class _Trie:
    """前缀树：命令名补全。insert O(L)，prefix 查询 O(L + 命中数)。"""

    __slots__ = ("children", "terminal")

    def __init__(self) -> None:
        self.children: Dict[str, "_Trie"] = {}
        self.terminal = False          # 该节点是否是一个完整命令的结尾

    def insert(self, word: str) -> None:
        node = self
        for ch in word:
            node = node.children.setdefault(ch, _Trie())
        node.terminal = True

    def _collect(self, node: "_Trie", prefix: str, out: List[str]) -> None:
        if node.terminal:
            out.append(prefix)
        for ch, child in node.children.items():
            self._collect(child, prefix + ch, out)

    def completions(self, prefix: str) -> List[str]:
        node = self
        for ch in prefix:
            if ch not in node.children:
                return []
            node = node.children[ch]
        out: List[str] = []
        self._collect(node, prefix, out)
        return out


_trie: Optional[_Trie] = None          # 命令名 Trie（懒构建 + 缓存）
_trie_fp: Optional[str] = None         # 构建 Trie 时的 $PATH 指纹（变了就重建）
_freq_cache: Optional[Dict[str, int]] = None   # 命令频次（懒统计 + 缓存）


def _command_frequencies() -> Dict[str, int]:
    """统计本进程命令历史里各「命令名」的执行频次（用于补全高频优先）。

    来源：input 模块的 prompt_toolkit in-memory 历史（REPL 里已执行过的命令）。
    只取每条的首词（命令名），忽略参数。懒统计 + 缓存；每轮输入后由 bump_freq
    增量更新，避免每次补全重扫历史。
    """
    global _freq_cache
    if _freq_cache is not None:
        return _freq_cache
    freq: Dict[str, int] = {}
    try:
        from .input import history_strings
        for item in history_strings():
            item = (item or "").strip()
            first = item.split(None, 1)[0] if item else ""
            if first:
                freq[first] = freq.get(first, 0) + 1
    except Exception:
        pass
    _freq_cache = freq
    return freq


def bump_freq(command: str) -> None:
    """一条命令执行后，手动累加其频次（避免每次补全都重扫历史）。

    由 repl 在命令执行后调用。_freq_cache 为 None（尚未统计）时跳过——
    下次 _command_frequencies 全量统计会覆盖。
    """
    if _freq_cache is None:
        return
    first = command.strip().split(None, 1)[0] if command.strip() else ""
    if first:
        _freq_cache[first] = _freq_cache.get(first, 0) + 1


def _sort_by_freq(names: List[str]) -> List[str]:
    """按执行频次降序排序候选（频次相同保持字典序稳定）。高频命令排前。"""
    freq = _command_frequencies()
    return sorted(names, key=lambda n: (-freq.get(n, 0), n))


def _path_fingerprint() -> str:
    """当前 $PATH 的指纹：目录集合 + 各目录 mtime。PATH 变了/装了新命令（目录
    mtime 变）指纹就变——它就是「变化检测器」，不用另起线程轮询。hash 用 md5
    （跨进程稳定；内置 hash() 每次进程随机盐，不能当持久指纹）。"""
    h = hashlib.md5()
    for d in sorted(os.environ.get("PATH", "").split(os.pathsep)):
        if not d:
            continue
        h.update(d.encode("utf-8", "replace"))
        try:
            st = os.stat(d)
            h.update(str(int(st.st_mtime_ns)).encode())
        except OSError:
            h.update(b"?")          # 目录消失也算一种状态
    return h.hexdigest()


def _scan_path_names() -> List[str]:
    """扫 $PATH 拿可执行命令名列表（不含内建）。构建 Trie 的原始数据源。"""
    names: List[str] = []
    seen = set()
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d or not os.path.isdir(d):
            continue
        try:
            for name in os.listdir(d):
                if name in seen:
                    continue
                full = os.path.join(d, name)
                if os.path.isfile(full) and os.access(full, os.X_OK):
                    seen.add(name)
                    names.append(name)
        except OSError:
            continue
    return names


def _load_cmd_index(fp: str) -> Optional[List[str]]:
    """读命令名索引缓存；文件缺失/损坏/指纹不符 → None（回退真扫）。"""
    try:
        data = json.loads(CMD_INDEX_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # ValueError 同时覆盖 json.JSONDecodeError（损坏 JSON）与 UnicodeDecodeError
        # （非 UTF-8 字节/半截写入）——否则后者穿透导致补全永久崩溃、走不到回退真扫。
        return None
    if not isinstance(data, dict) or data.get("fp") != fp:
        return None
    names = data.get("names")
    if isinstance(names, list) and all(isinstance(x, str) for x in names):
        return names
    return None


def _save_cmd_index(fp: str, names: List[str]) -> None:
    """把扫出的命令名列表落盘缓存（best-effort，失败静默——缓存只是提速，非正确性）。"""
    try:
        CMD_INDEX_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CMD_INDEX_FILE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"fp": fp, "names": names}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, CMD_INDEX_FILE)   # 原子替换，避免中途崩溃留半截坏缓存
    except (OSError, ValueError):
        # ValueError 覆盖 UnicodeEncodeError（os.listdir 对非 UTF-8 文件名返回 surrogate str）
        pass


def _build_trie() -> _Trie:
    """构建命令名 Trie（$PATH 可执行文件 + 内建命令）。

    每次调用先算 $PATH 指纹：没变就复用内存里的 _trie（每按键 O(1) 命中）；变了
    （PATH 变/装新命令/首建）→ 先试磁盘缓存（指纹命中直接读列表，省 ~240ms 的
    os.listdir 冷扫），失配才真扫 $PATH 并回写缓存。这样「刷新」由指纹变化触发，
    不需要常驻后台线程——正是「每次变化时触发一次刷新」。
    """
    global _trie, _trie_fp
    fp = _path_fingerprint()
    if _trie is not None and _trie_fp == fp:
        return _trie
    names = _load_cmd_index(fp)
    if names is None:
        names = _scan_path_names()
        _save_cmd_index(fp, names)
    t = _Trie()
    for n in names:
        t.insert(n)
    for b in _BUILTINS:
        t.insert(b)
    _trie = t
    _trie_fp = fp
    return t


def _path_completions(prefix: str) -> List[str]:
    """参数位路径补全：目录结尾补 /，文件结尾补空格。"""
    # 拆出目录部分与已输的文件名前缀
    expanded = os.path.expanduser(prefix)
    dirname, partial = os.path.split(expanded)
    search_dir = dirname or "."
    # 展示用目录前缀：dirname 已是 "/"（根）或 ".../"（带尾斜杠）时不再追加 os.sep，
    # 否则拼成 "//usr" 或 "dir//file"。只在 dirname 非空且不以 / 结尾时补一个 /。
    if not dirname:
        disp_dir = ""
    elif dirname.endswith(os.sep):
        disp_dir = dirname                      # 根 "/" 或已带尾斜杠：直接用
    else:
        disp_dir = dirname + os.sep
    out = []
    try:
        for name in os.listdir(search_dir or "."):
            if not name.startswith(partial):
                continue
            full = os.path.join(search_dir, name)
            suffix = os.sep if os.path.isdir(full) else " "
            out.append(disp_dir + name + suffix)
    except OSError:
        pass
    return sorted(out)
