"""render 模块测试：Markdown 渲染与命令输出折叠。

不依赖真实 TTY——用 monkeypatch 控制 isatty，验证：
  - 非 TTY 原样输出（不注入 ANSI，下游可读）
  - TTY 走 rich（不验证具体样式，只验证不炸、有输出、渲染失败有兜底）
  - 折叠：超阈值出摘要、按 ? 进分页器；短输出原样
"""

from __future__ import annotations

import aish.render as R


def _tty(monkeypatch, is_tty: bool):
    monkeypatch.setattr("sys.stdout.isatty", lambda: is_tty)


# ---- Markdown ----

def test_markdown_non_tty_passthrough(monkeypatch, capsys):
    """非 TTY（管道/重定向）：原样输出，不加 ANSI 样式。"""
    _tty(monkeypatch, False)
    R.render_markdown("# 标题\n**粗体**")
    out = capsys.readouterr().out
    assert "标题" in out and "**粗体**" in out   # 原样，未渲染
    assert "\033[" not in out                    # 无 ANSI


def test_markdown_tty_uses_rich(monkeypatch, capsys):
    """TTY：走 rich 渲染（有输出、不炸）。"""
    _tty(monkeypatch, True)
    R.render_markdown("# 标题\n正文 **加粗** 和 `代码`")
    out = capsys.readouterr().out
    assert "标题" in out and "正文" in out


def test_markdown_render_failure_falls_back(monkeypatch, capsys):
    """rich 渲染抛异常时兜底原样打印——绝不让渲染问题吞掉回答。"""
    _tty(monkeypatch, True)
    monkeypatch.setattr(R, "_get_console",
                        lambda: (_ for _ in ()).throw(RuntimeError("rich 炸了")))
    R.render_markdown("纯文本回答")
    assert "纯文本回答" in capsys.readouterr().out


def test_markdown_empty(monkeypatch, capsys):
    R.render_markdown("")
    assert capsys.readouterr().out == ""


# ---- 输出折叠 ----

def test_output_short_prints_full(monkeypatch, capsys):
    """短输出（≤阈值）：原样全显，不折叠。"""
    _tty(monkeypatch, True)
    R.render_output("line1\nline2\nline3")
    out = capsys.readouterr().out
    assert "line1" in out and "line3" in out
    assert "查看全文" not in out


def test_output_long_collapses_to_summary(monkeypatch, capsys):
    """超阈值：折叠为首行摘要 + 提示，回车跳过不进分页器。"""
    _tty(monkeypatch, True)
    # stub _ask：打印提示串（真实 input() 会显示 prompt）再返回回车跳过
    monkeypatch.setattr(R, "_ask", lambda p: print(p, end="") or "")
    big = "\n".join(f"row{i}" for i in range(50))
    R.render_output(big)
    out = capsys.readouterr().out
    assert "row0" in out          # 首行摘要
    assert "查看全文" in out
    assert "row49" not in out     # 未全显


def test_output_expand_on_question_mark(monkeypatch, capsys):
    """按 ? 进分页器查看全文（分页器本体被 stub 掉，只验证走了展开路径）。"""
    _tty(monkeypatch, True)
    monkeypatch.setattr(R, "_ask", lambda p: "?")
    shown = []
    class _FakePager:
        def __enter__(self): return self
        def __exit__(self, *a): return False
    class _FakeConsole:
        def pager(self, styles=True): return _FakePager()
        def print(self, t): shown.append(t)
    monkeypatch.setattr(R, "_get_console", lambda: _FakeConsole())
    big = "\n".join(f"row{i}" for i in range(50))
    R.render_output(big)
    assert shown and "row49" in shown[0]   # 全文进了分页器


def test_output_fullwidth_question_mark(monkeypatch, capsys):
    """全角 ？ 也应触发展开（中文输入法兼容）。"""
    _tty(monkeypatch, True)
    monkeypatch.setattr(R, "_ask", lambda p: "？")
    shown = []
    class _FakePager:
        def __enter__(self): return self
        def __exit__(self, *a): return False
    class _FakeConsole:
        def pager(self, styles=True): return _FakePager()
        def print(self, t): shown.append(t)
    monkeypatch.setattr(R, "_get_console", lambda: _FakeConsole())
    R.render_output("\n".join(f"r{i}" for i in range(30)))
    assert shown


def test_output_non_tty_passthrough(monkeypatch, capsys):
    """非 TTY：超长也原样输出（分页交互在无终端时无意义，保下游可读）。"""
    _tty(monkeypatch, False)
    big = "\n".join(f"row{i}" for i in range(50))
    R.render_output(big)
    out = capsys.readouterr().out
    assert "row49" in out and "查看全文" not in out
