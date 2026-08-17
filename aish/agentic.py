#!/usr/bin/env python3
"""agentic loop 的显式状态机定义（纯逻辑，无 I/O / 无 LLM / 无 shell）。

从 neuro-core 借两个模式（不引依赖）：
  - 显式 State 枚举 + 转移表（对应 neuro_core.state_machine 的 can_transition/transition）；
  - 终态分类：ANSWER = 正常/收尾产出回答，CANCEL = 用户取消/后端失败——
    对应 neuro-core「业务失败(failed) 与 基础设施失败(error) 绝不能混」的原则。

场景（interpret / 执行 / 确认 等）留在 aish.agent：真正的函数调用必须走 agent.py
的模块级名字（测试用 monkeypatch.setattr(agent_mod, "interpret"/"confirm"/…）打桩，
搬进本模块用 `from .llm import interpret` 捕获引用会破坏打桩）。本模块只提供
State / TERMINAL / TRANSITIONS / can_transition / transition 这些纯状态机零件。
"""

from __future__ import annotations

from enum import Enum


class State(str, Enum):
    """agentic loop 状态。用 (str, Enum) 而非 3.11 的 StrEnum——aish 面向 >=3.9。"""
    INTERPRET = "interpret"   # 调 LLM，拿 result.kind
    ASK = "ask"               # AI 澄清：问用户，喂回
    LOOK = "look"             # 只读探查决策：执行 / 降级 CMD / 强制收尾
    CMD = "cmd"               # 形状校验 / 刹车 / 风险 / 确认 / 执行
    WRAPUP = "wrapup"         # 强制收尾：带已有信息再 interpret 一次
    ANSWER = "answer"         # 终态：已渲染回答并落记忆
    CANCEL = "cancel"         # 终态：中断/取消/后端失败

    def __str__(self) -> str:
        return self.value        # 对齐 StrEnum：str(State.X) == State.X.value


TERMINAL = frozenset({State.ANSWER, State.CANCEL})

# 合法转移表（审计 + 单测用；实际转移由 handler 计算后经 transition() 校验）。
# 每个 handler 返回的下一状态都必须落在对应行的集合里，否则运行时 transition() 炸出
# 非法转移——把「300 行里漏写一个 continue」从隐式 bug 变成显式错误。
TRANSITIONS: dict[State, frozenset[State]] = {
    State.INTERPRET: frozenset({State.ASK, State.LOOK, State.CMD, State.WRAPUP,
                                State.ANSWER, State.CANCEL}),
    State.ASK: frozenset({State.INTERPRET, State.CANCEL}),
    State.LOOK: frozenset({State.INTERPRET, State.CMD, State.WRAPUP, State.CANCEL}),
    State.CMD: frozenset({State.INTERPRET, State.ANSWER, State.CANCEL}),
    State.WRAPUP: frozenset({State.ANSWER, State.CANCEL}),
    State.ANSWER: frozenset(),
    State.CANCEL: frozenset(),
}


def can_transition(from_state: State, to_state: State) -> bool:
    """判断 from → to 是否合法转移。"""
    return to_state in TRANSITIONS.get(from_state, frozenset())


def transition(from_state: State, to_state: State) -> State:
    """执行转移，非法抛 ValueError。"""
    if not can_transition(from_state, to_state):
        raise ValueError(f"非法状态转移: {from_state} -> {to_state}")
    return to_state
