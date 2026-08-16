"""Windows 终端控制：VT（虚拟终端）处理。"""

from __future__ import annotations

import os


def enable_vt_processing() -> None:
    """Windows 旧控制台默认不解析 ANSI 转义（VT 序列），彩色输出会显示成原始 `[90m` 等。

    Windows 10+ 控制台支持 VT，但需显式开 ENABLE_VIRTUAL_TERMINAL_PROCESSING 标志。
    POSIX 上 no-op（终端本就解析 ANSI）。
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
