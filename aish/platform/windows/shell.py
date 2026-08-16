"""Windows 常驻真 shell 后端：ConPTY 里跑一个常驻 pwsh + OSC 133 分帧。

POSIX 版（shell_backend.py）用 pty.fork + zsh/bash + precmd/preexec 注入 OSC 133 标记。
Windows 无 fork/pty/termios，改用 pywinpty（ConPTY 绑定）起一个常驻 pwsh，注入方式换成
PowerShell 自己的两个钩子：
  - prompt 函数覆写   —— 命令结束后、打印提示符前发 D(退出码)+OSC7(cwd)+A（precmd 等价）。
  - PSReadLine 的 AddToHistoryHandler —— 命令提交时、执行前发 C（preexec 等价）。

分帧解析复用 shell_backend.OscParser（纯逻辑，平台无关）。唯一差异：无 stty -echo，
aish 写入的命令会被 PSReadLine 当按键回显——靠「写命令前把 parser 置 IN_PROMPT」让
OscParser 吞掉这段回显（IN_PROMPT 段不回显不捕获），随后 C 标记把状态推进到 IN_CMD。

退出码语义（已知近似）：PowerShell 无 POSIX 统一 $?。收敛约定：$? 为真 → 0；
$? 为假且 $LASTEXITCODE 非 0 → 用 $LASTEXITCODE（原生 exe 的真实码）；否则 → 1
（cmdlet/函数失败无数字码）。这会让 ? 诊断与记忆标记的退出码是近似值（见设计文档）。

本模块只在 Windows 导入（shell_backend.py 末尾按 sys.platform 分派）；pywinpty 是
win32 条件依赖。resolve_in_shell/rehash_shell 提供 PowerShell 实现，由 shell_backend
末尾覆盖模块级同名函数。
"""

from __future__ import annotations

import os
import queue
import threading
import time
from typing import List, Optional, Tuple

# osc.py 是基础设施层纯逻辑（无环），可直接顶部 import。
from ...osc import OscParser, _real_tty_size, IN_PROMPT

# 行为 ABC（唯一接口）：WindowsShellBackend 真正继承它，由 ABCMeta 强制接口一致。
from ..base import ShellBackend

# 动态编码写 stdout（Windows 用 WriteConsoleW，自动适配 GBK/UTF-8）。
from ...ui import write_stdout

_PROBE = "__AISH_PROBE_OK__"
_HANDSHAKE_TIMEOUT = 3.0

# 双轨捕获界（与 shell_backend 同义）
_TAIL_CAPTURE_CHARS = 8192
_SESSION_LOG_MAX_BYTES = 4 * 1024 * 1024


# ---- PowerShell 注入脚本（-EncodedCommand 加载，加载后 -NoExit 落交互 REPL）----
# 1. 先 dot-source 用户真实 profile（「认识你」：别名/函数/环境全生效），注入在后压掉干扰。
# 2. 关历史落盘（隐私硬约束，与 POSIX 的 unset HISTFILE 同义）。
# 3. prompt 覆写发 D+OSC7+A；AddToHistoryHandler 发 C。
_PS_INJECT = r'''
# ---- 1. 「认识你」：加载用户真实 profile（先加载，注入在后压掉干扰）----
foreach ($p in @($PROFILE.AllUsersAllHosts, $PROFILE.CurrentUserAllHosts, $PROFILE.CurrentUserCurrentHost)) {
    if (Test-Path $p) { . $p }
}

# ---- 2. 隐私硬约束：命令历史不落盘，只活内存（PowerShell 默认写 PSReadLine 历史文件）----
Set-PSReadLineOption -HistorySaveStyle SaveNothing

# ---- 3. 分帧状态 ----
$global:__aish_seq = 0

# 退出码收敛：$?（bool，cmdlet 与原生命令都覆盖）→ $LASTEXITCODE（仅原生 exe）→ 1
function global:__aish_exit_code {
    if ($?) { return 0 }
    if ($null -ne $global:LASTEXITCODE -and [int]$global:LASTEXITCODE -ne 0) {
        return [int]$global:LASTEXITCODE
    }
    return 1
}

# precmd 等价：命令结束后、打印提示符前发 D + OSC7 + A（同一 seq，不回显）
function global:__aish_prompt_marker {
    $code = __aish_exit_code
    $hostName = $env:COMPUTERNAME
    "`e]133;D;$code;aid=$global:__aish_seq`a`e]7;file://$hostName$($PWD.Path)`a`e]133;A;aid=$global:__aish_seq`a"
}

# 覆写 prompt：返回空提示符（aish 自己画），但把分帧标记作为返回值让 host 打印。
function global:prompt {
    __aish_prompt_marker
}

# preexec 等价：命令提交时发 C。PSReadLine 2.2+ 的 AddToHistoryHandler（pwsh 7 自带）。
Set-PSReadLineOption -AddToHistoryHandler {
    param($line)
    $global:__aish_seq++
    Write-Host -NoNewline "`e]133;C;aid=$global:__aish_seq`a"
    return $true
}
'''


