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
