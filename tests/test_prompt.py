"""prompt 模块测试：动态提示符构建 + ANSI 剥离。

pty 执行（run_captured_tty）依赖真实伪终端与 fork，单测不易驱动；
其「带颜色」由 pty 冒烟验证，这里覆盖可纯函数化的部分。
"""

from __future__ import annotations

import aish.prompt as P


# ---- _strip_ansi ----

def test_strip_ansi_removes_color_codes():
    assert P._strip_ansi("\x1b[31m红\x1b[0m字") == "红字"
    assert P._strip_ansi("纯文本") == "纯文本"
    assert P._strip_ansi("") == ""


def test_strip_ansi_handles_git_empty_param_and_private():
    """git 常用 \\x1b[m（空参数）与 \\x1b[?1h（私有）也要剥干净——
    回归：旧正则漏这两种，返回值残留 ANSI 污染记忆。"""
    raw = "\x1b[33m6c350ed\x1b[m \x1b[1;32mmain\x1b[m 提交"
    assert P._strip_ansi(raw) == "6c350ed main 提交"
    assert "\x1b" not in P._strip_ansi("\x1b[?1h\x1b=\r\x1b[33mx\x1b[m")


# ---- _normalize_newlines ----

def test_normalize_newlines_crlf_and_bare_cr():
    """CRLF → LF（不产生双换行）；裸 \r（进度条原地重绘）→ \n。"""
    assert P._normalize_newlines("a\r\nb") == "a\nb"
    assert P._normalize_newlines("1%\r2%\r3%") == "1%\n2%\n3%"
    assert P._normalize_newlines("\r  - \r  \\ \r") == "\n  - \n  \\ \n"
    assert P._normalize_newlines("a\nb") == "a\nb"      # 纯 \n 不变


# ---- build_prompt ----

def test_build_prompt_contains_dir_and_symbol(monkeypatch):
    """提示符含当前目录末段与 ❯；非 git 目录无分支段。"""
    monkeypatch.setattr(P, "prompt_context",
                        lambda: {"dir": "aish", "branch": "", "dirty": False})
    p = P.build_prompt()
    assert "aish" in p and "❯" in p
    assert "(" not in p                      # 无分支段


def test_build_prompt_shows_branch_and_dirty(monkeypatch):
    """git 仓库：提示符带 (分支)；有改动时带 ✗ 脏标。"""
    monkeypatch.setattr(P, "prompt_context",
                        lambda: {"dir": "aish", "branch": "main", "dirty": True})
    p = P.build_prompt()
    assert "(main)" in p and "✗" in p

    monkeypatch.setattr(P, "prompt_context",
                        lambda: {"dir": "aish", "branch": "main", "dirty": False})
    p2 = P.build_prompt()
    assert "(main)" in p2 and "✗" not in p2   # 干净无脏标


def test_prompt_context_returns_shape(tmp_path, monkeypatch):
    """prompt_context 返回 {dir, branch, dirty}；非 git 目录 branch 为空。"""
    from aish.context import prompt_context
    monkeypatch.chdir(tmp_path)
    ctx = prompt_context()
    assert set(ctx) == {"dir", "branch", "dirty"}
    assert ctx["dir"] == tmp_path.name
    assert ctx["branch"] == "" and ctx["dirty"] is False


def test_build_prompt_contains_ansi_colors(monkeypatch):
    """提示符含 ANSI 颜色码（user@host 绿、目录蓝、❯ 粗体）。

    prompt_toolkit 自算显示宽度，无需 readline 那套 \x01\x02 不可见标记——
    提示符直接返回带 ANSI 的裸字符串，由 input 模块用 ANSI() 包装渲染。
    """
    monkeypatch.setattr(P, "prompt_context",
                        lambda: {"dir": "aish", "branch": "main", "dirty": False})
    p = P.build_prompt()
    assert "\x1b[" in p                       # 有 ANSI 颜色码
    assert "aish" in p and "main" in p and "❯" in p
    # 剥掉 ANSI 后是干净的纯文本提示符
    assert P._strip_ansi(p).endswith("❯ ")