# Get-Command 返回的 CommandType → 归一化类别（三层递进第一层）。
_PS_COMMAND_TYPE_MAP = {
    "Alias": "alias",
    "Function": "function",
    "Filter": "function",
    "Cmdlet": "builtin",
    "Application": "command",
    "ExternalScript": "command",
    "Script": "command",
}

# 词 → 类别 缓存（同 POSIX 的 _RESOLVE_CACHE；会话内别名变化低频，缓存可接受）。
_RESOLVE_CACHE: dict = {}


class WindowsShellBackend(ShellBackend):
    """常驻 ConPTY pwsh + OSC 133 分帧执行后端。模块级单例，懒启动。

    API 与 PosixShellBackend 对齐（run / resolve / cwd / available / interrupt / close），
    由 shell_backend 末尾按 sys.platform 分派到 ShellBackend 这个名字上。
    """

    _instance: Optional["WindowsShellBackend"] = None

    def __init__(self) -> None:
        self._shell_kind = "pwsh"
        self._proc = None                 # pywinpty PtyProcess
        self._queue: "queue.Queue[bytes]" = queue.Queue()
        self._stop_reader = threading.Event()
        self._reader_thread: Optional[threading.Thread] = None
        self._parser = OscParser()
        self._available = False
        self._cwd: Optional[str] = None
        self._booted = False
        self._spawn_lock = threading.Lock()
        self._overlay = None

    @classmethod
    def get(cls) -> "WindowsShellBackend":
        if cls._instance is None:
            import atexit
            cls._instance = cls()
            atexit.register(cls._instance.close)
        return cls._instance

    @property
    def available(self) -> bool:
        return self._available

    @property
    def cwd(self) -> str:
        return self._cwd or os.getcwd()

    # ---- 生命周期 ----

    def _spawn(self) -> None:
        with self._spawn_lock:
            if self._booted:
                return
            self._booted = True
            self._spawn_locked()

    def _spawn_locked(self) -> None:
        try:
            from winpty import PtyProcess  # pywinpty（仅 win32 安装）
        except ImportError:
            return                          # pywinpty 缺失 → 保持 unavailable，走 fallback

        rows, cols = _real_tty_size()
        try:
            import base64
            encoded = base64.b64encode(_PS_INJECT.encode("utf-16-le")).decode("ascii")
            self._proc = PtyProcess.spawn(
                ["pwsh", "-NoLogo", "-NoExit", "-EncodedCommand", encoded],
                dimensions=(rows, cols),
            )
        except Exception as e:
            self._proc = None
            # 别静默吞掉：让用户知道常驻 pwsh 后端没起来、为什么，以及怎么修。
            print(f"⚠️  Windows 常驻 shell 后端启动失败（{e}）。"
                  f"请确认已安装 PowerShell 7：winget install Microsoft.PowerShell。"
                  f"当前降级为 cmd.exe（PowerShell cmdlet 将不可用）。")
            return

        # 常驻读线程：ConPTY 的 read() 阻塞，用一个线程持续读入队列，供握手/命令消费。
        self._stop_reader.clear()
        self._reader_thread = threading.Thread(
            target=self._reader_loop, args=(self._stop_reader,), daemon=True)
        self._reader_thread.start()

        self._drain_startup(wait_prompt=True)
        self._available = self._handshake()
        self._parser = OscParser()

    def _reader_loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            if self._proc is None:
                break
            try:
                data = self._proc.read(65536)
            except (EOFError, OSError):
                break
            if not data:
                break
            self._queue.put(data)

    def _read(self, timeout: float) -> bytes:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return b""

    def _drain_startup(self, quiet: float = 0.4, wait_prompt: bool = False) -> None:
        """排空 pwsh 启动残留（banner/欢迎语等）直到静默，再重置解析器。

        wait_prompt=True 时：等首个提示符标记（A）出现才算「启动完成」——pwsh 的注入
        （dot-source profile + PSReadLine 设置）比 0.4s 静默窗口慢，若只按静默判断，
        初始 prompt 的 D;aid=0 会漏进握手探测、导致提前 frame_done。
        """
        if wait_prompt:
            deadline = time.time() + 8.0
            while time.time() < deadline:
                chunk = self._read(0.2)
                if chunk and "\x1b]133;A;" in chunk:
                    break
        # 再排静默（吃掉 prompt 之后的尾巴）
        while True:
            if not self._read(quiet):
                break
        self._parser = OscParser()

    def _handshake(self, attempts: int = 3) -> bool:
        for _ in range(attempts):
            if self._probe_once():
                return True
            self._drain_startup(quiet=0.2)
        return False

    def _probe_once(self) -> bool:
        if self._proc is None:
            return False
        self._parser = OscParser()
        self._parser.begin_command()
        self._parser.state = IN_PROMPT         # 吞掉探针命令的回显
        try:
            self._proc.write(f" Write-Output {_PROBE}\r")
        except OSError:
            return False
        deadline = time.time() + _HANDSHAKE_TIMEOUT
        captured = ""
        while time.time() < deadline:
            chunk = self._read(0.2)
            if not chunk:
                continue
            _, events = self._parser.feed(chunk)
            for kind, val in events:
                if kind == "output":
                    captured += str(val)
                elif kind == "output_start":
                    captured = ""            # 输出真正开始：丢弃此前的回显
            if self._parser.frame_done:
                return _PROBE in captured
        return False

    # ---- 执行 ----

    def run(self, command: str, capture: bool = True,
            interactive_stdin: bool = False, echo: bool = True,
            output_tap=None, mask_output: bool = False,
            fullscreen: bool = True, tail_capture: bool = False,
            log_file=None) -> Tuple[int, str]:
        self._spawn()
        if not self._available or self._proc is None:
            return self.run_fallback(command, echo=echo)
        return self._run_persistent(command, capture, interactive_stdin, echo,
                                    output_tap=output_tap, mask_output=mask_output,
                                    fullscreen=fullscreen, tail_capture=tail_capture,
                                    log_file=log_file)

    def _run_persistent(self, command: str, capture: bool,
                        interactive_stdin: bool, echo: bool,
                        output_tap=None, mask_output: bool = False,
                        fullscreen: bool = True, tail_capture: bool = False,
                        log_file=None) -> Tuple[int, str]:
        assert self._proc is not None

        # 每命令重置解析器，并置 IN_PROMPT：PSReadLine 会把 aish 写入的命令当按键回显，
        # IN_PROMPT 段被 OscParser 丢弃（不回显不捕获），直到 AddToHistoryHandler 发 C。
        self._parser = OscParser()
        self._parser.begin_command()
        self._parser.state = IN_PROMPT

        captured: List[str] = []
        captured_chars = 0

        log_fh = None
        log_written = 0
        if log_file:
            try:
                log_fh = open(log_file, "a", encoding="utf-8", errors="replace")
            except OSError:
                log_fh = None

        # 全屏内存屏（pyte，跨平台）。Windows 全屏 TUI 极罕见，但通路保留。
        overlay = None
        if interactive_stdin and not mask_output and fullscreen:
            try:
                from ...fullscreen import FullscreenOverlay
                overlay = FullscreenOverlay(_real_tty_size()[0], _real_tty_size()[1])
                overlay.enter()
            except Exception:
                overlay = None

        # 交互命令：stdin 转发线程（全屏/ssh/密码提示的按键来源）。
        # 注意：Windows 无 termios raw，转发是 best-effort（见模块 docstring）。
        stop_fwd = threading.Event()
        fwd_thread = None
        if interactive_stdin:
            fwd_thread = threading.Thread(
                target=self._forward_stdin, args=(stop_fwd,), daemon=True)
            fwd_thread.start()

        try:
            to_send = command
            # Windows 控制台 Enter = CR；pwsh 的 PSReadLine 以 \r 提交一行。
            self._proc.write(to_send + "\r")
        except OSError:
            if overlay is not None:
                overlay.exit()
            self._teardown_fullscreen(stop_fwd, fwd_thread)
            return self.run_fallback(command, echo=echo)

        deadline = time.time() + 3600
        interrupted = False
        try:
            while True:
                chunk = self._read(0.1)
                if not chunk:
                    if not self._proc.isalive():
                        break
                    if time.time() > deadline:
                        self.interrupt()
                        break
                    continue
                if overlay is not None:
                    overlay.feed(chunk.encode("utf-8", "replace"))
                    _, events = self._parser.feed(chunk)
                    visible = ""
                elif mask_output:
                    visible, events = self._parser.feed(chunk)
                    if echo and visible:
                        write_stdout(visible + "\r")
                    visible = ""
                else:
                    visible, events = self._parser.feed(chunk)
                if output_tap is not None:
                    output_tap(chunk)
                if log_fh is not None and visible:
                    if log_written < _SESSION_LOG_MAX_BYTES:
                        try:
                            log_fh.write(visible)
                            log_fh.flush()
                            log_written += len(visible)
                            if log_written >= _SESSION_LOG_MAX_BYTES:
                                log_fh.write("\n[日志已达单文件上限，后续输出未记录]\n")
                        except OSError:
                            log_fh = None
                if echo and visible:
                    write_stdout(visible)
                for kind, val in events:
                    if kind == "cwd":
                        self._cwd = str(val)
                    elif kind == "output_start":
                        captured.clear()       # 输出真正开始：丢弃此前的回显
                        captured_chars = 0
                    elif kind == "output" and capture:
                        captured.append(str(val))
                        captured_chars += len(str(val))
                        if tail_capture and captured_chars > _TAIL_CAPTURE_CHARS * 2:
                            tail = "".join(captured)[-_TAIL_CAPTURE_CHARS:]
                            captured.clear()
                            captured.append(tail)
                            captured_chars = len(tail)
                if self._parser.frame_done:
                    break
        except KeyboardInterrupt:
            interrupted = True
            self.interrupt()
        finally:
            if overlay is not None:
                overlay.exit()
            self._teardown_fullscreen(stop_fwd, fwd_thread)
            if log_fh is not None:
                try:
                    log_fh.close()
                except OSError:
                    pass

        code = 130 if interrupted else (self._parser.exit_code if self._parser.exit_code is not None else 0)
        from ...prompt import _normalize_newlines, _strip_ansi
        out = _normalize_newlines(_strip_ansi("".join(captured))) if capture else ""
        if tail_capture and len(out) > _TAIL_CAPTURE_CHARS:
            out = out[-_TAIL_CAPTURE_CHARS:]
        return code, out

    def _forward_stdin(self, stop: threading.Event) -> None:
        """后台线程：把 aish 的 stdin 转发进 ConPTY（交互命令的按键来源，best-effort）。"""
        while not stop.is_set() and self._proc is not None:
            try:
                data = os.read(0, 1024)
                if not data:
                    break
                self._proc.write(data.decode("utf-8", "replace"))
            except OSError:
                break

    def _teardown_fullscreen(self, stop, thread) -> None:
        if thread is not None:
            stop.set()
            thread.join(timeout=0.5)

    def run_fallback(self, command: str, echo: bool = True) -> Tuple[int, str]:
        """降级：ConPTY/pwsh 不可用时用 subprocess 管道执行（丢失 TTY 颜色/交互）。"""
        import subprocess
        try:
            proc = subprocess.run(
                command, shell=True,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
            )
        except KeyboardInterrupt:
            print()
            return 130, ""
        out = proc.stdout or ""
        if out and echo:
            print(out, end="" if out.endswith("\n") else "\n")
        return proc.returncode, out

    def interrupt(self) -> None:
        """向常驻 pwsh 发 Ctrl+C：winpty 的 sendintr（真 console interrupt）。

        之前写裸 \\x03 只是把一个字符写进输入流，ConPTY 下对正在运行的原生命令
        （winget 等）往往不生效——sendintr 走 winpty 的 interrupt 通道才真正打断。
        """
        if self._proc is None:
            return
        try:
            sendintr = getattr(self._proc, "sendintr", None)
            if sendintr is not None:
                sendintr()
            else:
                self._proc.write("\x03")     # 老版本 pywinpty 无 sendintr 时兜底
        except (OSError, AttributeError):
            pass

    def close(self) -> None:
        with self._spawn_lock:
            self._stop_reader.set()
            if self._reader_thread is not None:
                self._reader_thread.join(timeout=0.5)
            if self._proc is not None:
                try:
                    self._proc.terminate(force=True)
                except Exception:
                    pass
                self._proc = None
            self._available = False


