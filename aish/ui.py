"""终端 UI 共享件：颜色常量等。

独立成模块以避免环：meta / agent / backend_ui / cli 都需要颜色，
若放在其中任一模块，其余模块 import 它就会产生不必要的耦合。
这里只放与「终端呈现」相关的纯常量/小工具，无任何依赖。
"""

from __future__ import annotations

import os


class C:
    """ANSI 颜色/样式常量。用法：f"{C.RED}错误{C.RESET}"。"""
    BLUE = "\033[94m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    GRAY = "\033[90m"
    BOLD = "\033[1m"
    RESET = "\033[0m"


def enable_vt_processing() -> None:
    """Windows 旧控制台默认不解析 ANSI 转义（VT 序列），彩色输出会显示成原始 `[90m` 等。

    Windows 10+ 的控制台其实支持 VT，但需显式开 ENABLE_VIRTUAL_TERMINAL_PROCESSING 标志。
    prompt_toolkit 初始化时会开，但 aish 的 banner 与命令输出早于它、且走 os.write 直写
    stdout，故在入口处主动开一次，保证全程彩色正常。POSIX 上 no-op（终端本就解析 ANSI）。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        for handle_id in (-11, -12):            # STD_OUTPUT_HANDLE / STD_ERROR_HANDLE
            handle = kernel32.GetStdHandle(handle_id)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
    except Exception:
        pass
