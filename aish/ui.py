"""终端 UI 共享件：颜色常量等。

独立成模块以避免环：meta / agent / backend_ui / cli 都需要颜色，
若放在其中任一模块，其余模块 import 它就会产生不必要的耦合。
这里只放与「终端呈现」相关的纯常量/小工具，无任何依赖。
"""

from __future__ import annotations


class C:
    """ANSI 颜色/样式常量。用法：f"{C.RED}错误{C.RESET}"。"""
    BLUE = "\033[94m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    GRAY = "\033[90m"
    BOLD = "\033[1m"
    RESET = "\033[0m"
