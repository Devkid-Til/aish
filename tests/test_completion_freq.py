"""频率排行榜测试：Tab 补全高频命令优先。

频次来源 readline 历史（懒统计 + 缓存）+ bump_freq 实时累加。
不依赖真实终端——直接驱动 _command_frequencies/_sort_by_freq/bump_freq。
"""

from __future__ import annotations

import aish.completion as comp


def _reset():
    comp._freq_cache = None


def test_sort_by_freq_high_first(monkeypatch):
    """频次高的命令排在同前缀候选的最前。"""
    _reset()
    monkeypatch.setattr(comp, "_command_frequencies",
                        lambda: {"git": 10, "go": 1, "grep": 5})
    ranked = comp._sort_by_freq(["go", "grep", "git"])
    assert ranked[0] == "git"          # 频次 10 最高
    assert ranked[1] == "grep"         # 5
    assert ranked[2] == "go"           # 1


def test_sort_by_freq_unknown_commands_fall_back_alpha(monkeypatch):
    """历史里没出现过的命令（频次 0）：排高频之后，彼此字典序。"""
    _reset()
    monkeypatch.setattr(comp, "_command_frequencies", lambda: {"git": 3})
    ranked = comp._sort_by_freq(["gcloud", "git", "gawk"])
    assert ranked[0] == "git"
    assert ranked[1:] == ["gawk", "gcloud"]   # 0 频次按字典序


def test_bump_freq_accumulates(monkeypatch):
    """bump_freq 在已统计的缓存上累加首词频次。"""
    _reset()
    monkeypatch.setattr(comp, "_command_frequencies", lambda: {"git": 2})
    comp._freq_cache = {"git": 2}
    comp.bump_freq("git status")
    comp.bump_freq("git log")
    assert comp._freq_cache["git"] == 4


def test_bump_freq_noop_when_uncached():
    """尚未统计（缓存 None）时 bump_freq 跳过，不崩。"""
    _reset()
    comp.bump_freq("git status")          # 不抛异常
    assert comp._freq_cache is None


def test_command_frequencies_reads_history(monkeypatch):
    """_command_frequencies 从 input 模块的 prompt_toolkit 历史统计首词频次。"""
    _reset()
    hist = ["git status", "git log", "ls", "git diff", "pwd"]
    import aish.input as inp
    monkeypatch.setattr(inp, "history_strings", lambda: hist)
    freq = comp._command_frequencies()
    assert freq["git"] == 3 and freq["ls"] == 1 and freq["pwd"] == 1
    _reset()
