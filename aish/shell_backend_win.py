"""兼容 shim：Windows 实现已迁到 platform/windows/shell.py。保留旧 import 路径。"""

from __future__ import annotations

from .platform.windows.shell import (  # noqa: F401
    WindowsShellBackend, resolve_in_shell, rehash_shell,
    run_persistent, backend_cwd, prewarm,
    _PS_INJECT, _PS_COMMAND_TYPE_MAP, _RESOLVE_CACHE, _resolve_cache_clear,
)
