"""POSIX 分页器：rich 的 Console.pager（尊重 $PAGER/less，q 退出回原位）。

基础设施层（render.py）不感知平台，/o 回看全文时调平台 facade 的 show_paged()。
本模块是 POSIX 实现：真正的全屏分页器。分页器不可用（无 $PAGER/less）时兜底直打。
"""

from __future__ import annotations

_console = None


def _get_console():
    """惰性构造 rich Console（避免 import 即初始化，利于测试与启动）。"""
    global _console
    if _console is None:
        from rich.console import Console
        _console = Console()
    return _console


def show_paged(text: str) -> None:
    """在分页器里展示一段文本（q 退出回原位）。分页失败兜底原样打印。"""
    try:
        with _get_console().pager(styles=True):
            _get_console().print(text)
    except Exception:
        print(text)