# ---- 词法解析：这个词在这个 shell 里到底是什么（三层递进第一层，PowerShell 版）----

def resolve_in_shell(word: str) -> str:
    """查一个词在常驻 pwsh 里的身份（Get-Command）。返回归一化类别：alias/function/
    builtin/command/none。后端不可用/超时/解析失败一律 "none"（保守，不误判直通）。"""
    word = (word or "").strip()
    if not word:
        return "none"
    if word in _RESOLVE_CACHE:
        return _RESOLVE_CACHE[word]

    kind = "none"
    try:
        # Get-Command 查全类型；无则静默返回空，CommandType 首项即身份。
        # 额外过滤 Store 0 字节伪命令：Application 类型若 Source 是 0 字节文件（App Execution
        # Alias，如 python3.exe），判为 none——它「在 PATH 里」但不是真命令。
        cmd = (
            f"$c = Get-Command {word} -ErrorAction SilentlyContinue -CommandType All "
            f"| Select-Object -First 1; "
            f"if ($c) {{ "
            f"  $isStub = $c.CommandType -eq 'Application' -and $c.Source -and "
            f"            (Test-Path $c.Source) -and ((Get-Item $c.Source).Length -eq 0); "
            f"  if (-not $isStub) {{ $c.CommandType }} "
            f"}}"
        )
        code, out = WindowsShellBackend.get().run(cmd, capture=True, echo=False)
        if code == 0 and out:
            kind = _PS_COMMAND_TYPE_MAP.get(out.strip(), "command")
    except Exception:
        kind = "none"

    _RESOLVE_CACHE[word] = kind
    return kind


