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
import re
import select
import subprocess
import sys
from typing import Tuple

try:
    import pty as _pty      # POSIX 专属；Windows 无 pty 模块（run_captured_tty 回退 PIPE）
except ImportError:
    _pty = None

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
    返回含 ANSI 颜色码的字符串，由 input 模块用 prompt_toolkit 的 ANSI 包装——
    prompt_toolkit 自算显示宽度，无需 readline 那套 \x01\x02 不可见标记。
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


def _normalize_newlines(text: str) -> str:
    """把 CRLF 与裸 \r 统一成 \n。

    进度条类输出（winget/curl/wget/pip/npm）用 \r 原地重绘、不换行；捕获后回放
    会乱成一行 ^M 交叠。规范成 \n 后每个重绘帧各占一行，/o 与记忆里都读得清。
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _restore_tty() -> None:
    """Ctrl+C 中断后恢复终端到正常模式。

    全屏/原始模式程序可能把终端置于非 canonical（不回显、逐键）状态；异常退出后
    若不恢复，用户会看到「shell 不对劲」（输入不回显、光标乱跑）。stty sane 复位。
    失败静默——恢复是尽力而为，不能因此崩。
    """
    try:
        if sys.stdin.isatty():
            subprocess.run(["stty", "sane"], stdin=sys.stdin,
                           capture_output=True, timeout=2)
    except Exception:
        pass


def _enter_raw_stdin():
    """把主进程终端(fd 0)设为 raw，返回原 termios 供恢复。非 TTY 返回 None。

    与 shell 后端 _enter_raw_stdin 同语义：只关 ECHO/ICANON，保留 OPOST/ONLCR，
    否则远端发来的裸 \\n 不翻 \\r\\n、交互程序退出清屏会错位。仅交互命令（ssh 登录等）
    需要——canonical 模式下按键被缓冲到回车才送，且回显被 shell 吃掉，远端敲不进。
    """
    try:
        import termios
        import tty
        if not os.isatty(0):
            return None
        old = termios.tcgetattr(0)
        tty.setraw(0)
        attrs = termios.tcgetattr(0)
        attrs[1] |= termios.OPOST | termios.ONLCR   # 恢复输出后处理（\\n → \\r\\n）
        termios.tcsetattr(0, termios.TCSANOW, attrs)
        return old
    except Exception:
        return None


def _terminal_safety_net() -> None:
    """直通命令退出后的幂等兜底：防止异常死亡留下全屏/raw 残局。

    正常退出的全屏命令（vim/less/top）已自行恢复 termios + 离开 alternate screen，
    这些操作幂等——再做一次无害；但子进程若被 SIGKILL/SIGSEGV 异常干掉可能没来得及
    恢复，用户会看到「终端不对劲」。离开 alt screen + 显示光标 + stty sane 兜底。
    失败静默——恢复是尽力而为。
    """
    try:
        if sys.stdin.isatty():
            sys.stdout.write("\x1b[?1049l\x1b[?25h")   # 离开 alt screen + 显示光标
            sys.stdout.flush()
    except Exception:
        pass
    _restore_tty()


def _run_captured_pipe(command: str) -> Tuple[int, str]:
    """Windows 兜底：无 pty 时用 subprocess.PIPE 捕获（失 TTY 颜色/交互）。"""
    try:
        proc = subprocess.run(
            command, shell=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
        )
    except KeyboardInterrupt:
        print()
        return 130, ""
    out = proc.stdout or ""
    return proc.returncode, out


def run_captured_tty(command: str, interactive_stdin: bool = False) -> Tuple[int, str]:
    """用 pty 执行命令并捕获输出，返回 (退出码, 纯文本输出)。

    命令的 stdout/stderr 接到一个伪终端的从端（slave），于是命令以为自己在
    真终端里——ls/git/grep 等会按终端上色。主端（master）读到的字节**实时
    回显**到真终端（保留颜色，所见即所得），同时累积成 buffer；结束后剥掉
    ANSI 得到纯文本返回（供记忆/回喂，与 run_captured 的返回口径一致）。

    Ctrl+C：给子进程发中断，返回 (130, 已捕获部分)。
    平台：pty 是 Unix 专属（macOS/Linux 均可用）；Windows 走 _run_captured_pipe。
    """
    if _pty is None:
        return _run_captured_pipe(command)
    pid, master = _pty.fork()
    if pid == 0:
        # 子进程：exec shell 跑命令。stdout/stderr 已被 pty.fork 接到 slave。
        # 禁掉「命令内部起的 pager」（git log/diff 检测 TTY 会自动开 less）——
        # aish 自己在捕获输出做记忆/折叠，内嵌 pager 会把控制序列涂鸦灌进捕获
        # 管道、Ctrl+C 也难退（直通分支管不了命令内部 fork 出的 pager）。
        # PAGER/GIT_PAGER=cat：git 等据此直接吐全文不分页。用户显式 export 的不动。
        os.environ.setdefault("PAGER", "cat")
        os.environ.setdefault("GIT_PAGER", "cat")
        os.environ.setdefault("SYSTEMD_PAGER", "cat")
        try:
            os.execvp("/bin/sh", ["/bin/sh", "-c", command])
        except Exception:
            os._exit(127)

    buf = bytearray()
    reaped_status = None                       # 循环内已 waitpid 拿到的退出态（避免二次 waitpid 竞态）
    # 交互命令（ssh 登录等）：主进程终端设 raw + 把 fd 0 的按键转发进 pty。这样用户
    # 自己 ssh 进远端后能逐键输入——否则 canonical 模式按键被缓冲到回车才送、回显被
    # shell 吃掉，远端交互「敲不进去」（场景二：用户自己 ssh 登录远端无法输入）。
    old_termios = _enter_raw_stdin() if interactive_stdin else None
    try:
        while True:
            rfds = [master] + ([0] if interactive_stdin else [])
            r, _, _ = select.select(rfds, [], [], 0.1)
            if interactive_stdin and 0 in r:
                try:
                    data = os.read(0, 1024)
                    if data:
                        os.write(master, data)
                except OSError:
                    pass                       # stdin 关闭/读失败：停止转发，不中断命令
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
            # 子进程已退出且 master 读尽 → 收工（stdin 可读不算「还有输出要排」）
            if reaped_status is None:
                done, status = os.waitpid(pid, os.WNOHANG)
                if done == pid:
                    reaped_status = status     # 存下退出态；本次可能还有残留字节没读尽
            if reaped_status is not None and master not in r:
                break
    except KeyboardInterrupt:
        print()
        # Ctrl+C：杀整个子进程组（pty.fork 的子进程是新会话首，其进程组 id == pid），
        # 否则命令派生的子孙进程残留，控制序列搞乱终端、看似没退回 aish。
        try:
            os.killpg(pid, 2)                  # SIGINT 给整组
        except (OSError, ProcessLookupError):
            try:
                os.kill(pid, 2)
            except OSError:
                pass
        # 稍等让整组退出；个别不理会 SIGINT 的（如某些守护化进程）补 SIGKILL
        import time as _t
        for _ in range(20):                    # 最多等 ~1s
            done, _ = os.waitpid(pid, os.WNOHANG)
            if done == pid:
                break
            _t.sleep(0.05)
        else:
            try:
                os.killpg(pid, 9)              # SIGKILL 兜底
                os.waitpid(pid, 0)
            except (OSError, ProcessLookupError):
                pass
        _restore_tty()
        return 130, _strip_ansi(buf.decode("utf-8", "replace"))
    finally:
        if old_termios is not None:
            try:
                import termios
                termios.tcsetattr(0, termios.TCSADRAIN, old_termios)
            except Exception:
                pass
        try:
            os.close(master)
        except OSError:
            pass

    # 取退出码：循环内已 waitpid 到就用它；否则这里阻塞等（只等一次，不重复 reap——
    # 子进程已被收掉时再 waitpid 会 ChildProcessError，那样会把真退出码错当 0）。
    if reaped_status is None:
        try:
            _, reaped_status = os.waitpid(pid, 0)
        except OSError:
            reaped_status = 0
    code = os.waitstatus_to_exitcode(reaped_status) if hasattr(os, "waitstatus_to_exitcode") else (reaped_status >> 8)
    return code, _strip_ansi(buf.decode("utf-8", "replace"))
