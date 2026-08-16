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
    """超阈值：静默折叠为一行摘要（首行 + 「/o 查看」），不打断、不要回车、不全显。"""
    _tty(monkeypatch, True)
    big = "\n".join(f"row{i}" for i in range(50))
    R.render_output(big, command="mycmd", code=0)
    out = capsys.readouterr().out
    assert "row0" in out          # 首行摘要
    assert "/o 查看" in out        # 提示随时回看
    assert "row49" not in out     # 未全显


def test_output_expand_via_slash_o(monkeypatch, capsys):
    """/o（show_last_output）委托平台层 show_paged 回看全文。"""
    _tty(monkeypatch, True)
    big = "\n".join(f"row{i}" for i in range(50))
    R.record_last("mycmd", big)
    shown = []
    import aish.platform as P
    monkeypatch.setattr(P, "show_paged", lambda text: shown.append(text))
    R.show_last_output()
    assert shown and "row49" in shown[0] and "mycmd" in shown[0]


def test_show_last_output_empty(monkeypatch, capsys):
    """还没有任何输出时 /o：友好提示，不炸。"""
    _tty(monkeypatch, True)
    R.record_last("", "")          # 清空暂存
    R.show_last_output()
    assert "还没有可回看的命令输出" in capsys.readouterr().out


def test_output_non_tty_passthrough(monkeypatch, capsys):
    """非 TTY：超长也原样输出（分页交互在无终端时无意义，保下游可读）。"""
    _tty(monkeypatch, False)
    big = "\n".join(f"row{i}" for i in range(50))
    R.render_output(big, command="c", code=0)
    out = capsys.readouterr().out
    assert "row49" in out and "/o 查看" not in out


# ---- 平台层分页器（POSIX 实现，/o 委托给它）----

def test_posix_pager_uses_rich(monkeypatch):
    """POSIX show_paged 走 rich Console.pager（q 退出回原位）。"""
    from aish.platform.posix import pager as pp
    shown = []

    class _FakePager:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _FakeConsole:
        def pager(self, styles=True):
            return _FakePager()

        def print(self, t):
            shown.append(t)

    monkeypatch.setattr(pp, "_get_console", lambda: _FakeConsole())
    pp.show_paged("hello world")
    assert shown == ["hello world"]


def test_posix_pager_falls_back(monkeypatch, capsys):
    """分页器不可用（rich 抛异常）时兜底原样打印，不吞内容。"""
    from aish.platform.posix import pager as pp
    monkeypatch.setattr(pp, "_get_console",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    pp.show_paged("plain")
    assert "plain" in capsys.readouterr().out
