"""终端呈现模块：把「AI 输出 / 命令输出怎么显示」从跑逻辑里分离出来。

对内只暴露语义化动词，调用方（agent 等）不必关心渲染细节：
  render_markdown(text)   把 AI 的自然语言回答按 Markdown 渲染到终端
                          （标题/粗体/代码块/列表/表格等，靠 rich）；
                          非 TTY（管道/重定向）时原样输出，不弄脏机器可读流。
  render_output(text)     展示一段命令输出：短则原样，超阈值折叠为首行摘要
                          + 「按 ? 查看」，用户要看时进内置分页器全屏翻看。

为什么折叠只能这样：终端是字符流，AI 看过的几百行一旦打出就没法「收回折叠」
（那是网页 DOM 的能力）。能做到的是「先摘要、按需查看全文」——这正是本模块做的。

与输入层共存：rich 的分页器/prompt 与输入层（prompt_toolkit）各管一摊。进分页器前
必须先把终端交还正常模式，否则全屏翻看后 REPL 提示符会花。这里用 rich 的
Console.pager（其内部用 pydoc.pager，尊重 $PAGER/less），不与输入层抢控制。
"""

from __future__ import annotations

import sys
from collections import deque
from typing import Dict, List, Optional

# 命令输出超过此行数即折叠为一行摘要（完整版进暂存，/o 随时回看）。
COLLAPSE_THRESHOLD = 8

_console = None

# 最近一次「模型执行的命令」的输出暂存（供 /o 回看）。
# 模块级单例：REPL 是单线程顺序执行，存「最近一次」即可满足「想看刚才那条」。
_LAST: Dict[str, Optional[str]] = {"command": None, "output": None}

# 最近一条「被执行的命令」暂存（供裸 ? 解读/诊断上一条）。
# 与 _LAST 不同：_LAST 只记 AI 探查/生成的命令（供 /o），这里记**任何**被执行的命令
# （含用户自己敲的直通命令）——因为 ? 的语义是「解读刚才那条」，无论那条是谁发起的。
_LAST_CMD: Dict[str, Optional[object]] = {"command": None, "code": None, "output": None}

# 最近若干条被执行的命令（含直通与 AI 生成），供 ? 诊断看到「级联失败的命令链」：
# 失败常是前几条埋的雷（cd 错目录→后续全炸），只看最后一条会误诊。
_RECENT_CMDS: deque = deque(maxlen=5)

# 最近一次 AI 的自然语言回答暂存（供 /copy 复制）。模块级单例同 _LAST。
_LAST_ANSWER: List[str] = [""]


def record_last_command(command: str, code: int, output: str) -> None:
    """登记最近一条被执行的命令（用户直通或 AI 生成），供裸 ? 解读/诊断。"""
    _LAST_CMD["command"] = command
    _LAST_CMD["code"] = code
    _LAST_CMD["output"] = output
    _RECENT_CMDS.append({"command": command, "code": code, "output": output})


def last_command() -> Dict[str, Optional[object]]:
    """取最近一条被执行的命令 {command, code, output}；没有则 command 为 None。"""
    return dict(_LAST_CMD)


def recent_commands() -> List[Dict[str, Optional[object]]]:
    """取最近若干条被执行的命令（旧→新）。供诊断看到级联失败的命令链。"""
    return list(_RECENT_CMDS)


def record_last_answer(text: str) -> None:
    """登记最近一次 AI 的自然语言回答，供 /copy 复制。"""
    _LAST_ANSWER[0] = text


def last_answer() -> str:
    """取最近一次 AI 的自然语言回答；没有则空串。"""
    return _LAST_ANSWER[0]


def _get_console():
    """惰性构造 rich Console（避免 import 时即初始化，利于测试与非 TTY 环境）。"""
    global _console
    if _console is None:
        from rich.console import Console
        _console = Console()
    return _console


def _is_tty() -> bool:
    try:
        return sys.stdout.isatty()
    except Exception:
        return False


