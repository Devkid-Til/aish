"""Windows / PowerShell 移植的纯逻辑单测。

在 POSIX（macOS/Linux）上即可运行：Windows 专属的判定逻辑（missing_command 的
CommandNotFoundException、winget/choco/scoop 包管理器、PowerShell 风险模型、路由
内建、Get-Command 解析、Windows 后端的回显抑制状态机）都 mock 掉外部交互后测。
真 ConPTY 端到端（起真 pwsh）需在 Windows 机器手动 smoke（CI 无 TTY）。

不 import pywinpty（它只在 win32 安装）；shell_backend_win 在 POSIX 上可 import，
因为 pywinpty 是惰性导入（_spawn_locked 内），模块级只依赖 shell_backend 的纯逻辑。
"""

from __future__ import annotations

import queue


# ---- missing_command：PowerShell 的「命令不存在」----

def test_missing_command_powershell_not_recognized():
    from aish.executor import missing_command
    out = ("foo: The term 'foo' is not recognized as the name of a cmdlet, "
           "function, script file, or operable program.")
    assert missing_command(1, out) == "foo"
    # PowerShell 对终止错误的退出码语义与 POSIX 不同（可能是 0/1/陈旧值），按输出识别，不看 rc
    assert missing_command(0, out) == "foo"
    assert missing_command(127, out) == "foo"


def test_missing_command_powershell_chinese():
    from aish.executor import missing_command
    out = "无法将“bar”识别为 cmdlet、函数、脚本文件或可运行程序的名称。"
    assert missing_command(1, out) == "bar"


def test_missing_command_posix_still_works():
    from aish.executor import missing_command
    assert missing_command(127, "bash: foo: command not found") == "foo"
    assert missing_command(127, "zsh: command not found: bar") == "bar"
    assert missing_command(0, "some unrelated error") is None
    assert missing_command(1, "some unrelated error") is None


# ---- 包管理器：winget/choco/scoop----

def test_detect_pkg_manager_windows(monkeypatch):
    from aish import executor

    def fake_which(name):
        return name if name in ("winget", "scoop", "choco") else None

    monkeypatch.setattr(executor.shutil, "which", fake_which)
    pm = executor.detect_pkg_manager()
    assert pm is not None and pm["name"] == "winget"


def test_is_installable_winget_match_form(monkeypatch):
    from aish import executor

    monkeypatch.setattr(executor.shutil, "which", lambda n: "winget" if n == "winget" else None)
    monkeypatch.setattr(executor, "is_pkg_installed", lambda pkg, timeout=8: False)

    class FakeProc:
        returncode = 0
        stdout = "Microsoft.WindowsTerminal 1.20 winget\n"

    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return FakeProc()

    monkeypatch.setattr(executor.subprocess, "run", fake_run)
    # winget 的 check 走 match 输出正则（rc=0 但无结果也不可信）
    assert executor.is_installable("WindowsTerminal") is True
    assert calls and calls[0][:2] == ["winget", "search"]  # 名称搜索（非 --id 精确匹配）


def test_is_installable_winget_no_match(monkeypatch):
    from aish import executor

    monkeypatch.setattr(executor.shutil, "which", lambda n: "winget" if n == "winget" else None)
    monkeypatch.setattr(executor, "is_pkg_installed", lambda pkg, timeout=8: False)

    class FakeProc:
        returncode = 0
        stdout = "No package found matching input criteria.\n"

    monkeypatch.setattr(executor.subprocess, "run", lambda argv, **kw: FakeProc())
    assert executor.is_installable("DefinitelyNotARealPkg") is False


def test_is_installable_skips_list_when_not_in_repo(monkeypatch):
    """仓库里没有（search 无结果）→ 直接 False，不跑昂贵的 is_pkg_installed(list)。"""
    from aish import executor

    monkeypatch.setattr(executor.shutil, "which", lambda n: "winget" if n == "winget" else None)
    called = []

    def fake_installed(pkg, timeout=30):
        called.append(pkg)
        return False

    monkeypatch.setattr(executor, "is_pkg_installed", fake_installed)

    class FakeProc:
        returncode = 0
        stdout = "No package found matching input criteria.\n"

    monkeypatch.setattr(executor.subprocess, "run", lambda argv, **kw: FakeProc())
    assert executor.is_installable("DefinitelyNotARealPkg") is False
    assert called == []        # 没跑 list：先 search 命中不了就提前返回


