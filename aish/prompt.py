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
import sys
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


def run_passthrough(command: str) -> int:
    """全屏/交互命令直通执行：继承真终端，父进程让出控制权，返回退出码。

    与 run_captured_tty 正交：那里 pty 捕获（行式命令要颜色+存输出）；
    这里直通不捕获——全屏命令（top/vim/less/ssh）要独占终端、接管键盘、全屏重绘，
    捕获其输出（一屏控制序列涂鸦）毫无意义。

    子进程 subprocess.run(shell=True) 不指定 std*，stdin/stdout/stderr 全部继承
    aish 主进程的真终端，与 aish 同处一个前台进程组：
      - 终端 termios / alternate screen 由命令自己管理（进入设 raw、退出恢复）。
      - Ctrl+C 的 SIGINT 广播给整个前台进程组——top/vim 自己处理（退出/取消），
        aish 主进程也收到，Python 抛 KeyboardInterrupt，这里吞掉当正常中断（130）。
      - 输入层无需特殊暂停：prompt_toolkit 的 prompt() 返回后已脱离终端，终端本就干净。
    """
    # 用 Popen 而非 subprocess.run：拿到 proc 句柄，Ctrl+C 后能补杀不理会 SIGINT 的进程，
    # 否则全屏程序卡死时用户狂按 Ctrl+C、aish 退回但那进程还钉在前台占屏（对称
    # run_captured_tty 的「等一会→不理会就 SIGKILL」兜底）。
    proc = subprocess.Popen(command, shell=True)
    try:
        code = proc.wait()
    except KeyboardInterrupt:
        print()                              # 换行，提示符不粘在中断现场
        # 先等它自己退（SIGINT 已广播给整组，多数全屏程序会自行退出）；
        # 个别忽略 SIGINT 的（卡死的 top/htop）补 SIGTERM→SIGKILL，不残留占屏。
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
        code = 130
    finally:
        _terminal_safety_net()               # 幂等兜底（须在子进程退出后）
    return code


def _kill_process_tree(proc: "subprocess.Popen") -> None:
    """补杀不理会 SIGINT 的直通子进程：先 SIGTERM 给个体面退出机会，再 SIGKILL。

    proc 是 shell（shell=True 起的 sh），其子命令同进程组。killpg 整组终结，
    防子孙残留。失败静默——补杀是尽力而为，主流程已返回 130。
    """
    import signal as _sig
    import time as _t
    for sig in (_sig.SIGTERM, _sig.SIGKILL):
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (OSError, ProcessLookupError):
            try:
                proc.send_signal(sig)
            except OSError:
                pass
        try:
            proc.wait(timeout=0.5)
            return                          # 已退出
        except subprocess.TimeoutExpired:
            continue                        # 还没死 → 升级 SIGKILL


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
