"""记忆优化测试：显著性分层滚动 + 轻量持久事实（facts.json）。

不联网、不跑命令。facts 用 AISH_CONFIG_DIR 隔离到临时目录。
"""

from __future__ import annotations

import importlib

import pytest

import aish.config as cfg_mod
from aish.memory import Memory, Turn


@pytest.fixture()
def cfg_tmp(monkeypatch, tmp_path):
    monkeypatch.setenv("AISH_CONFIG_DIR", str(tmp_path))
    importlib.reload(cfg_mod)
    yield cfg_mod


def _cmd_turn(cmd, code=0, out="ok", pinned=False):
    t = Turn(user_text=f"跑 {cmd}", ai_response=f"执行了 `{cmd}`", kind="command",
             command=cmd, exit_code=code, output=out, pinned=pinned)
    return t


# ---- 显著性分层 ----

def test_significant_marks_failed_and_pinned():
    assert _cmd_turn("x", code=1).significant is True     # failed
    assert _cmd_turn("x", pinned=True).significant is True  # pinned
    assert _cmd_turn("x").significant is False            # 普通成功轮


def test_failed_turn_leaves_summary_when_evicted():
    """滚动超轮数时，失败轮不直接丢——留一行摘要到 summaries。"""
    mem = Memory(max_turns=3, max_total_chars=10**9)
    mem.add(_cmd_turn("bad_cmd", code=1, out="boom"))   # 失败轮（高价值）
    for i in range(5):                                   # 灌满触发滚动
        mem.add(_cmd_turn(f"ok{i}"))
    assert mem.summaries, "失败轮被弹后应留摘要"
    assert any("bad_cmd" in s for s in mem.summaries)


def test_normal_turn_evicted_without_summary():
    """普通成功轮被弹：不留摘要（不值得记）。"""
    mem = Memory(max_turns=3, max_total_chars=10**9)
    mem.add(_cmd_turn("trivial"))
    for i in range(5):
        mem.add(_cmd_turn(f"ok{i}"))
    assert not any("trivial" in s for s in mem.summaries)


def test_summary_injected_into_messages():
    """摘要应注入 to_messages 最前（作为背景），供滚动后的指代。"""
    mem = Memory(max_turns=2, max_total_chars=10**9)
    mem.add(_cmd_turn("bad_cmd", code=1))
    for i in range(4):
        mem.add(_cmd_turn(f"ok{i}"))
    joined = "\n".join(m["content"] for m in mem.to_messages())
    assert "早前摘要" in joined and "bad_cmd" in joined


def test_clear_also_clears_summaries():
    mem = Memory(max_turns=1, max_total_chars=10**9)
    mem.add(_cmd_turn("x", code=1))
    mem.add(_cmd_turn("y"))
    mem.clear()
    assert mem.summaries == [] and len(mem) == 0


# ---- facts 持久 ----

def test_facts_add_load_dedup(cfg_tmp, tmp_path):
    m = cfg_tmp
    assert m.add_fact("我习惯用 python3") is True
    assert m.add_fact("我习惯用 python3") is False     # 去重
    assert m.load_facts() == ["我习惯用 python3"]
    assert (tmp_path / "facts.json").exists()


def test_facts_corrupt_returns_empty(cfg_tmp, tmp_path):
    (tmp_path / "facts.json").write_text("{坏")
    assert cfg_tmp.load_facts() == []                   # 不崩，回退空


def test_facts_clear(cfg_tmp):
    cfg_tmp.add_fact("a"); cfg_tmp.add_fact("b")
    assert cfg_tmp.clear_facts() == 2
    assert cfg_tmp.load_facts() == []


def test_facts_injected_into_context(cfg_tmp, monkeypatch):
    """facts 应注入 context.collect() 的「已知事实」行。"""
    cfg_tmp.add_fact("本项目用 pytest")
    import aish.context as ctx
    importlib.reload(ctx)
    out = ctx.collect()
    assert "已知事实" in out and "本项目用 pytest" in out
