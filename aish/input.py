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

历史只存内存（InMemoryHistory），与 Memory 同生命周期，进程退出即销毁——
不落盘，符合「命令历史绝不持久化」的隐私约束。
"""

from __future__ import annotations

from typing import List, Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings

from . import completion as _comp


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


# 模块级共享历史：幽灵建议/补全频次都从这里取。会话级单例只留历史（懒建 session，
# 避免每次输入重建 PromptSession 的开销）。
_history = InMemoryHistory()


def _make_key_bindings() -> KeyBindings:
    """Tab 智能分派：有幽灵建议时优先采纳它，否则走常规补全。

    默认下 prompt_toolkit 把 Tab 绑给补全器；而 AutoSuggestFromHistory 的灰色幽灵
    建议只能用 →/End/Ctrl+F 采纳——于是「幽灵建议可见时按 Tab」会去开补全菜单
    （光标后没文本时菜单还是空的），幽灵建议永远吃不掉（用户反馈「只能看不能用」）。
    这里给 Tab 加条件：有幽灵建议 → 采纳幽灵建议；没有 → 正常补全。
    """
    kb = KeyBindings()

    @Condition
    def _suggestion_available() -> bool:
        from prompt_toolkit.application import get_app
        buf = get_app().current_buffer
        return (buf.suggestion is not None
                and len(buf.suggestion.text) > 0
                and buf.document.is_cursor_at_the_end)

    @kb.add("tab", filter=_suggestion_available)
    def _accept_suggestion(event) -> None:
        # 与官方 fish 式采纳一致：把幽灵建议文本插进 buffer（Buffer 无公开 accept 方法）
        buf = event.current_buffer
        suggestion = buf.suggestion
        if suggestion:
            buf.insert_text(suggestion.text)

    return kb


def _make_session() -> PromptSession:
    """构建主 REPL 会话：历史 + 补全 + 幽灵建议。"""
    return PromptSession(
        history=_history,
        completer=AishCompleter(),
        auto_suggest=AutoSuggestFromHistory(),
        complete_while_typing=False,   # 仅 Tab 触发补全（幽灵建议已给即时反馈，不弹窗打扰）
        key_bindings=_make_key_bindings(),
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
    return list(_history.get_strings())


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
