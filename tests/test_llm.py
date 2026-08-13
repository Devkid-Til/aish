"""LLM 输出清理测试（llm._clean_command）。

纯字符串处理，不调任何网络。
"""

from __future__ import annotations

from aish.llm import _clean_command


def test_plain_command_passthrough():
    assert _clean_command("df -h") == "df -h"


def test_strip_markdown_code_block():
    assert _clean_command("```bash\ndf -h\n```") == "df -h"
    assert _clean_command("```\ndf -h\n```") == "df -h"


def test_strip_backticks():
    assert _clean_command("`df -h`") == "df -h"


def test_take_first_line_only():
    # 模型多输出时只取第一行
    assert _clean_command("df -h\ndu -sh *") == "df -h"


def test_strip_whitespace():
    assert _clean_command("   df -h   ") == "df -h"


def test_empty():
    assert _clean_command("") == ""


# ---- parse_diagnosis：拆分「原因 / 修复」----

def test_parse_diagnosis_reason_and_fix():
    from aish.llm import parse_diagnosis
    reason, fix = parse_diagnosis("原因：路径不存在。\n修复：ls /")
    assert reason == "原因：路径不存在。"
    assert fix == "ls /"


def test_parse_diagnosis_reason_only():
    from aish.llm import parse_diagnosis
    reason, fix = parse_diagnosis("原因：权限不足。")
    assert reason == "原因：权限不足。"
    assert fix == ""


def test_parse_diagnosis_fix_strips_backticks():
    from aish.llm import parse_diagnosis
    _, fix = parse_diagnosis("原因：x\n修复：`sudo chmod 755 f`")
    assert fix == "sudo chmod 755 f"


def test_parse_diagnosis_empty():
    from aish.llm import parse_diagnosis
    reason, fix = parse_diagnosis("")
    assert reason == ""
    assert fix == ""


# ---- parse_interpretation：意图分流（命令 vs 回答）----

def test_interpret_command_prefix():
    from aish.llm import parse_interpretation
    r = parse_interpretation("CMD: df -h")
    assert r.is_command and r.text == "df -h"


def test_interpret_answer_prefix():
    from aish.llm import parse_interpretation
    r = parse_interpretation("ANSWER: 你好！有什么可以帮你的？")
    assert not r.is_command and "你好" in r.text


def test_interpret_lowercase_prefix():
    from aish.llm import parse_interpretation
    r = parse_interpretation("cmd: ls -la")
    assert r.is_command and r.text == "ls -la"


def test_interpret_command_strips_code_block():
    from aish.llm import parse_interpretation
    r = parse_interpretation("CMD: ```bash\ndf -h\n```")
    assert r.is_command and r.text == "df -h"


def test_interpret_fallback_command_without_prefix():
    import shutil
    import pytest
    if shutil.which("df") is None:
        pytest.skip("无 df")
    from aish.llm import parse_interpretation
    r = parse_interpretation("df -h")   # 无前缀但首词是命令
    assert r.is_command and r.text == "df -h"


def test_interpret_fallback_answer_without_prefix():
    from aish.llm import parse_interpretation
    r = parse_interpretation("你好呀，今天天气怎么样")  # 无前缀且非命令
    assert not r.is_command


# ---- LOOK 前缀（agentic loop 的「看一眼」）----

def test_interpret_look_prefix():
    from aish.llm import parse_interpretation
    r = parse_interpretation("LOOK: ls -la")
    assert r.kind == "look" and r.is_look and not r.is_command
    assert r.text == "ls -la"


def test_interpret_look_strips_code_block():
    from aish.llm import parse_interpretation
    r = parse_interpretation("LOOK: ```bash\ngit status\n```")
    assert r.is_look and r.text == "git status"


def test_interpret_look_case_insensitive():
    from aish.llm import parse_interpretation
    r = parse_interpretation("look: pwd")
    assert r.is_look and r.text == "pwd"


# ---- ASK 前缀（agentic loop 的「澄清问用户」）----

def test_interpret_ask_prefix():
    from aish.llm import parse_interpretation
    r = parse_interpretation("ASK: 要 scp 哪个文件？目标主机是哪台？")
    assert r.kind == "ask"
    assert r.text == "要 scp 哪个文件？目标主机是哪台？"


def test_interpret_ask_case_insensitive():
    from aish.llm import parse_interpretation
    r = parse_interpretation("ask: 你指哪个？")
    assert r.kind == "ask" and r.text == "你指哪个？"


def test_interpret_ask_after_explanation():
    """解释在前、ASK 在后：逐行扫到 ASK（与 LOOK/CMD 同样容错）。"""
    from aish.llm import parse_interpretation
    r = parse_interpretation("让我想想……\nASK: 是哪个文件？")
    assert r.kind == "ask" and r.text == "是哪个文件？"


# ---- 解释在前、动作在后（模型不守「开头即前缀」格式）----

def test_interpret_explanation_then_look():
    """模型先一句解释、换行再给 LOOK: —— 应识别出 LOOK 而非整段当 answer。"""
    from aish.llm import parse_interpretation
    r = parse_interpretation("好问题！让我先看看配置。\nLOOK: cat ~/.config/aish/config.json")
    assert r.is_look
    assert r.text == "cat ~/.config/aish/config.json"


def test_interpret_explanation_then_cmd():
    """解释在前、CMD 在后 → 识别为 command。"""
    from aish.llm import parse_interpretation
    r = parse_interpretation("我来帮你清理。\nCMD: rm -f *.log")
    assert r.is_command and r.text == "rm -f *.log"


def test_interpret_multiline_answer_not_split():
    """ANSWER 只认开头：解释里恰好提到 LOOK:/CMD: 字样的纯回答，不应被误拆。"""
    from aish.llm import parse_interpretation
    r = parse_interpretation("你可以用 LOOK: 来查看，用 CMD: 来执行命令。")
    assert r.kind == "answer"


def test_interpret_explanation_then_empty_action_falls_through():
    """动作行是空命令（LOOK: 后没内容）→ 跳过该行，落到兜底。"""
    from aish.llm import parse_interpretation
    r = parse_interpretation("我想想。\nLOOK:")
    # 空 LOOK 行被跳过；整段非命令 → answer
    assert r.kind == "answer"
