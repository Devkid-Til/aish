"""POSIX 平台上下文：OS / shell 描述。"""

from __future__ import annotations

import os
import platform


def os_desc() -> str:
    os_name = platform.system()
    if os_name == "Darwin":
        return f"macOS {platform.mac_ver()[0]}"
    return "Linux" if os_name == "Linux" else os_name


def shell_desc() -> str:
    return os.environ.get("SHELL", "").split("/")[-1] or "sh"