def _resolve_cache_clear() -> None:
    _RESOLVE_CACHE.clear()


def rehash_shell() -> None:
    """让常驻 pwsh 重建命令发现：重读 Machine+User PATH（新装的命令本会话立即可用）。

    PowerShell 命令发现是动态的（Get-Command 实时查），但 $env:PATH 是进程继承的——
    新装的命令目录不在当前 PATH 里就查不到。重读注册表 PATH 即「rehash」等价。
    同时清解析缓存（新命令/别名装进来后，之前缓存的 "none" 已过时）。
    """
    _resolve_cache_clear()
    try:
        cmd = ('$env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + '
               '[System.Environment]::GetEnvironmentVariable("Path","User")')
        WindowsShellBackend.get().run(cmd, capture=True, echo=False)
    except Exception:
        pass


def run_persistent(command: str, capture: bool = True,
                   interactive_stdin: bool = False, echo: bool = True,
                   mask_output: bool = False, fullscreen: bool = True,
                   tail_capture: bool = False,
                   log_file=None) -> Tuple[int, str]:
    return WindowsShellBackend.get().run(command, capture, interactive_stdin, echo,
                                         mask_output=mask_output, fullscreen=fullscreen,
                                         tail_capture=tail_capture, log_file=log_file)


def backend_cwd() -> str:
    return WindowsShellBackend.get().cwd


def prewarm() -> None:
    """后台预热常驻 pwsh（同 POSIX 的 prewarm）：把 spawn + 握手成本挪到后台。"""
    try:
        WindowsShellBackend.get()._spawn()
    except Exception:
        pass
