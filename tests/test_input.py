"""输入层（prompt_toolkit）测试：AishCompleter 补全 / ask 问答 / 频次接线。

不驱动真实终端——直接调 AishCompleter.get_completions 与 ask 的返回约定。
幽灵建议/历史由 prompt_toolkit 内部处理，行为由 pty 冒烟兜底。
"""

from __future__ import annotations

import pytest

import aish.input as inp
import aish.completion as comp
from prompt_toolkit.document import Document
from prompt_toolkit.history import InMemoryHistory


def _comps(text: str):
    """对一段「光标前文本」取补全候选（display_text 列表）。"""
    doc = Document(text, cursor_position=len(text))
    return [c.text for c in inp.AishCompleter().get_completions(doc, None)]


# ---- 命令位 vs 参数位 ----

def test_command_position_completes_command_names():
    """命令位（首词）：补命令名。git 前缀应补出 git。"""
    out = _comps("git")
    assert "git" in out


def test_command_position_high_freq_first(monkeypatch):
    """命令位候选按历史频次高频优先（_sort_by_freq 接线生效）。"""
    comp._freq_cache = None
    monkeypatch.setattr(comp, "_command_frequencies",
                        lambda: {"git": 9, "go": 1, "grep": 5})
    out = _comps("g")
    assert out and out[0] == "git"
    comp._freq_cache = None


def test_arg_position_completes_paths(tmp_path, monkeypatch):
    """参数位（命令后跟空格）：补文件路径，目录结尾 /。"""
    (tmp_path / "somedir").mkdir()
    (tmp_path / "somefile.txt").write_text("x")
    monkeypatch.chdir(tmp_path)
    out = _comps("cd some")
    assert any(c == "somedir/" for c in out)
    assert any(c == "somefile.txt" for c in out)   # 结尾空格被剥掉


def test_arg_position_strips_readline_trailing_space(tmp_path, monkeypatch):
    """_path_completions 的 readline 风格结尾空格，在 input 层被剥掉（prompt_toolkit 不需要）。"""
    (tmp_path / "f.txt").write_text("x")
    monkeypatch.chdir(tmp_path)
    out = _comps("cat f")
    assert all(not c.endswith(" ") for c in out)


# ---- ask 问答 ----

def test_ask_returns_stripped(monkeypatch):
    """ask 返回 strip 后的输入。"""
    class _FakeSession:
        def __init__(self, **k): pass
        def prompt(self, *a, **k): return "  yes  "
    monkeypatch.setattr(inp, "PromptSession", _FakeSession)
    assert inp.ask("确认? ") == "yes"


def test_ask_interrupt_returns_none(monkeypatch, capsys):
    """ask 中 Ctrl+C/Ctrl+D → 返回 None（取消），换行不抛栈。"""
    class _FakeSession:
        def __init__(self, **k): pass
        def prompt(self, *a, **k): raise KeyboardInterrupt
    monkeypatch.setattr(inp, "PromptSession", _FakeSession)
    assert inp.ask("确认? ") is None
    assert capsys.readouterr().out == "\n"      # 只换行


def test_ask_session_is_clean(monkeypatch):
    """ask 用的 session 不带历史/补全/幽灵建议（避免输 yes/no 被干扰）。"""
    captured = {}
    class _FakeSession:
        def __init__(self, **k): captured.update(k)
        def prompt(self, *a, **k): return "y"
    monkeypatch.setattr(inp, "PromptSession", _FakeSession)
    inp.ask("确认? ")
    assert captured.get("completer") is None
    assert captured.get("auto_suggest") is None
    assert captured.get("history") is None


def test_arg_position_trailing_space_completes_cwd(tmp_path, monkeypatch):
    """`ls `（尾部空格）：应补当前目录全部条目（空前缀），而非补以 "ls" 开头的文件。

    回归：原实现 text.split() 丢掉空尾词，word 误取成 'ls'，导致 `cat `<Tab> 无候选。
    """
    (tmp_path / "alpha.txt").write_text("x")
    (tmp_path / "beta.txt").write_text("x")
    monkeypatch.chdir(tmp_path)
    out = _comps("cat ")
    assert "alpha.txt" in out and "beta.txt" in out


