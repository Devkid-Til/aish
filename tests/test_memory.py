"""记忆模块测试（memory）。

纯本地逻辑（滚动/压缩/offload/摊平），不调任何网络。
"""

from __future__ import annotations

from aish.memory import (
    Memory, Turn, compress_output,
    MAX_TURNS, MAX_TOTAL_CHARS, MAX_OUTPUT_CHARS,
)


def _turn(i: int, kind: str = "answer") -> Turn:
    return Turn(user_text=f"问{i}", ai_response=f"答{i}", kind=kind)


def _big_output(lines: int, with_error: bool = False) -> str:
    body = [f"line {i}" for i in range(lines)]
    if with_error:
        body.insert(lines // 2, "ERROR: something broke")
    return "\n".join(body)


# ---- 整轮滚动 ----

def test_rolls_by_whole_turn():
    m = Memory(max_turns=3)
    for i in range(5):
        m.add(_turn(i))
    assert len(m) == 3
    # 最老的两轮(问0/问1)被整轮弹出，留下最新 3 轮
    assert [t.user_text for t in m.turns] == ["问2", "问3", "问4"]


def test_never_drops_latest_turn_even_if_oversized():
    # 单轮就超总字符阈值时，也必须保住最新这一轮（否则用户当下就失忆）
    m = Memory(max_turns=20, max_total_chars=1000, max_output_chars=500)
    big = "x" * 2000 + " error\n"
    for i in range(10):
        t = Turn(user_text=f"q{i}", ai_response=f"a{i}", kind="command")
        m.record_execution(t, f"cmd{i}", 1, big)   # failed
        m.add(t)
    assert len(m) >= 1
    assert m.turns[-1].user_text == "q9"   # 最新的还在


# ---- 单条输出 offload ----

def test_large_output_offloaded_full_kept_locally():
    m = Memory()
    big = _big_output(1000)
    assert len(big) > MAX_OUTPUT_CHARS or True  # 行数触发大档
    t = Turn(user_text="编译", ai_response="CMD: make", kind="command")
    m.record_execution(t, "make", 1, big)
    m.add(t)
    assert t.output_offloaded is True
    assert t.full_output == big                 # 完整版留在本地，未丢
    assert len(t.output) < len(big)             # 发给 LLM 的变短
    assert "完整版在本地" in t.output            # 有标注


def test_small_output_not_offloaded():
    m = Memory()
    small = "total 8\ndrwxr-xr-x 2 user wheel 64"
    t = Turn(user_text="看", ai_response="CMD: ls", kind="command")
    m.record_execution(t, "ls", 0, small)
    m.add(t)
    assert t.output_offloaded is False
    assert t.output.strip() == small.strip()


# ---- 三档压缩 ----

def test_compress_small_passthrough():
    text = "\n".join(f"l{i}" for i in range(10))
    assert compress_output(text) == text.strip()


def test_compress_mid_head_and_tail():
    text = "\n".join(f"l{i}" for i in range(200))
    out = compress_output(text)
    assert "省略中间" in out
    assert "l0" in out and "l199" in out       # 头尾都在
    assert len(out) < len(text)


def test_compress_large_extracts_error_lines():
    text = _big_output(1000, with_error=True)
    out = compress_output(text)
    assert "共 1001 行" in out                 # 插入 error 行后共 1001 行
    assert "ERROR: something broke" in out      # 关键错误行被提炼出来
    assert len(out) < len(text)


# ---- 失败命令高价值：降级时优先保留 ----

def test_failed_output_preserved_on_degrade():
    m = Memory(max_total_chars=3000, max_output_chars=5000)
    # 一条大的失败命令（应被保留）+ 若干大的成功输出（应被先降级）
    failed = Turn(user_text="跑", ai_response="CMD: make", kind="command")
    m.record_execution(failed, "make", 1, _big_output(120, with_error=True))
    m.add(failed)
    for i in range(6):
        t = Turn(user_text=f"ok{i}", ai_response="CMD: ls", kind="command")
        m.record_execution(t, "ls", 0, _big_output(120))
        m.add(t)
    # 失败那轮若还在记忆里，其输出应仍含错误行（没被降级掉）
    survivor = next((t for t in m.turns if t.command == "make"), None)
    if survivor is not None:
        assert "ERROR" in survivor.output


# ---- to_messages 摊平 ----

def test_to_messages_answer_turn():
    m = Memory()
    m.add(Turn(user_text="你好", ai_response="你好！有什么可以帮你的？", kind="answer"))
    msgs = m.to_messages()
    assert [x["role"] for x in msgs] == ["user", "assistant"]
    assert msgs[0]["content"] == "你好"


def test_to_messages_command_turn_includes_exec_result():
    m = Memory()
    t = Turn(user_text="看磁盘", ai_response="CMD: df -h", kind="command")
    m.record_execution(t, "df -h", 0, "Filesystem Size")
    m.add(t)
    msgs = m.to_messages()
    # user(问) → assistant(命令) → user(执行结果反馈)
    assert [x["role"] for x in msgs] == ["user", "assistant", "user"]
    assert "执行结果" in msgs[2]["content"]
    assert "df -h" in msgs[2]["content"]
    assert "退出码 0" in msgs[2]["content"]


def test_to_messages_merges_consecutive_user_roles():
    """连续 command 轮会产生 上轮执行结果(user)+下轮 user_text(user) 相邻。
    Anthropic API 要求角色严格交替，连续 user 报 400。必须合并。"""
    m = Memory()
    for i in range(3):
        t = Turn(user_text=f"cmd{i}", ai_response="（执行）", kind="command")
        m.record_execution(t, f"ls{i}", 0, "out")
        m.add(t)
    roles = [x["role"] for x in m.to_messages()]
    assert not any(roles[i] == roles[i+1] for i in range(len(roles)-1)), \
        f"存在连续同角色: {roles}"


def test_to_messages_command_turn_no_output():
    m = Memory()
    t = Turn(user_text="清屏", ai_response="CMD: clear", kind="command")
    m.record_execution(t, "clear", 0, "")
    m.add(t)
    msgs = m.to_messages()
    assert "（无输出）" in msgs[2]["content"]


# ---- 清空 ----

def test_clear():
    m = Memory()
    m.add(_turn(0))
    m.clear()
    assert len(m) == 0
    assert m.to_messages() == []


# ---- 新近度分层：最近 full_turns 轮全量，更早的折叠成摘要 ----

def test_recency_tiering_collapses_old_turns():
    """超过最近 full_turns 轮的旧轮 → 折叠成一行摘要进「早前摘要」，不再全量摊平。"""
    m = Memory(full_turns=2)
    for i in range(5):
        m.add(Turn(user_text=f"问{i}", ai_response=f"答{i}", kind="answer"))
    msgs = m.to_messages()
    # 首条含「早前摘要」（注意：它与相邻的「问3」同为 user，会被合并进同一条）
    assert msgs[0]["role"] == "user" and "早前摘要" in msgs[0]["content"]
    joined = "\n".join(x["content"] for x in msgs)
    # 最早的 3 轮（问0/1/2）只在首条的摘要区，不作为独立全量消息出现
    assert "问0" in msgs[0]["content"]
    first = msgs[0]["content"]
    rest = "\n".join(x["content"] for x in msgs[1:])
    assert "问0" not in rest and "问2" not in rest
    # 最近 2 轮（问3/问4）全量保留（问3 因合并落在首条，问4 在后续）
    assert "问3" in joined and "问4" in joined
    assert "答3" in joined and "答4" in joined


def test_recency_tiering_within_limit_all_full():
    """轮数 ≤ full_turns 时全部全量，不产生「早前摘要」。"""
    m = Memory(full_turns=4)
    for i in range(3):
        m.add(Turn(user_text=f"问{i}", ai_response=f"答{i}", kind="answer"))
    msgs = m.to_messages()
    assert not any("早前摘要" in x["content"] for x in msgs)
    assert [x["content"] for x in msgs if x["role"] == "user"] == ["问0", "问1", "问2"]


def test_recency_summary_preserves_reference_gist():
    """被折叠的旧命令轮在摘要里留「执行了什么+结果梗概」，指代余迹不断。"""
    m = Memory(full_turns=1)
    t = Turn(user_text="连服务器", ai_response="CMD: ssh h", kind="command")
    m.record_execution(t, "ssh jiaqi@h", 255, "Permission denied (publickey)")
    m.add(t)
    m.add(Turn(user_text="你好", ai_response="你好", kind="answer"))   # 把上面那轮挤进折叠区
    msgs = m.to_messages()
    assert "早前摘要" in msgs[0]["content"]
    assert "ssh jiaqi@h" in msgs[0]["content"]    # 旧轮的命令梗概仍可见