def test_is_pkg_installed_winget_case_insensitive(monkeypatch):
    """winget list 输出包显示名大小写不定（ffmpeg→FFmpeg），installed 匹配须大小写不敏感。"""
    from aish import executor

    monkeypatch.setattr(executor.shutil, "which", lambda n: "winget" if n == "winget" else None)

    class FakeProc:
        returncode = 0
        stdout = "FFmpeg  Gyan.FFmpeg  9.0  winget\n"

    monkeypatch.setattr(executor.subprocess, "run", lambda argv, **kw: FakeProc())
    executor.init_installed_cache()      # 启动初始化：枚举全集填充缓存（纯读前必须）
    assert executor.is_pkg_installed("ffmpeg") is True


def test_is_pkg_installed_winget_exact_name_match(monkeypatch):
    """精确匹配 Name 列：单字母 a 不能命中名字含 a 的包（Obsidian）。"""
    from aish import executor

    monkeypatch.setattr(executor.shutil, "which", lambda n: "winget" if n == "winget" else None)

    class FakeProc:
        returncode = 0
        stdout = "FFmpeg  Gyan.FFmpeg  9.0  winget\nObsidian  Obsidian.Obsidian  1.0  winget\n"

    monkeypatch.setattr(executor.subprocess, "run", lambda argv, **kw: FakeProc())
    executor.init_installed_cache()
    assert executor.is_pkg_installed("ffmpeg") is True       # 精确命中 FFmpeg
    assert executor.is_pkg_installed("Obsidian") is True     # 精确命中 Obsidian
    assert executor.is_pkg_installed("a") is False           # 不是包名，不子串命中


# ---- 风险模型：Windows 命令----

def test_assess_risk_windows_dangerous():
    from aish.executor import assess_risk, Risk
    assert assess_risk("Remove-Item -Recurse -Force foo") == Risk.DANGEROUS
    assert assess_risk("Remove-Item -Force x") == Risk.DANGEROUS
    assert assess_risk("format c:") == Risk.DANGEROUS
    assert assess_risk("del /s /q *") == Risk.DANGEROUS
    assert assess_risk("rd /s /q build") == Risk.DANGEROUS
    assert assess_risk("Stop-Computer") == Risk.DANGEROUS
    assert assess_risk("diskpart") == Risk.DANGEROUS


def test_assess_risk_windows_safe():
    from aish.executor import assess_risk, Risk
    assert assess_risk("Get-ChildItem") == Risk.SAFE
    assert assess_risk("Get-Process") == Risk.SAFE
    assert assess_risk("dir") == Risk.SAFE
    assert assess_risk("type foo.txt") == Risk.SAFE
    # 含重定向（写）的 Get-* 仍不判 SAFE
    assert assess_risk("Get-ChildItem > out.txt") == Risk.WRITE


# ---- 路由：PowerShell 内建/cmdlet----

def test_classify_windows_builtins():
    from aish.router import classify, Route
    assert classify("dir") == Route.COMMAND
    assert classify("Get-ChildItem") == Route.COMMAND
    assert classify("del *.tmp") == Route.COMMAND
    assert classify("Get-Process") == Route.COMMAND


# ---- context：Windows shell 识别----

def test_shell_desc_windows(monkeypatch):
    from aish.platform.windows import context as wctx
    monkeypatch.delenv("PSModulePath", raising=False)
    monkeypatch.setenv("COMSPEC", "C:\\Windows\\System32\\cmd.exe")
    assert wctx.shell_desc() == "cmd.exe"
    monkeypatch.setenv("PSModulePath", "C:\\Program Files\\PowerShell\\7\\Modules")
    assert wctx.shell_desc() == "PowerShell"


# ---- Windows 后端：回显抑制状态机（核心设计）----