# ---- read_line 主路径（Finding 4：此前零覆盖）----

def test_read_line_builds_session_once_with_right_kwargs(monkeypatch):
    """read_line 走懒建单例：首次用正确 kwargs 建 session，之后复用（不每次重建）。"""
    inp._session = None                       # 重置单例
    built = []
    class _FakeSession:
        def __init__(self, **k): built.append(k)
        def prompt(self, *a, **k): return "ls"
    monkeypatch.setattr(inp, "PromptSession", _FakeSession)
    assert inp.read_line("p1") == "ls"
    assert inp.read_line("p2") == "ls"
    assert len(built) == 1                    # 只建一次（复用单例）
    kw = built[0]
    assert kw.get("completer") is not None    # 主输入带补全
    assert kw.get("auto_suggest") is not None # 带幽灵建议
    assert kw.get("complete_while_typing") is False
    inp._session = None                       # 清理，不污染其它测试


def test_read_line_prefill_passes_default(monkeypatch):
    """read_line_prefill 把 prefill 作为 default 传给 prompt（Ctrl+C 恢复机制）。"""
    inp._session = None
    seen = {}
    class _FakeSession:
        def __init__(self, **k): pass
        def prompt(self, *a, **k): seen.update(k); return "restored"
    monkeypatch.setattr(inp, "PromptSession", _FakeSession)
    assert inp.read_line_prefill("p", "git sta") == "restored"
    assert seen.get("default") == "git sta"
    inp._session = None


# ---- 频次数据源接线 ----

def test_history_strings_returns_list():
    """history_strings 返回历史命令列表（list of str）。"""
    out = inp.history_strings()
    assert isinstance(out, list)


# ---- 退出指令不进历史（remove_last_history）----

def test_remove_last_history_pops_exit(monkeypatch):
    """exit/quit 刚记进历史后被摘掉；末条非 exit 时不误删真实命令。"""
    monkeypatch.setattr(inp, "load_settings", lambda: {"persist_history": False})
    inp._history = None
    try:
        h = inp._get_history()          # InMemoryHistory
        h.append_string("ls"); h.append_string("git status"); h.append_string("exit")
        assert "exit" in inp.history_strings()
        inp.remove_last_history()
        assert inp.history_strings() == ["ls", "git status"]
        # 最新一条非 exit/quit → 再调一次不误删
        inp.remove_last_history()
        assert inp.history_strings() == ["ls", "git status"]
        # quit 同样摘掉
        h.append_string("quit")
        inp.remove_last_history()
        assert inp.history_strings() == ["ls", "git status"]
    finally:
        inp._history = None


def test_record_history_appends(monkeypatch):
    """record_history 把已执行命令追加进历史（供 agent 补记，与手敲同一份历史）。"""
    monkeypatch.setattr(inp, "load_settings", lambda: {"persist_history": False})
    inp._history = None
    try:
        inp.record_history("git status")
        inp.record_history("ls -la")
        assert inp.history_strings() == ["git status", "ls -la"]
    finally:
        inp._history = None


# ---- 历史落盘 + 脱敏门禁（persist_history）----

def test_get_history_persist_false_is_inmemory(monkeypatch):
    """persist_history=False → 纯内存历史（原行为，零落盘）。"""
    monkeypatch.setattr(inp, "load_settings", lambda: {"persist_history": False})
    inp._history = None
    try:
        assert isinstance(inp._get_history(), InMemoryHistory)
    finally:
        inp._history = None


