"""Windows 分页器：prompt_toolkit 全屏分页（q 退出回原位，↑↓/PgUp/PgDn 滚动）。

POSIX 用 rich 的 $PAGER/less；Windows 无 less、more.com 与 prompt_toolkit 抢控制台，
故用 prompt_toolkit 自带的 Application 做一个轻量全屏分页器——与 REPL 同一套渲染栈，
q/Esc/Ctrl+C 退出后干净回到原处（full_screen 走备用屏缓冲区，退出即还原）。
"""

from __future__ import annotations

import re

# 剥掉 CSI 转义序列（颜色/粗体/光标等）。/o 的正文已是纯文本，仅 header 带粗体颜色码，
# 交给 Buffer 前剥净，避免把 \x1b[1m 当字面字符显示。
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def show_paged(text: str) -> None:
    """全屏分页展示一段文本。

    q / Esc / Ctrl+C 退出；↑↓/PgUp/PgDn/Home/End 滚动（Buffer 自带导航）；
    g 回顶、G 到底（less 习惯）。退出后终端还原到调用前（REPL 提示符）。
    """
    from prompt_toolkit import Application
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.document import Document
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import HSplit, Window
    from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl

    buf = Buffer(
        document=Document(text=_strip_ansi(text), cursor_position=0),
        read_only=True,
    )

    kb = KeyBindings()

    @kb.add("q")
    @kb.add("escape")
    @kb.add("c-c")
    def _(event):
        event.app.exit()

    @kb.add("g")
    def _(event):
        buf.cursor_position = 0

    @kb.add("G")
    def _(event):
        buf.cursor_position = len(buf.text)

    body = Window(
        content=BufferControl(buffer=buf, focusable=True),
        wrap_lines=True,
    )
    hint = Window(
        content=FormattedTextControl("  q/Esc 退出 · ↑↓/PgUp/PgDn 滚动 · g 顶 / G 底"),
        height=1,
        style="reverse",
    )

    app = Application(
        layout=Layout(HSplit([body, hint])),
        key_bindings=kb,
        full_screen=True,
    )
    app.run()
