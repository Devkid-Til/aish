"""全屏/行式交互命令识别 + 走常驻 shell 的通路开关测试。

真·全屏（vim/top，重绘整屏）→ capture=False + stdin 转发 + 进 pyte 内存屏（fullscreen=True）。
行式交互（ssh/telnet/REPL，逐行读写）→ capture=False + stdin 转发，但 fullscreen=False
（不进内存屏——行式输出在字符网格里错位会卡死，macOS 上 ssh「输不进」即此）。
行为由 pty 冒烟兜底，这里断言接线。
"""

from __future__ import annotations

import importlib

import pytest

import aish.config as cfg_mod
import aish.agent as agent_mod
import aish.meta as meta_mod
import aish.executor as executor_mod


@pytest.fixture()
def mods(monkeypatch, tmp_path):
    monkeypatch.setenv("AISH_CONFIG_DIR", str(tmp_path))
    importlib.reload(cfg_mod)
    importlib.reload(meta_mod)
    importlib.reload(agent_mod)
    # 注意：不 reload executor_mod——reload 会新建 Risk 枚举类，破坏其身份，
    # 使同进程内 test_executor 里 assess_risk(...) == Risk.SAFE 的枚举比较
    # 假失败（顺序依赖）。本文件只测全屏判定/直通，不依赖 executor 的 config 态。
    yield executor_mod, agent_mod


# ---- 全屏命令识别 ----

def test_fullscreen_detected(mods):
    """真·全屏（重绘整屏）才判 fullscreen：进 pyte alt-screen 内存屏。"""
    ex, _ = mods
    for cmd in ("top", "htop", "vim", "nano", "less", "man", "watch"):
        assert ex.is_fullscreen_command(cmd) is True, cmd
    # 带参数也算（top -o cpu、vim file）
    assert ex.is_fullscreen_command("top -o cpu") is True
    assert ex.is_fullscreen_command("vim a.py") is True


def test_line_interactive_not_fullscreen(mods):
    """ssh/telnet/REPL 是行式交互：interactive_stdin 但不进内存屏（fullscreen=False）。

    回归：ssh 曾被误当全屏塞进 pyte 内存屏，行式输出/输入在字符网格错位，
    macOS 上表现为「连上后输不进/画面乱刷」。
    """
    ex, _ = mods
    for cmd in ("ssh", "ssh user@host", "telnet", "sftp"):
        assert ex.is_fullscreen_command(cmd) is False, cmd
        assert ex.is_line_interactive_command(cmd) is True, cmd
    # tmux/screen 是真全屏（重绘整屏），仍归全屏
    assert ex.is_fullscreen_command("tmux") is True


def test_python_bare_is_line_interactive(mods):
    """python/node 仅无参时是交互 REPL（行式）；带脚本参数是一次性执行，照常捕获。"""
    ex, _ = mods
    assert ex.is_line_interactive_command("python3") is True
    assert ex.is_line_interactive_command("python") is True
    assert ex.is_fullscreen_command("python3") is False      # REPL 是行式，非全屏
    assert ex.is_line_interactive_command("python3 script.py") is False
    assert ex.is_line_interactive_command("node app.js") is False


def test_normal_commands_not_fullscreen(mods):
    ex, _ = mods
    for cmd in ("ls", "git status", "pwd", "cat file", "grep x y", "echo hi"):
        assert ex.is_fullscreen_command(cmd) is False, cmd


def test_run_captured_fullscreen_via_persistent_shell(mods):
    """全屏命令走常驻 shell：capture=False（丢涂鸦）+ stdin 转发，返回 (code, "")。"""
    ex, _ = mods
    seen = {}
    import aish.shell_backend as sb
    orig = sb.run_persistent
    def fake(command, capture=True, interactive_stdin=False, echo=True, **kw):
        seen.update(command=command, capture=capture,
                    interactive_stdin=interactive_stdin, echo=echo)
        return 0, ""
    sb.run_persistent = fake
    try:
        code, out = ex.run_captured("vim a.py")
    finally:
        sb.run_persistent = orig
    assert seen == {"command": "vim a.py", "capture": False,
                    "interactive_stdin": True, "echo": True}
    assert code == 0 and out == ""               # 画在屏幕上，无可捕获文本


def test_run_captured_line_interactive_not_fullscreen(mods):
    """行式交互（ssh）走常驻 shell：interactive_stdin 转发 + capture=False，
    但 fullscreen=False（不进 pyte 内存屏）——区别于 vim 的全屏通路。"""
    ex, _ = mods
    seen = {}
    import aish.shell_backend as sb
    orig = sb.run_persistent
    def fake(command, capture=True, interactive_stdin=False, echo=True,
             fullscreen=True, **kw):
        seen.update(command=command, capture=capture,
                    interactive_stdin=interactive_stdin, fullscreen=fullscreen)
        return 0, ""
    sb.run_persistent = fake
    try:
        code, out = ex.run_captured("ssh user@host")
    finally:
        sb.run_persistent = orig
    assert seen == {"command": "ssh user@host", "capture": False,
                    "interactive_stdin": True, "fullscreen": False}
    assert code == 0 and out == ""


