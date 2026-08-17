"""输入层模块：aish 的行编辑/补全/历史/幽灵建议，基于 prompt_toolkit。

取代原 readline 体系（cli 的 _enable_gnu_readline/_prime_next_input、completion 的
readline completer、prompt 的 _mark_invisible）。readline 没有幽灵文本 API，且
macOS 默认 libedit 按字节算宽度（中文退格删不干净）；prompt_toolkit 原生支持：
  - 幽灵文本（AutoSuggestFromHistory）：输入时灰色虚拟回显历史匹配，→/End 采纳。
  - 按显示宽度处理 CJK/宽字符：中文退格、光标定位天然正确（无需 gnureadline）。
  - 提示符 ANSI 宽度自算：无需 \x01\x02 手工包标记。

两类入口（职责正交）：
  read_line()  REPL 主输入——带幽灵建议 + Tab 补全（命令 Trie/路径）+ 历史。
  ask()        确认问答（执行确认/后端录入）——干净输入，不带建议/补全，避免干扰。

历史默认脱敏后落盘（settings.persist_history=True，可配）：写盘那一刻过 redact
门禁（密钥换占位符），内存留原文；跨会话 ↑ / 补全频次因此可持久。关掉则回退
纯内存（InMemoryHistory），进程退出即销毁。
"""

from __future__ import annotations

import os
from typing import List, Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.history import FileHistory, History, InMemoryHistory

from . import completion as _comp
from .config import COMMAND_HISTORY_FILE, load_settings
from .redact import redact

# 关掉 prompt_toolkit 的 CPR（光标位置查询）：它默认会往真终端发 DSR（ESC[6n）并等
# 终端回 CPR（ESC[行;列R）来算「光标下方可用行数」。aish 的命令输出是常驻 shell 后端
# 直写 stdout（绕过 prompt_toolkit），CPR 响应常在 prompt_toolkit 没在读 stdin 时回来，
# 漏成真终端上的 ^[[28;1R 乱码（U1）。之前想靠 OscParser 吞掉是修错了层——那个响应
# 根本不走 pty 输出流，而来自 prompt_toolkit 对真终端的查询。aish 自己的全屏渲染/直写
# 都不依赖这个高度计算，直接关掉：prompt_toolkit 不发 DSR，自然没有响应可漏。
os.environ["PROMPT_TOOLKIT_NO_CPR"] = "1"


class AishCompleter(Completer):
    """aish 补全器：命令位补命令名（Trie + 高频优先），参数位补文件路径。

    复用 completion 模块的 _build_trie/_sort_by_freq/_path_completions（与 readline
    无关的纯逻辑），只把「怎么算候选」换成 prompt_toolkit 的 Document 接口。
    """

    def get_completions(self, document: Document, complete_event):
        text = document.text_before_cursor
        stripped = text.lstrip()
        # 命令位：光标前（去左空格后）不含空格 → 还在敲第一个词（命令名）
        if " " not in stripped:
            word = stripped
            for name in _comp._sort_by_freq(_comp._build_trie().completions(word)):
                # start_position=-len(word)：替换已输前缀
                yield Completion(name, start_position=-len(word), display=name)
        else:
            # 参数位：取最后一个词作为路径前缀。尾部有空格（`cat `）时 split 丢掉
            # 空尾词，得判出来——此时前缀是 ""（补当前目录全部），不是上一词。
            if text != text.rstrip():
                word = ""
            else:
                word = text.split()[-1] if text.split() else ""
            for path in _comp._path_completions(word):
                # _path_completions 返回的候选以「目录/文件名+结尾符(/或空格)」形式；
                # 结尾空格是 readline 风格的隔离符，prompt_toolkit 不需要，剥掉。
                p = path.rstrip(" ")
                yield Completion(p, start_position=-len(word), display=p)


# 共享历史：幽灵建议/补全频次都从这里取。会话级单例只留历史（懒建 session，
# 避免每次输入重建 PromptSession 的开销）。历史本身也懒建（persist_history 决定
# 落盘 or 纯内存），避免 import 时就读写 settings/磁盘。


