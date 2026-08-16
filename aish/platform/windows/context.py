"""Windows 平台上下文：OS / shell 描述。"""

from __future__ import annotations

import os
import platform


def os_desc() -> str:
    return f"Windows {platform.release()}"


def shell_desc() -> str:
    # PowerShell 会设 $PSModulePath（5.1 与 7+ 都有）；否则退回 cmd（COMSPEC）。
    if os.environ.get("PSModulePath"):
        return "PowerShell"
    return os.environ.get("COMSPEC", "").split("\\")[-1] or "cmd"