def render_markdown(text: str) -> None:
    """把 AI 的 Markdown 回答渲染到终端。

    - 是 TTY：用 rich Markdown 渲染（标题/粗体/代码块/列表/表格高亮）。
    - 非 TTY（输出被管道/重定向）：原样打印，不注入 ANSI，保持下游可读。
    渲染失败（rich 异常）时兜底原样打印——绝不让渲染问题吞掉 AI 的回答。
    """
    if not text:
        return
    record_last_answer(text)         # 暂存供 /copy 复制（无论 TTY 与否都记）
    if not _is_tty():
        print(text)
        return
    try:
        from rich.markdown import Markdown
        from rich.panel import Panel
        _get_console().print(
            Panel(Markdown(text), border_style="grey50", padding=(0, 1))
        )
    except Exception:
        print(text)


def _first_line(text: str) -> str:
    for ln in text.splitlines():
        if ln.strip():
            return ln.strip()
    return ""


def copy_to_clipboard(text: str) -> bool:
    """把文本复制进系统剪贴板。按平台探测可用工具，都没有返回 False（调用方提示）。

    Windows 用 PowerShell Set-Clipboard（UTF-16 原生，编码无关，不受 GBK/UTF-8 控制台
    影响）；POSIX 用 pbcopy / wl-copy / xclip / xsel（都是 UTF-8）。
    """
    import base64
    import shutil
    import subprocess

    # Windows：clip.exe 读 stdin 的编码跟控制台代码页绑定，硬编码 UTF-8 在 GBK 控制台
    # 会乱码。PowerShell Set-Clipboard 走 UTF-16（剪贴板原生格式），编码无关、最稳。
    if shutil.which("powershell"):
        b64 = base64.b64encode(text.encode("utf-16-le")).decode("ascii")
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"$t=[Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('{b64}'));"
                 f"Set-Clipboard -Value $t"],
                capture_output=True, timeout=5,
            )
            if proc.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass

    # POSIX：pbcopy / wl-copy / xclip / xsel 都是 UTF-8。
    for argv in (
        ["pbcopy"],                                  # macOS
        ["wl-copy"],                                 # Wayland
        ["xclip", "-selection", "clipboard"],        # X11
        ["xsel", "--clipboard", "--input"],          # X11 备选
    ):
        if shutil.which(argv[0]):
            try:
                proc = subprocess.run(argv, input=text.encode("utf-8"),
                                      capture_output=True, timeout=5)
                if proc.returncode == 0:
                    return True
            except (OSError, subprocess.TimeoutExpired):
                continue
    return False


def record_last(command: str, output: str) -> None:
    """把最近一次模型执行命令的输出存起来，供 /o 随时回看。"""
    _LAST["command"] = command
    _LAST["output"] = output


def render_output(text: str, command: str = "", code: int = 0,
                  threshold: int = COLLAPSE_THRESHOLD) -> None:
    """展示「模型执行的命令」的结果：静默摘要 + 完整版进暂存（/o 回看）。

    设计（用户选定「静默 + /o 随时回看」）：
      - 短输出（≤阈值）：原样打印（没必要折）。
      - 长输出：只打一行摘要 `首行… (N 行, /o 查看)`，不打断、不要回车；
        完整版存入暂存，用户随时输 /o 进分页器翻看，q 退出回原处。
      - 非 TTY：原样输出（管道下游要可读，分页交互无意义）。
    """
    if not text or not text.strip():
        return
    lines = text.splitlines()
    if len(lines) <= threshold or not _is_tty():
        print(text)
        return

    from .ui import C
    mark = f"{C.GREEN}✓{C.RESET}" if code == 0 else f"{C.RED}✗{C.RESET}"
    print(f"{C.GRAY}{_first_line(text)}{C.RESET}  {C.GRAY}…{C.RESET} "
          f"{mark} {C.GRAY}共 {len(lines)} 行，/o 查看{C.RESET}")


def show_last_output() -> None:
    """/o：回看最近一次模型执行命令的完整输出（进分页器，q 退出）。"""
    from .ui import C
    cmd, out = _LAST["command"], _LAST["output"]
    if not out:
        print(f"{C.GRAY}还没有可回看的命令输出。执行命令后再试。{C.RESET}")
        return
    header = f"{C.BOLD}{cmd}{C.RESET}\n{'─' * max(10, min(60, len(cmd)))}\n"
    if not _is_tty():
        print(header + out)
        return
    # 分页展示是平台特性（POSIX 走 rich/$PAGER/less，Windows 直打）——交平台层实现，
    # 基础设施层不感知 sys.platform。
    from .platform import show_paged
    show_paged(header + out)