class _RedactingFileHistory(FileHistory):
    """落盘脱敏的命令历史：内存留原文，写盘那一刻过 redact 门禁。

    只脱盘、内存留原文（用户选择）：同会话 ↑ / 幽灵建议仍翻得出完整命令；跨会话
    从盘上重读自然是脱敏版——秘密已从盘上消失，这是脱敏的必然代价。exit/quit 这类
    控制词既不进内存（remove_last_history 摘）也不落盘（这里跳过）。
    """

    def store_string(self, string: str) -> None:
        if string.strip() in ("exit", "quit"):
            return                              # 控制词不落盘
        super().store_string(redact(string))


_history: Optional[History] = None


def _get_history() -> History:
    """懒建并复用历史单例。persist_history=True → 脱敏落盘；False → 纯内存（原行为）。"""
    global _history
    if _history is None:
        try:
            persist = bool(load_settings().get("persist_history", True))
        except Exception:
            persist = True
        if persist:
            try:
                COMMAND_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
                _history = _RedactingFileHistory(str(COMMAND_HISTORY_FILE))
            except OSError:
                _history = InMemoryHistory()     # 建目录/写盘失败 → 降级纯内存
        else:
            _history = InMemoryHistory()
    return _history


def _make_session() -> PromptSession:
    """构建主 REPL 会话：历史 + 补全 + 幽灵建议。"""
    return PromptSession(
        history=_get_history(),
        completer=AishCompleter(),
        auto_suggest=AutoSuggestFromHistory(),
        complete_while_typing=False,   # 仅 Tab 触发补全（幽灵建议已给即时反馈，不弹窗打扰）
    )


_session: Optional[PromptSession] = None


def _get_session() -> PromptSession:
    """懒建并复用主会话（首次输入才构建）。"""
    global _session
    if _session is None:
        _session = _make_session()
    return _session


def history_strings() -> List[str]:
    """返回历史命令字符串列表（供 completion 的频次统计，取代 readline 历史 API）。"""
    return list(_get_history().get_strings())


def remove_last_history() -> None:
    """把刚记入历史的最后一条摘掉（exit/quit 这类不该进 ↑ 历史的指令用）。

    prompt_toolkit 的 PromptSession.prompt 无「不记历史」开关——exit 会被默认 append。
    这里在读到 exit 后把它从 InMemoryHistory 移除。关键在内部结构：get_strings() 与
    补全/↑ 都读 `_loaded_strings`（新→旧序，append_string 把最新插在 [0] 头部）；
    `_storage` 是另一份无人读的副本。故要删 `_loaded_strings[0]`（最新那条），
    仅当它确实是 exit/quit 才删（避免误删用户上一条真实命令）。
    """
    h = _get_history()
    loaded = getattr(h, "_loaded_strings", None)
    if isinstance(loaded, list) and loaded and loaded[0] in ("exit", "quit"):
        loaded.pop(0)
        # _storage（旧→新序，最新在尾）同步摘尾，两份保持一致（虽 get_strings 不读它）。
        # 仅 InMemoryHistory 有 _storage；落盘历史无此属性，getattr 兜底跳过。
        storage = getattr(h, "_storage", None)
        if isinstance(storage, list) and storage and storage[-1] in ("exit", "quit"):
            storage.pop()


def read_line(prompt_str: str) -> str:
    """REPL 主输入：幽灵建议 + 补全 + 历史。抛 KeyboardInterrupt/EOFError 由 repl 捕获。

    prompt_str 是含 ANSI 颜色码的提示符——用 prompt_toolkit 的 ANSI 包装，
    让其正确计算显示宽度（无需 readline 的 \x01\x02 标记）。
    """
    return _get_session().prompt(ANSI(prompt_str))


def read_line_prefill(prompt_str: str, prefill: str) -> str:
    """REPL 主输入，预填 prefill（Ctrl+C 恢复半截输入）。同 read_line，仅多 default。"""
    return _get_session().prompt(ANSI(prompt_str), default=prefill)


def ask(prompt_str: str) -> Optional[str]:
    """确认问答输入：不带幽灵建议/补全（避免输 yes/no 时被干扰），返回 strip 或 None。

    None 表示用户中断（Ctrl+C/Ctrl+D）。新建轻量 session（无历史/建议/补全），
    不污染主 REPL 历史。
    """
    s = PromptSession(history=None, completer=None, auto_suggest=None)
    try:
        return s.prompt(ANSI(prompt_str)).strip()
    except (EOFError, KeyboardInterrupt):
        print()  # 换行，提示符不粘在输入行
        return None
