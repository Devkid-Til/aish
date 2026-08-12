"""记忆落点助手：把「记一轮」收敛成几个语义化动词，供各处一行复用。

为什么单独成模块：记忆写入不该是 handle_input 这个具体编排器的私有逻辑——
诊断、未来的确认流、任何产生「用户↔AI↔执行」闭环的地方都要记。若没有这层，
别处只能复制粘贴「构 Turn + 格式化 looks + record_execution + add」这套细节，
既啰嗦又容易漏（比如忘了带 looks 就重现跨轮指代断裂）。

上层只表达「发生了什么」：
  record_answer         AI 给了自然语言回答（可附带本轮探查 looks）
  record_command        AI 生成并执行了一条命令（可附带此前探查 looks）
  record_user_command   用户自己敲的命令直通执行（带命令实体供指代）
  record_not_installed  命令未安装 + 安装引导结果（并入 assistant 回应）

细节（Turn 构造、looks 摘要截断、offload、角色交替）全部封装在本模块。
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from .memory import Memory, Turn

# 单条探查/摘要的字符上限：防止一条大输出把记忆/账单撑爆（LOOK 输出可很大）。
LOOK_SUMMARY_MAX = 800


def _format_looks(looked: Optional[List[Tuple[str, str]]]) -> List[str]:
    """把 [(cmd, out), ...] 格式化成落记忆的摘要行，单条截断封顶。"""
    return [
        f"[查看] `{cmd}` → {(out.strip() or '（无输出）')[:LOOK_SUMMARY_MAX]}"
        for cmd, out in (looked or [])
    ]


def record_answer(memory: Optional[Memory], user_text: str, ai_response: str,
                  looked: Optional[List[Tuple[str, str]]] = None) -> None:
    """记一轮「AI 回答」。looked 是本轮 AI 自主探查（LOOK）的结果——
    纯探查轮（只看不操作）查到的路径/状态必须随轮落记忆，否则下一轮指代断裂。
    打上时间戳（时间维度），让 AI 对「刚才/之前」等时间指代有据可依。"""
    if memory is None:
        return
    t = Turn(user_text=user_text, ai_response=ai_response,
             kind="answer", looks=_format_looks(looked))
    t.timestamp = _now()
    memory.add(t)


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def record_command(memory: Optional[Memory], user_text: str, command: str,
                   exit_code: int, output: str,
                   looked: Optional[List[Tuple[str, str]]] = None) -> None:
    """记一轮「AI 生成并执行命令」的完整闭环（命令 + 退出码 + 输出 + 此前探查）。"""
    if memory is None:
        return
    t = Turn(user_text=user_text, ai_response=f"CMD: {command}", kind="command",
             looks=_format_looks(looked))
    memory.record_execution(t, command, exit_code, output)
    memory.add(t)


def record_user_command(memory: Optional[Memory], user_text: str,
                        exit_code: int, output: str,
                        fullscreen: bool = False) -> None:
    """记一轮「用户自己敲的命令直通执行」。

    ai_response 带上命令实体：保证 user/assistant 角色交替的同时，让 assistant 环节
    出现该命令实体，供后续「这个/刚才那条」指代回它。
    措辞明确标成「用户直接执行」而非 AI 的回应——直通时 AI 根本没参与，若写成
    「执行了命令 X」这种 AI 第一人称，会让后续 AI 误以为是自己建议的、并据此对
    模糊指代（? / 这个）自由发挥（污染根源）。
    fullscreen=True 表示全屏/交互直通执行——输出画在终端上无文本可捕获，
    to_messages 据此说「全屏交互执行」而非误导性的「无输出」。
    """
    if memory is None:
        return
    t = Turn(user_text=user_text,
             ai_response=f"（用户直接执行了 `{user_text}`，未经 AI）",
             kind="command", fullscreen=fullscreen)
    memory.record_execution(t, user_text, exit_code, output)
    memory.add(t)


def record_not_installed(memory: Optional[Memory], user_text: str,
                         cmd_name: str, note: str) -> None:
    """记一轮「命令未安装 + 安装引导结果」。

    引导结果直接并进 assistant 回应：answer 轮的 output 不会被 to_messages 渲染
    （只有 command 轮渲染执行结果），所以放进 ai_response 才能让 AI 看到。
    """
    if memory is None:
        return
    resp = f"命令 `{cmd_name}` 未安装。"
    if note:
        resp += f"\n{note}"
    t = Turn(user_text=user_text, ai_response=resp, kind="answer")
    t.timestamp = _now()
    memory.add(t)
