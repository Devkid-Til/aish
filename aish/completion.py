"""Tab 补全模块：让 aish 的输入行像真 shell 一样可补全。

两类补全：
  1. 行首（命令位）：补**命令名**——来自 $PATH 里的可执行文件 + shell 内建命令。
     数据结构用**前缀树（Trie）**：补全每次按键都触发，Trie 的前缀查找是 O(L)
     （L=已输前缀长度），与命令总数无关——这是命令补全的最优结构（用户点名）。
  2. 非行首（参数位）：补**文件/目录路径**——文件名首词 + readline 默认文件名补全，
     目录结尾补 /，文件结尾补空格。

性能考量：$PATH 命令列表（Trie）构建一次后**缓存**（模块级），不每次按键重扫
磁盘；路径补全只列当前目录一层（os.listdir），不递归。后台首次构建放懒触发——
第一次按 Tab 才扫 PATH，避免拖慢 REPL 启动。

接入方式：cli 在启用 readline 后调 install_completion()，注册自定义 completer。
只在使用 GNU readline 时生效（libedit 补全接口不同，静默跳过）。
"""

from __future__ import annotations

import os
import shutil
from typing import Dict, List, Optional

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


def _build_trie() -> _Trie:
    """扫 $PATH 可执行文件 + 内建命令，构建命令名 Trie。只构建一次（缓存）。"""
    global _trie
    if _trie is not None:
        return _trie
    t = _Trie()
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
                    t.insert(name)
        except OSError:
            continue
    for b in _BUILTINS:
        t.insert(b)
    _trie = t
    return t


def _path_completions(prefix: str) -> List[str]:
    """参数位路径补全：目录结尾补 /，文件结尾补空格。"""
    # 拆出目录部分与已输的文件名前缀
    expanded = os.path.expanduser(prefix)
    dirname, partial = os.path.split(expanded)
    search_dir = dirname or "."
    disp_dir = (dirname + os.sep) if dirname else ""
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


def _complete(text: str, state: int) -> Optional[str]:
    """readline 补全回调：返回第 state 个候选（None 表示没有更多）。

    用 readline 的行缓冲判断光标处是命令位还是参数位，决定补命令还是补路径。
    """
    import readline
    line = readline.get_line_buffer()
    beg = readline.get_begidx()

    if state == 0:
        # 计算候选列表并缓存到函数属性（readline 会对同一前缀连调多次 state=0,1,2...）
        stripped = line[:beg].strip()
        if " " not in stripped and beg == 0 or (beg > 0 and " " not in line[:beg]):
            # 命令位：补命令名（Trie）
            _complete.matches = _build_trie().completions(text)
            _complete.matches = [m + " " for m in _complete.matches]
        else:
            # 参数位：补路径
            _complete.matches = _path_completions(text)
    try:
        return _complete.matches[state]
    except (IndexError, AttributeError):
        return None


_complete.matches: List[str] = []


def install_completion() -> bool:
    """注册 readline 补全。仅 GNU readline 下有效；成功返回 True。"""
    try:
        import readline
    except ImportError:
        return False
    if not hasattr(readline, "set_completer"):
        return False
    try:
        readline.set_completer(_complete)
        # Tab 触发补全；补全定界符去掉 / 和 ~ 让路径能作为整体被补
        readline.parse_and_bind("tab: complete")
        readline.set_completer_delims(" \t\n\"'@$><=;|&{(")
        return True
    except Exception:
        return False
