"""兼容 shim：真实现已迁到 platform/posix/shell.py 与 platform/windows/shell.py。

保留此文件让 executor / agent / cli / context / fullscreen / router 及测试的旧 import
路径（`from aish.shell_backend import ...`）继续工作。新代码请改用
`from aish.platform import ...`。
"""

from __future__ import annotations

from .platform import (
    ShellBackend, run_persistent, backend_cwd, prewarm,
    resolve_in_shell, rehash_shell,
)
from .osc import (
    OscParser, IDLE, IN_PROMPT, IN_CMD, IN_OUTPUT, _real_tty_size,
    _ESC, _OSC_START, _BEL, _ST, _WHENCE_KINDS, _parse_whence,
)

# POSIX 专属助手（仅测试/兼容用；Windows 无 pty，不能无条件 import posix.shell）。
import sys as _sys
if _sys.platform != "win32":
    from .platform.posix.shell import _wrap_line_interactive, _detect_shell, _set_winsize
