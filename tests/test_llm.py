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
