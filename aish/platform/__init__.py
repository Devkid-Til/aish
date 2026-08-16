"""平台层入口：基础设施层通过本模块获取平台实现，不散落 sys.platform 判断。

Phase 1 状态：工厂暂时指向现有模块（shell_backend / shell_backend_win），
Phase 2 会把实现迁入 platform/posix/ 与 platform/windows/。
"""

from __future__ import annotations

import sys


def is_windows() -> bool:
    return sys.platform == "win32"


def get_backend():
    """返回当前平台的 ShellBackend 类（PosixShellBackend / WindowsShellBackend）。"""
    if is_windows():
        from ..shell_backend_win import WindowsShellBackend
        return WindowsShellBackend
    from ..shell_backend import PosixShellBackend
    return PosixShellBackend