def test_windows_backend_echo_swallow_and_capture():
    """写命令前置 IN_PROMPT → PSReadLine 回显被吞，C 后输出被捕获，D 拿退出码。

    OSC 133 帧语义：A→IN_PROMPT、C→IN_OUTPUT（输出开始）、D→IDLE（带退出码）。
    Windows 注入的 AddToHistoryHandler 发 C、prompt 发 D+OSC7+A，与 POSIX 一致。
    """
    from aish.osc import OscParser, IN_PROMPT, IN_OUTPUT

    p = OscParser()
    p.begin_command()
    p.state = IN_PROMPT                     # 等价 shell_backend_win._run_persistent 的写法

    echo, _ = p.feed("dir")                 # PSReadLine 把 aish 写入的命令当按键回显
    assert echo == ""                       # IN_PROMPT 段吞掉回显（不回显、不捕获）

    echo, _ = p.feed("\x1b]133;C;aid=1\x07")   # AddToHistoryHandler 发 C
    assert p.state == IN_OUTPUT             # C → 输出开始

    echo, events = p.feed("listing\r\n")    # 命令输出
    assert echo == "listing\r\n"            # 输出回显
    assert any(k == "output" for k, _ in events)  # 且进捕获

    echo, events = p.feed("\x1b]133;D;0;aid=1\x07")  # prompt 发 D（带退出码 0）
    assert p.frame_done and p.exit_code == 0


def test_run_persistent_captures_output_and_exit_code():
    """用假 ConPTY 进程跑 _run_persistent：验证写 \r、吞回显、捕获输出、退出码。"""
    from aish.platform.windows import shell as w

    class FakeProc:
        def __init__(self):
            self.written = ""
            self.alive = True

        def write(self, data):
            self.written += data

        def isalive(self):
            return self.alive

    b = w.WindowsShellBackend()
    b._available = True
    b._proc = FakeProc()
    b._queue = queue.Queue()
    # 脚本化读流（pywinpty 3.0 的 read 返回 str）：回显(吞) → C → 输出 → D;42
    for c in ("dir", "\x1b]133;C;aid=1\x07", "foo.txt\r\n",
              "\x1b]133;D;42;aid=1\x07"):
        b._queue.put(c)

    code, out = b._run_persistent(
        "dir", capture=True, interactive_stdin=False, echo=False,
        output_tap=None, mask_output=False, fullscreen=False,
        tail_capture=False, log_file=None)

    assert b._proc.written == "dir\r"       # pywinpty write 收 str；Windows Enter = CR
    assert code == 42
    assert "foo.txt" in out


def test_ps_inject_has_required_hooks():
    from aish.platform.windows.shell import _PS_INJECT
    assert "function global:prompt" in _PS_INJECT
    assert "AddToHistoryHandler" in _PS_INJECT
    assert "133;D" in _PS_INJECT
    assert "133;C" in _PS_INJECT
    assert "133;A" in _PS_INJECT
    assert "7;file://" in _PS_INJECT
    assert "HistorySaveStyle SaveNothing" in _PS_INJECT


# ---- Windows 后端：Get-Command 解析----

def test_resolve_in_shell_get_command(monkeypatch):
    from aish.platform.windows import shell as w
    w._RESOLVE_CACHE.clear()

    state = {"out": "Cmdlet"}

    class FakeBackend:
        @classmethod
        def get(cls):
            return cls()

        def run(self, cmd, capture=True, echo=False):
            assert "Get-Command" in cmd
            return 0, state["out"]

    monkeypatch.setattr(w, "WindowsShellBackend", FakeBackend)
    assert w.resolve_in_shell("Get-ChildItem") == "builtin"

    state["out"] = "Alias"
    w._RESOLVE_CACHE.clear()
    assert w.resolve_in_shell("ls") == "alias"

    state["out"] = "Application"
    w._RESOLVE_CACHE.clear()
    assert w.resolve_in_shell("git") == "command"

    state["out"] = "Function"
    w._RESOLVE_CACHE.clear()
    assert w.resolve_in_shell("myfunc") == "function"

    w._RESOLVE_CACHE.clear()


def test_resolve_in_shell_empty_none():
    from aish.platform.windows import shell as w
    w._RESOLVE_CACHE.clear()
    assert w.resolve_in_shell("") == "none"
    assert w.resolve_in_shell("   ") == "none"


# ---- OSC7 cwd：Windows 反斜杠盘符路径----