def test_run_captured_normal_captures_no_stdin(mods):
    """普通命令：capture=True、不转发 stdin。"""
    ex, _ = mods
    seen = {}
    import aish.shell_backend as sb
    orig = sb.run_persistent
    def fake(command, capture=True, interactive_stdin=False, echo=True, **kw):
        seen.update(capture=capture, interactive_stdin=interactive_stdin, echo=echo)
        return 0, "out"
    sb.run_persistent = fake
    try:
        code, out = ex.run_captured("ls")
    finally:
        sb.run_persistent = orig
    assert seen == {"capture": True, "interactive_stdin": False, "echo": True}
    assert code == 0 and out == "out"


def test_run_captured_normal_uses_persistent_shell(mods):
    """普通命令走常驻 shell 后端（阶段 2）：run_persistent 被调用并返回其结果。"""
    ex, _ = mods
    called = []
    import aish.shell_backend as sb
    orig = sb.run_persistent
    sb.run_persistent = lambda c, capture=True, interactive_stdin=False, echo=True, **kw: called.append((c, echo)) or (0, "ok")
    try:
        code, out = ex.run_captured("ls")
    finally:
        sb.run_persistent = orig
    assert called == [("ls", True)]             # 用户命令 echo=True 实时回显
    assert code == 0 and out == "ok"


def test_run_captured_display_disables_echo(mods):
    """传 display（AI LOOK 折叠展示）→ 后端 echo=False，剥净输出交给 display。"""
    ex, _ = mods
    seen = {}
    import aish.shell_backend as sb
    orig = sb.run_persistent
    def fake(c, capture=True, interactive_stdin=False, echo=True, **kw):
        seen["echo"] = echo
        return 0, "file1\nfile2"
    sb.run_persistent = fake
    shown = []
    try:
        code, out = ex.run_captured("ls", display=lambda t: shown.append(t))
    finally:
        sb.run_persistent = orig
    assert seen["echo"] is False                # LOOK 不实时回显
    assert shown == ["file1\nfile2"]            # 输出交给 display 折叠
    assert code == 0 and out == "file1\nfile2"


def test_run_captured_persistent_disabled_falls_back(mods, monkeypatch):
    """AISH_NO_PERSISTENT_SHELL=1 → 跳过新后端，回落独立 pty（run_captured_tty）。"""
    ex, _ = mods
    monkeypatch.setenv("AISH_NO_PERSISTENT_SHELL", "1")
    called = []
    import aish.prompt as P
    orig_tty = P.run_captured_tty
    P.run_captured_tty = lambda c: called.append(c) or (0, "ok")
    try:
        code, out = ex.run_captured("ls")
    finally:
        P.run_captured_tty = orig_tty
    assert called == ["ls"] and code == 0 and out == "ok"


# ---- 密码提示命令（sudo/su/doas）：stdin 转发 + 遮罩显示，不进全屏内存屏 ----

def test_needs_password_prompt_detected(mods):
    """sudo/su/doas 首词触发密码提示判定；普通命令不触发。"""
    ex, _ = mods
    for cmd in ("sudo ls", "sudo vim x", "sudo -l", "su root", "su -", "doas ls"):
        assert ex.needs_password_prompt(cmd) is True, cmd
    for cmd in ("ls", "git status", "echo sudo", "cat /etc/sudoers"):
        assert ex.needs_password_prompt(cmd) is False, cmd


def test_run_captured_sudo_forwards_stdin_masked_no_fullscreen(mods):
    """sudo 命令：interactive_stdin=True（密码进 pty）+ mask_output=True（不透明显示）
    + capture=True（行式，保留输出）——修复密码明码/输不进/回车无效。"""
    ex, _ = mods
    seen = {}
    import aish.shell_backend as sb
    orig = sb.run_persistent
    def fake(command, capture=True, interactive_stdin=False, echo=True, mask_output=False, **kw):
        seen.update(command=command, capture=capture, interactive_stdin=interactive_stdin,
                    mask_output=mask_output)
        return 0, ""
    sb.run_persistent = fake
    try:
        code, out = ex.run_captured("sudo ls")
    finally:
        sb.run_persistent = orig
    assert seen == {"command": "sudo ls", "capture": True,
                    "interactive_stdin": True, "mask_output": True}
    assert code == 0


def test_run_captured_sudo_fullscreen_prefers_fullscreen(mods):
    """sudo vim：真实命令是全屏 → 走全屏内存屏（capture=False），不走密码遮罩。"""
    ex, _ = mods
    seen = {}
    import aish.shell_backend as sb
    orig = sb.run_persistent
    def fake(command, capture=True, interactive_stdin=False, echo=True, mask_output=False, **kw):
        seen.update(capture=capture, interactive_stdin=interactive_stdin, mask_output=mask_output)
        return 0, ""
    sb.run_persistent = fake
    try:
        ex.run_captured("sudo vim a.py")
    finally:
        sb.run_persistent = orig
    # 全屏优先：capture=False（丢涂鸦），mask_output=False（进 alt-screen 而非遮罩）
    assert seen == {"capture": False, "interactive_stdin": True, "mask_output": False}
