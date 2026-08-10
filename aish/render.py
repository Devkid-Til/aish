"""终端呈现模块：把「AI 输出 / 命令输出怎么显示」从跑逻辑里分离出来。

对内只暴露语义化动词，调用方（agent 等）不必关心渲染细节：
  render_markdown(text)   把 AI 的自然语言回答按 Markdown 渲染到终端
                          （标题/粗体/代码块/列表/表格等，靠 rich）；
                          非 TTY（管道/重定向）时原样输出，不弄脏机器可读流。
  render_output(text)     展示一段命令输出：短则原样，超阈值折叠为首行摘要
                          + 「按 ? 查看」，用户要看时进内置分页器全屏翻看。

为什么折叠只能这样：终端是字符流，AI 看过的几百行一旦打出就没法「收回折叠」
（那是网页 DOM 的能力）。能做到的是「先摘要、按需查看全文」——这正是本模块做的。

readline 共存：rich 的分页器/prompt 与 readline 的 input() 各管一摊。进分页器前
必须先把终端交还正常模式，否则全屏翻看后 REPL 提示符会花。这里用 rich 的
Console.pager（其内部用 pydoc.pager，尊重 $PAGER/less），不与 readline 抢控制。
"""

from __future__ import annotations

import sys
from typing import Optional

from .executor import _ask

# 命令输出超过此行数即折叠为摘要（首行 + 统计），想看再进分页器。
COLLAPSE_THRESHOLD = 8

_console = None


def _get_console():
    """惰性构造 rich Console（避免 import 时即初始化，利于测试与非 TTY 环境）。"""
    global _console
    if _console is None:
        from rich.console import Console
        _console = Console()
    return _console


def render_markdown(text: str) -> None:
    """把 AI 的 Markdown 回答渲染到终端。

    - 是 TTY：用 rich Markdown 渲染（标题/粗体/代码块/列表/表格高亮）。
    - 非 TTY（输出被管道/重定向）：原样打印，不注入 ANSI，保持下游可读。
    渲染失败（rich 异常）时兜底原样打印——绝不让渲染问题吞掉 AI 的回答。
    """
    if not text:
        return
    if not sys.stdout.isatty():
        print(text)
        return
    try:
        from rich.markdown import Markdown
        _get_console().print(Markdown(text))
    except Exception:
        print(text)


def _first_line(text: str) -> str:
    for ln in text.splitlines():
        if ln.strip():
            return ln.strip()
    return ""


def render_output(text: str, threshold: int = COLLAPSE_THRESHOLD) -> None:
    """展示一段命令输出：短则原样，长则折叠为摘要、按需分页查看全文。

    摘要形态：<首行>  …（共 N 行，按 ? 查看全文，回车跳过）
    用户按 ?（含全角 ？）→ 进内置分页器（pydoc.pager / less）全屏翻看，q 退出。
    """
    if not text or not text.strip():
        return
    lines = text.splitlines()
    if len(lines) <= threshold or not sys.stdout.isatty():
        print(text)
        return

    # 折叠摘要
    from .ui import C
    print(f"{C.GRAY}{_first_line(text)}{C.RESET}")
    ans = _ask(f"{C.GRAY}…（共 {len(lines)} 行，按 ? 查看全文，回车跳过）：{C.RESET}")
    if ans in ("?", "？"):
        try:
            with _get_console().pager(styles=True):
                _get_console().print(text)
        except Exception:
            print(text)