def test_osc7_windows_drive_path():
    from aish.osc import OscParser
    p = OscParser()
    # PowerShell 发的 OSC7 是 file://hostnameC:\path（主机名后直接接盘符，无 / 分隔）
    # 这里 hostname=SUHPPI，path=C:\Users\shiji → 整体 SUHPPIC:\Users\shiji
    p.feed("\x1b]7;file://SUHPPIC:\\Users\\shiji\x07")
    assert p.cwd == "C:\\Users\\shiji"


def test_osc7_posix_path_still_works():
    from aish.osc import OscParser
    p = OscParser()
    p.feed("\x1b]7;file://hostname/usr/local\x07")
    assert p.cwd == "/usr/local"


# ---- 工具检测：Windows Store 0 字节伪执行别名----

def test_which_real_filters_zero_byte_store_stub(monkeypatch):
    from aish import context
    stub = r"C:\Users\x\AppData\Local\Microsoft\WindowsApps\python3.exe"
    monkeypatch.setattr(context.shutil, "which", lambda c: stub)
    monkeypatch.setattr(context.os.path, "getsize", lambda p: 0)
    assert context.which_real("python3") == ""          # 0 字节伪文件 → 判不可用

    monkeypatch.setattr(context.os.path, "getsize", lambda p: 104952)
    assert context.which_real("python3") == stub        # 真文件 → 正常返回


def test_which_real_delegates_zero_byte_to_platform(monkeypatch):
    """0 字节文件交给平台层判断（Windows 读 alias 目标是否已装），机制级、无需白名单。"""
    from aish import context
    import aish.platform as P
    alias = r"C:\Users\x\AppData\Local\Microsoft\WindowsApps\winget.EXE"
    monkeypatch.setattr(context.shutil, "which", lambda c: alias)
    monkeypatch.setattr(context.os.path, "getsize", lambda p: 0)

    monkeypatch.setattr(P, "is_valid_zero_byte_executable", lambda p: True)
    assert context.which_real("winget") == alias          # 平台判真 → 放行

    monkeypatch.setattr(P, "is_valid_zero_byte_executable", lambda p: False)
    assert context.which_real("winget") == ""             # 平台判伪 → 过滤


# ---- Windows 分页器（prompt_toolkit 全屏分页，/o 委托给它）----

def test_windows_pager_strips_ansi():
    from aish.platform.windows import pager as wp
    assert wp._strip_ansi("\x1b[1mhello\x1b[0m world") == "hello world"
    assert wp._strip_ansi("\x1b[90mgray\x1b[0m") == "gray"
    assert wp._strip_ansi("plain") == "plain"


def test_windows_pager_builds_fullscreen_app(monkeypatch):
    """show_paged 构造全屏 Application 并 run（真正 run 需 TTY，此处 stub）。"""
    from aish.platform.windows import pager as wp
    import prompt_toolkit

    captured = {}

    class FakeApp:
        def __init__(self, **kw):
            captured["kw"] = kw

        def run(self):
            captured["ran"] = True

    monkeypatch.setattr(prompt_toolkit, "Application", FakeApp)
    wp.show_paged("\x1b[1mcmd\x1b[0m\nline1\nline2")

    assert captured.get("ran") is True
    assert captured["kw"].get("full_screen") is True
    assert captured["kw"].get("layout") is not None


# ---- Windows 后端：Ctrl+C 中断 ----

def test_windows_backend_interrupt_uses_sendintr():
    """interrupt 用 pywinpty 的 sendintr（真 Ctrl+C），非写裸 \\x03。"""
    from aish.platform.windows import shell as w

    class FakeProc:
        def __init__(self):
            self.calls = []

        def sendintr(self):
            self.calls.append("sendintr")

        def write(self, data):
            self.calls.append(("write", data))

    b = w.WindowsShellBackend()
    b._proc = FakeProc()
    b.interrupt()
    assert "sendintr" in b._proc.calls
    assert ("write", "\x03") not in b._proc.calls


def test_windows_backend_interrupt_falls_back_to_write():
    """老版本 pywinpty 无 sendintr 时兜底写 \\x03。"""
    from aish.platform.windows import shell as w

    class FakeProc:
        def __init__(self):
            self.written = []

        def write(self, data):
            self.written.append(data)

    b = w.WindowsShellBackend()
    b._proc = FakeProc()          # 无 sendintr 属性
    b.interrupt()
    assert b._proc.written == ["\x03"]
