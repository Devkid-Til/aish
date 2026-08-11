"""全屏命令拦截 + Ctrl+C 进程组清理测试。

全屏命令（top/vim/less…）不该走 aish 捕获管道——识别后提示用户去自己的 shell 跑。
Ctrl+C 的进程组清理依赖真实 pty/fork，单测覆盖判定逻辑，行为由 pty 冒烟兜底。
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
    ex, _ = mods
    for cmd in ("top", "htop", "vim", "nano", "less", "man", "ssh", "tmux", "watch"):
        assert ex.is_fullscreen_command(cmd) is True, cmd
    # 带参数也算（top -o cpu、vim file、ssh host）
    assert ex.is_fullscreen_command("top -o cpu") is True
    assert ex.is_fullscreen_command("vim a.py") is True
    assert ex.is_fullscreen_command("ssh user@host") is True


def test_fullscreen_python_only_when_bare(mods):
    """python/node 仅无参时是交互 REPL；带脚本参数是一次性执行，不拦。"""
    ex, _ = mods
    assert ex.is_fullscreen_command("python3") is True
    assert ex.is_fullscreen_command("python") is True
    assert ex.is_fullscreen_command("python3 script.py") is False
    assert ex.is_fullscreen_command("node app.js") is False


def test_normal_commands_not_fullscreen(mods):
    ex, _ = mods
    for cmd in ("ls", "git status", "pwd", "cat file", "grep x y", "echo hi"):
        assert ex.is_fullscreen_command(cmd) is False, cmd


def test_run_captured_intercepts_fullscreen(mods, capsys):
    """run_captured 命中全屏命令：走直通 run_passthrough，返回 (code, "")，不捕获。"""
    ex, _ = mods
    called = []
    import aish.prompt as P
    orig = P.run_passthrough
    P.run_passthrough = lambda c: called.append(c) or 0
    try:
        code, out = ex.run_captured("top")
    finally:
        P.run_passthrough = orig
    assert called == ["top"]                    # 走了直通
    assert code == 0 and out == ""              # 无文本输出（画在屏幕上）


def test_passthrough_keyboard_interrupt_returns_130(mods, capsys):
    """直通中 Ctrl+C（主 wait 抛 KeyboardInterrupt），子进程随即自行退出 → 130。"""
    import aish.prompt as P
    class _Proc:
        def __init__(self): self._n = 0
        def wait(self, timeout=None):
            self._n += 1
            if self._n == 1:
                raise KeyboardInterrupt          # 主 wait 被 Ctrl+C 打断
            return 130                           # 给它机会后自行退出（正常全屏程序）
    orig_popen = P.subprocess.Popen
    P.subprocess.Popen = lambda *a, **k: _Proc()
    orig_net = P._terminal_safety_net
    P._terminal_safety_net = lambda: None        # 单测不碰真终端
    try:
        code = P.run_passthrough("top")
    finally:
        P.subprocess.Popen = orig_popen
        P._terminal_safety_net = orig_net
    assert code == 130


def test_passthrough_calls_safety_net(mods):
    """直通返回后必调终端兜底（幂等）。"""
    import aish.prompt as P
    class _FakeProc:
        def wait(self, timeout=None): return 0     # 立即成功退出
    orig_popen = P.subprocess.Popen
    P.subprocess.Popen = lambda *a, **k: _FakeProc()
    net = []
    orig_net = P._terminal_safety_net
    P._terminal_safety_net = lambda: net.append(1)
    try:
        code = P.run_passthrough("vim x")
    finally:
        P.subprocess.Popen = orig_popen
        P._terminal_safety_net = orig_net
    assert code == 0 and net == [1]


def test_passthrough_kills_sigint_ignoring_child(mods):
    """Ctrl+C 后子进程不理会 SIGINT（wait 超时）→ 补杀兜底被调，返回 130。"""
    import aish.prompt as P
    import subprocess
    class _StubbornProc:
        pid = 99999
        def wait(self, timeout=None):
            if timeout is None:
                raise KeyboardInterrupt          # 主 wait 被 Ctrl+C 打断
            raise subprocess.TimeoutExpired("cmd", timeout)   # 给机会也不退
    orig_popen = P.subprocess.Popen
    P.subprocess.Popen = lambda *a, **k: _StubbornProc()
    killed = []
    orig_kill = P._kill_process_tree
    P._kill_process_tree = lambda proc: killed.append(proc.pid)
    orig_net = P._terminal_safety_net
    P._terminal_safety_net = lambda: None
    try:
        code = P.run_passthrough("top")
    finally:
        P.subprocess.Popen = orig_popen
        P._kill_process_tree = orig_kill
        P._terminal_safety_net = orig_net
    assert code == 130 and killed == [99999]     # 补杀被触发


def test_run_captured_normal_unaffected(mods, capsys):
    """普通命令不受全屏分支影响（pty 路径被 stub，验证仍被调用）。"""
    ex, _ = mods
    called = []
    import aish.prompt as P
    orig_tty = P.run_captured_tty
    P.run_captured_tty = lambda c: called.append(c) or (0, "ok")
    try:
        code, out = ex.run_captured("ls")
    finally:
        P.run_captured_tty = orig_tty
    assert called == ["ls"] and code == 0 and out == "ok"
