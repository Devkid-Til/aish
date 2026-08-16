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


def which_real(command: str) -> str:
    """shutil.which 的加固版：排除 Windows Store 的 0 字节「应用执行别名」伪命令。

    Windows 上 python3.exe 常是 Microsoft Store 的 0 字节伪可执行（App Execution Alias），
    运行会跳 Store / 空输出；shutil.which 会命中它，让 AI 误以为 python3 已装。0 字节
    的可执行不可能是真命令，故直接判不可用。macOS/Linux 无此伪文件，等价 shutil.which。
    """
    path = shutil.which(command)
    if not path:
        return ""
    try:
        if os.path.getsize(path) == 0:
            return ""
    except OSError:
        return ""
    return path


def _available_tools() -> str:
    """列出常用工具里当前已装的，帮助 AI 优先选用存在的命令。"""
    candidates = [
        "git", "docker", "kubectl", "ffmpeg", "jq", "rg", "fd", "tree",
        "htop", "curl", "wget", "python3", "node", "npm", "go", "rustc",
        # Windows 工具（POSIX 上 which 查不到，自动跳过）
        "python", "winget", "scoop", "choco", "pwsh", "powershell",
    ]
    installed = [c for c in candidates if which_real(c)]
    return "、".join(installed) if installed else ""


def _shell_desc() -> str:
    """当前 shell 描述：POSIX 取 $SHELL；Windows 无 $SHELL，用 $PSModulePath/COMSPEC 判断。"""
    if platform.system() == "Windows":
        # PowerShell 会设 $PSModulePath（5.1 与 7+ 都有）；否则退回 cmd（COMSPEC）。
        if os.environ.get("PSModulePath"):
            return "PowerShell"
        return os.environ.get("COMSPEC", "").split("\\")[-1] or "cmd"
    return os.environ.get("SHELL", "").split("/")[-1] or "sh"


def collect() -> str:
    """汇总上下文为一段简短文本，供拼进 system prompt。"""
    lines = []

    # 系统 / shell
    os_name = platform.system()  # Darwin / Linux / Windows
    if os_name == "Darwin":
        os_desc = f"macOS {platform.mac_ver()[0]}"
    elif os_name == "Linux":
        os_desc = "Linux"
    elif os_name == "Windows":
        os_desc = f"Windows {platform.release()}"
    else:
        os_desc = os_name
    shell = _shell_desc()
    lines.append(f"操作系统：{os_desc}；shell：{shell}")

    # 当前目录（用 ~ 缩短家目录）；优先常驻 shell 的 cwd（cd 跟随）
    cwd = _aish_cwd()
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

    # 长期事实（跨会话的用户偏好/项目事实）：少量纯文本注入背景。
    # 加载失败/为空即跳过，不影响主流程。
    try:
        from .config import load_facts
        facts = load_facts()
        if facts:
            lines.append("已知事实：" + "；".join(facts))
    except Exception:
        pass

    # 冷层归档位置：一句话告诉 AI 完整对话落在哪里——需要「更早前」的上下文时
    # 用 LOOK grep/tail 按需拉回，而非把全量历史塞进每次请求。目录无文件则跳过。
    try:
        from .config import HISTORY_DIR
        if HISTORY_DIR.is_dir() and any(HISTORY_DIR.glob("*.jsonl")):
            lines.append(
                f"更早的完整对话归档在 {HISTORY_DIR}/（每行一轮的 JSONL）；"
                f"需要热窗口之外的历史上下文时，用 LOOK grep/tail 这些文件按需取。")
    except Exception:
        pass

    return "\n".join(lines)


# ---- 提示符专用：轻量、每次 REPL 循环都调，必须快 ----

def _git_branch_dirty(cwd: str) -> tuple[str, bool]:
    """返回 (分支名, 是否有改动)；非 git 仓库或异常返回 ("", False)。带短超时。"""
    if not shutil.which("git"):
        return "", False
    try:
        branch = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=1,
        )
        if branch.returncode != 0:
            return "", False
        status = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain"],
            capture_output=True, text=True, timeout=1,
        )
        return branch.stdout.strip(), bool(status.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return "", False


def _aish_cwd() -> str:
    """当前工作目录：优先取常驻 shell 后端的 cwd（cd 在 shell 里执行，经 OSC 7 读回），
    后端不可用/未启动时回落 os.getcwd()。读取是后端内存属性，不往返问 shell，够快。"""
    try:
        from .shell_backend import ShellBackend
        b = ShellBackend._instance
        if b is not None and b.available:
            return b.cwd
    except Exception:
        pass
    return os.getcwd()


def prompt_context() -> dict:
    """给提示符用的轻量上下文：{dir, branch, dirty}。

    区别于 collect()（给 LLM 的详细版）：这个每次打印提示符都要调，必须快——
    目录只取末段、git 只取分支+脏标，不探工具、不带超时长的操作。
    目录来自常驻 shell 的 cwd（cd 跟随），git 用同一目录探测。
    """
    cwd = _aish_cwd()
    home = str(Path.home())
    disp = "~" + cwd[len(home):] if cwd.startswith(home) else cwd
    # 只显示末段目录名（家目录显示 ~），更贴近终端提示符的紧凑感
    short = "~" if disp == "~" else disp.rstrip("/").split("/")[-1]
    branch, dirty = _git_branch_dirty(cwd)
    return {"dir": short, "branch": branch, "dirty": dirty}