def test_redacting_history_disk_redacted_memory_raw(monkeypatch, tmp_path):
    """persist_history=True：内存留原文，写盘那一刻过 redact 门禁（密钥变占位符）。"""
    monkeypatch.setattr(inp, "load_settings", lambda: {"persist_history": True})
    monkeypatch.setattr(inp, "COMMAND_HISTORY_FILE", tmp_path / "cmd_hist")
    inp._history = None
    try:
        tok = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
        raw = f"git push https://{tok}@github.com/o/r.git"
        inp._get_history().append_string(raw)
        # 内存：原文（同会话 ↑ 翻得出完整命令）
        assert raw in inp.history_strings()
        # 盘上：脱敏（无 tok，有占位符）
        disk = (tmp_path / "cmd_hist").read_text(encoding="utf-8")
        assert tok not in disk
        assert "[GH_TOKEN]" in disk
    finally:
        inp._history = None


def test_redacting_history_skips_exit_quit_on_disk(monkeypatch, tmp_path):
    """exit/quit 控制词不落盘（也不进内存——由 remove_last_history 摘）。"""
    monkeypatch.setattr(inp, "load_settings", lambda: {"persist_history": True})
    monkeypatch.setattr(inp, "COMMAND_HISTORY_FILE", tmp_path / "cmd_hist")
    inp._history = None
    try:
        h = inp._get_history()
        h.append_string("exit")
        h.append_string("quit")
        h.append_string("ls")
        disk = (tmp_path / "cmd_hist").read_text(encoding="utf-8")
        assert "exit" not in disk and "quit" not in disk
        assert "ls" in disk
    finally:
        inp._history = None


def test_redacting_history_reload_reads_redacted(monkeypatch, tmp_path):
    """跨会话重读（新实例 load_history_strings）拿到的是脱敏版——秘密已从盘上消失。"""
    monkeypatch.setattr(inp, "COMMAND_HISTORY_FILE", tmp_path / "cmd_hist")
    h = inp._RedactingFileHistory(str(tmp_path / "cmd_hist"))
    h.append_string("AWS_SECRET_ACCESS_KEY=supersecret123")
    h2 = inp._RedactingFileHistory(str(tmp_path / "cmd_hist"))
    loaded = list(h2.load_history_strings())   # 新→旧
    assert any("supersecret123" not in s and "AWS_SECRET_ACCESS_KEY=[REDACTED]" in s
               for s in loaded)


def test_graceful_exit_closes_backend_and_prints(monkeypatch, capsys):
    """_graceful_exit：打「再见」+ 显式 close 常驻 shell（close 异常也被吞，不阻碍退出）。"""
    import aish.cli as cli
    calls = []
    class _FakeBackend:
        def close(self): calls.append("close")
    monkeypatch.setattr("aish.platform.ShellBackend.get", classmethod(lambda cls: _FakeBackend()))
    cli._graceful_exit()
    assert calls == ["close"]                     # 主动回收了常驻 shell
    assert "再见" in capsys.readouterr().out

    # close 抛异常 → 仍不传播（退出不被回收失败阻碍）
    class _BadBackend:
        def close(self): raise RuntimeError("boom")
    monkeypatch.setattr("aish.platform.ShellBackend.get", classmethod(lambda cls: _BadBackend()))
    cli._graceful_exit()                          # 不抛栈即通过
    assert "再见" in capsys.readouterr().out


def test_cpr_disabled_to_avoid_dsr_leak():
    """U1：关掉 prompt_toolkit 的 CPR（DSR 光标查询），避免真终端漏 ^[[28;1R。

    prompt_toolkit 默认发 ESC[6n 查光标位置，响应 ESC[行;列R 常在它没读 stdin 时
    回来、漏成乱码。aish 靠 PROMPT_TOOLKIT_NO_CPR=1 让 prompt_toolkit 压根不发 DSR
    （input 模块 import 时已设置）。之前靠 OscParser 吞是修错了层——那个响应不走 pty。
    """
    import os
    assert os.environ.get("PROMPT_TOOLKIT_NO_CPR") == "1"

