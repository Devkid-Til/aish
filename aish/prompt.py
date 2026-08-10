"""终端外壳模块：让 aish 看起来/用起来更像真终端。

内聚「外壳」这件事的两个面（与 render 的「内容美化」正交）：
  build_prompt()       构建动态提示符——复用终端上下文：当前目录 + git 分支/脏标，
                       让 aish> 不再孤零零，像 oh-my-zsh/starship 那样一眼看出在哪。
  run_captured_tty()   用伪终端（pty）执行命令——命令以为自己在真终端里，
                       自然带颜色（ls/git 等检测到 TTY 才上色），同时把输出
                       存下来供记忆/回喂 AI。解决 subprocess.PIPE 导致的失色。

依赖方向：prompt → context（提示符上下文）+ ui（颜色）。不依赖 executor
（executor 反而调本模块的 pty 执行，由 executor 决定何时用），无环。
"""

from __future__ import annotations

import os
import pty as _pty
import re
import select
import subprocess
from typing import Tuple

from .context import prompt_context
from .ui import C

# CSI 序列：\x1b[ 后跟参数/中间字节，以 0x40-0x7E 结尾（覆盖 \x1b[m 空参数、
# \x1b[?1h 私有序列等）；另配 OSC 序列（\x1b]...\x07 或 \x1b\\）。
# 按「序列长度降序」匹配，先长后短，避免短分支截断长序列：
#   CSI \x1b[...字母 | OSC \x1b]...终止 | 字符集 \x1b(X | 单 \x1b+一字节（如 \x1b= \x1b> \x1bM）
_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"          # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[()][0-9A-B]"                  # 字符集选择
    r"|\x1b[\x20-\x7e]"                   # 单 ESC + 一个可显字节（兜底，放最后）
)


def build_prompt() -> str:
    """构建 REPL 提示符：user@host 目录 (分支✗) ❯，彩色。

    复用终端惯例：用户名@主机名 开头（像真 shell），接着当前目录末段、
    git 分支/脏标。每次循环都调（目录可能因 cd 变），故必须快：
    context.prompt_context() 已做轻量采集（git 调用带 1s 超时）。
    """
    import getpass
    import socket
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USER", "user")
    host = socket.gethostname().split(".")[0]   # 短主机名（去域名）

    ctx = prompt_context()
    parts = [f"{C.GREEN}{user}@{host}{C.RESET}",
             f"{C.BLUE}{ctx['dir']}{C.RESET}"]
    if ctx["branch"]:
        mark = f"{C.YELLOW}✗{C.RESET}" if ctx["dirty"] else ""
        parts.append(f"{C.GRAY}({ctx['branch']}){C.RESET}{mark}")
    parts.append(f"{C.BOLD}❯{C.RESET}")
    return " ".join(parts) + " "


def _strip_ansi(text: str) -> str:
    """剥掉 ANSI 转义序列，得到纯文本（供记忆/回喂，避免转义码污染）。"""
    return _ANSI_RE.sub("", text)


def run_captured_tty(command: str) -> Tuple[int, str]:
    """用 pty 执行命令并捕获输出，返回 (退出码, 纯文本输出)。

    命令的 stdout/stderr 接到一个伪终端的从端（slave），于是命令以为自己在
    真终端里——ls/git/grep 等会按终端上色。主端（master）读到的字节**实时
    回显**到真终端（保留颜色，所见即所得），同时累积成 buffer；结束后剥掉
    ANSI 得到纯文本返回（供记忆/回喂，与 run_captured 的返回口径一致）。

    Ctrl+C：给子进程发中断，返回 (130, 已捕获部分)。
    平台：pty 是 Unix 专属（macOS/Linux 均可用）；Windows 由调用方回退 PIPE。
    """
    pid, master = _pty.fork()
    if pid == 0:
        # 子进程：exec shell 跑命令。stdout/stderr 已被 pty.fork 接到 slave。
        try:
            os.execvp("/bin/sh", ["/bin/sh", "-c", command])
        except Exception:
            os._exit(127)

    buf = bytearray()
    try:
        while True:
            r, _, _ = select.select([master], [], [], 0.1)
            if master in r:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break                      # 子进程关闭 slave（EOF）
                if not chunk:
                    break
                buf.extend(chunk)
                # 实时回显：保留 ANSI 颜色，用户看到的和真终端一致
                os.write(1, chunk)
            # 子进程已退出且 master 读尽 → 收工
            done, status = os.waitpid(pid, os.WNOHANG)
            if done == pid and not r:
                break
    except KeyboardInterrupt:
        print()
        try:
            os.kill(pid, 2)                    # SIGINT 给子进程
            os.waitpid(pid, 0)
        except OSError:
            pass
        return 130, _strip_ansi(buf.decode("utf-8", "replace"))
    finally:
        try:
            os.close(master)
        except OSError:
            pass

    # 取退出码（若上面循环未等到，这里阻塞等）
    try:
        _, status = os.waitpid(pid, 0)
    except OSError:
        status = 0
    code = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else (status >> 8)
    return code, _strip_ansi(buf.decode("utf-8", "replace"))
