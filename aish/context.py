"""上下文模块：收集轻量环境信息，注入 LLM 让生成的命令更贴合实际。

设计原则：
  - 轻量：收集必须快（每次翻译都要用），不跑重型命令。
  - 有用：只放对「生成正确命令」真正有帮助的信息。
  - 安全：不放敏感信息（路径已含用户名属正常，但不读文件内容、不读 env）。
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from pathlib import Path


def _git_info(cwd: str) -> str:
    """若在 git 仓库里，返回分支与改动概况；否则返回空串。带超时，异常即空。"""
    if not shutil.which("git"):
        return ""
    try:
        # 是否仓库 + 当前分支
        branch = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=2,
        )
        if branch.returncode != 0:
            return ""
        branch_name = branch.stdout.strip()

        # 工作区是否干净（porcelain 为空即干净）
        status = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain"],
            capture_output=True, text=True, timeout=2,
        )
        dirty = "有未提交改动" if status.stdout.strip() else "工作区干净"
        return f"git 仓库：分支 {branch_name}，{dirty}"
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _available_tools() -> str:
    """列出常用工具里当前已装的，帮助 AI 优先选用存在的命令。"""
    candidates = [
        "git", "docker", "kubectl", "ffmpeg", "jq", "rg", "fd", "tree",
        "htop", "curl", "wget", "python3", "node", "npm", "go", "rustc",
    ]
    installed = [c for c in candidates if shutil.which(c)]
    return "、".join(installed) if installed else ""


def collect() -> str:
    """汇总上下文为一段简短文本，供拼进 system prompt。"""
    lines = []

    # 系统 / shell
    os_name = platform.system()  # Darwin / Linux
    if os_name == "Darwin":
        os_desc = f"macOS {platform.mac_ver()[0]}"
    elif os_name == "Linux":
        os_desc = "Linux"
    else:
        os_desc = os_name
    shell = os.environ.get("SHELL", "").split("/")[-1] or "sh"
    lines.append(f"操作系统：{os_desc}；shell：{shell}")

    # 当前目录（用 ~ 缩短家目录）
    cwd = os.getcwd()
    home = str(Path.home())
    display_cwd = "~" + cwd[len(home):] if cwd.startswith(home) else cwd
    lines.append(f"当前目录：{display_cwd}")

    # git 状态
    git = _git_info(cwd)
    if git:
        lines.append(git)

    # 已装常用工具
    tools = _available_tools()
    if tools:
        lines.append(f"已安装工具：{tools}")

    return "\n".join(lines)
