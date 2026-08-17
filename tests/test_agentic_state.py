"""agentic 状态机纯逻辑测试：State / 转移表 / can_transition / transition。

不驱动 loop、不 mock interpret——只测 aish.agentic 里的纯零件，以及
agent._HANDLERS 与状态的覆盖关系（驱动循环依赖它们，覆盖缺失即 loop 会卡死/漏状态）。
"""

from __future__ import annotations

import pytest

import aish.agent as ag
import aish.agentic as agentic
from aish.agentic import State


# ---- 转移表完备性 ----

def test_transition_table_covers_every_state():
    """每个 State 在 TRANSITIONS 里都有一行（含终态的空集）。"""
    for s in State:
        assert s in agentic.TRANSITIONS, s


def test_terminal_states_have_no_outgoing():
    """终态（ANSWER/CANCEL）不可再转移。"""
    for s in agentic.TERMINAL:
        assert agentic.TRANSITIONS[s] == frozenset(), s


def test_handlers_cover_nonterminal_states_exactly():
    """驱动循环：每个非终态都有一个 handler，且 handler 不多不少只覆盖非终态。"""
    nonterminal = set(State) - agentic.TERMINAL
    assert set(ag._HANDLERS) == nonterminal


def test_transition_table_targets_are_known_states():
    """转移表每条出边都指向一个「已知状态」（State 成员，且目标有自己的行）。

    驱动循环用 transition(state, nxt) 强制合法转移；handler 返回非法状态会在运行时
    ValueError。本测试只做转移表自身的闭包性静态检查（目标都存在）；handler 返回的
    合法性由 test_agentic.py 里的状态序列测试（真实驱动一遍）兜底。
    """
    for frm, targets in agentic.TRANSITIONS.items():
        for to in targets:
            assert isinstance(to, State)
            assert to in agentic.TRANSITIONS  # 目标状态也存在（终态也有行）


# ---- can_transition / transition 行为 ----

def test_can_transition():
    assert agentic.can_transition(State.INTERPRET, State.CMD) is True
    assert agentic.can_transition(State.INTERPRET, State.ASK) is True
    assert agentic.can_transition(State.CMD, State.ANSWER) is True
    assert agentic.can_transition(State.ANSWER, State.CMD) is False   # 终态无出边
    assert agentic.can_transition(State.INTERPRET, State.INTERPRET) is False  # 无自环


def test_transition_returns_target_on_legal():
    assert agentic.transition(State.INTERPRET, State.CMD) is State.CMD


def test_transition_raises_on_illegal():
    with pytest.raises(ValueError):
        agentic.transition(State.ANSWER, State.CMD)


def test_state_str_is_value():
    """(str, Enum) 对齐 3.11 StrEnum：str(State.X) == 值，方便日志/报错可读。"""
    assert str(State.INTERPRET) == "interpret"
    assert State.INTERPRET == "interpret"        # 也是 str 子类，可直接 == 比较
