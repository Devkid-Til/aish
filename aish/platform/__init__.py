"""平台层入口：基础设施层通过本模块获取平台实现，不散落 sys.platform 判断。

按 sys.platform 选择 posix / windows 实现，暴露 facade（ShellBackend + run_persistent /
backend_cwd / prewarm / resolve_in_shell / rehash_shell）。新增平台（鸿蒙等）= 建
platform/<name>/ 包实现 base.py 接口 + 在这里注册。
"""

from __future__ import annotations

import sys


def is_windows() -> bool:
    return sys.platform == "win32"


if is_windows():
    from .windows.shell import WindowsShellBackend as ShellBackend
    from .windows.shell import (
        run_persistent, backend_cwd, prewarm, resolve_in_shell, rehash_shell,
    )
    from .windows.context import os_desc, shell_desc
    from .windows.pager import show_paged
    from .windows.appexec import is_valid_zero_byte_executable
else:
    from .posix.shell import PosixShellBackend as ShellBackend
    from .posix.shell import (
        run_persistent, backend_cwd, prewarm, resolve_in_shell, rehash_shell,
    )
    from .posix.context import os_desc, shell_desc
    from .posix.pager import show_paged

    def is_valid_zero_byte_executable(path: str) -> bool:
        """POSIX 无 App Execution Alias，0 字节文件必然不是可执行命令。"""
        return False


def get_backend():
    """返回当前平台的 ShellBackend 类。"""
    return ShellBackend


__all__ = [
    "ShellBackend", "run_persistent", "backend_cwd", "prewarm",
    "resolve_in_shell", "rehash_shell", "os_desc", "shell_desc",
    "get_backend", "is_windows", "show_paged", "is_valid_zero_byte_executable",
]
