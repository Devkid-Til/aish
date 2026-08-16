"""Windows 分页器：暂无真分页器，直接打印（Windows 控制台可滚动，分页非必需）。

rich 的 Console.pager 在 Windows 退回 more.com（交互式），与 prompt_toolkit 抢控制台，
表现为「什么都不显示」，故直打即可。若要真正的「q 退出回原位」分页，改用
prompt_toolkit 自带的分页器（第二步功能增强，见 render.py 的 /o）。
"""

from __future__ import annotations


def show_paged(text: str) -> None:
    """展示一段文本。当前直接打印（无 less；more.com 与 prompt_toolkit 冲突）。"""
    print(text)
