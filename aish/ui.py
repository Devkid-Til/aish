"""终端 UI 共享件：颜色常量 + 动态编码写 stdout。

独立成模块以避免环：meta / agent / backend_ui / cli 都需要颜色，
若放在其中任一模块，其余模块 import 它就会产生不必要的耦合。
这里只放与「终端呈现」相关的纯常量/小工具，无任何 aish 依赖（是叶子模块，
shell 后端 / fullscreen / executor 都可安全 import，不会环）。
"""

from __future__ import annotations

import sys


class C:
    """ANSI 颜色/样式常量。用法：f"{C.RED}错误{C.RESET}"。"""
    BLUE = "\033[94m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    GRAY = "\033[90m"
    BOLD = "\033[1m"
    RESET = "\033[0m"


def write_stdout(text: str) -> None:
    """动态编码写 stdout：走 sys.stdout（Windows 用 WriteConsoleW，自动适配 GBK/UTF-8），
    替代 os.write(1, utf-8) 的硬编码——硬编码 UTF-8 在 GBK 控制台会乱码。"""
    sys.stdout.write(text)
    sys.stdout.flush()
