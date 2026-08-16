"""全屏程序渲染器：把全屏命令渲染进 pyte 内存屏，不直泼真终端。

为什么有这个模块：全屏程序（vim/top/less/ssh）接管整个终端——发光标定位、清屏、
部分重绘、进出 alt-screen。原来的实现把 pty 字节原样 `os.write(1)` 泼到真终端，
程序的光标、aish 自己的 prompt_toolkit 提示符、alt-screen 生命周期三者互相不知情，
于是残屏、光标错位、退出后提示符花掉，只能靠 `_terminal_safety_net` 事后擦屁股。

本模块改走「内存屏唯一真相源」路线（pi-interactive-shell 的做法）：
  - 全屏命令的字节喂给 pyte 的 Screen（一块 cols×lines 的内存字符网格），
    光标定位/清屏/滚动/颜色全由 pyte 在内存里维护——Screen 永远知道光标在哪。
  - aish 把这块内存屏**差量渲染**到真终端：只重写脏行，最后把真终端光标 CUP 到
    Screen 的光标坐标。aish 是全屏期间唯一向真终端写东西的人，光标永远精确。
  - 退出全屏由 aish 主动发「离开 alt-screen + 显示光标」，不再依赖程序自觉——
    `_terminal_safety_net` 从救命稻草降级为保险丝。

只承载全屏通路。行式命令（ls/git，占绝大多数）仍走 shell_backend 的流式直写，
不进这里——保住行式输出的丝滑与简单。

依赖方向：fullscreen → pyte（屏幕仿真）。不依赖 aish 其它模块，可独立测试。
"""

from __future__ import annotations

import os
from typing import List, Optional

# 动态编码写 stdout（Windows 用 WriteConsoleW，自动适配 GBK/UTF-8）。
from .ui import write_stdout

# pyte 把 256 色/真彩色统一归一化成小写 hex 字符串（如 "ff8700"、"0a141e"），
# 命名色给的是颜色名（"red"、"brightgreen"），默认色是 "default"。
# 命名色 → ANSI 前景色号（30-37 普通 / 90-97 亮色）。
_FG_NAMED = {
    "black": 30, "red": 31, "green": 32, "yellow": 33,
    "blue": 34, "magenta": 35, "cyan": 36, "white": 37,
    "brightblack": 90, "brightred": 91, "brightgreen": 92, "brightyellow": 93,
    "brightblue": 94, "brightmagenta": 95, "brightcyan": 96, "brightwhite": 97,
}


def _fg_seq(color: str) -> str:
    """pyte 前景色 → SGR 片段。default → 39；命名色 → 30-37/90-97；hex → 38;2;r;g;b。"""
    if not color or color == "default":
        return "39"
    c = color.lower()
    if c in _FG_NAMED:
        return str(_FG_NAMED[c])
    # hex（256 色与真彩色都被 pyte 归一化成 6 位 hex）→ 真彩色 SGR
    if len(c) == 6:
        try:
            r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
            return f"38;2;{r};{g};{b}"
        except ValueError:
            return "39"
    return "39"


def _bg_seq(color: str) -> str:
    """pyte 背景色 → SGR 片段（在前景基础上 +10，真彩色用 48）。"""
    fg = _fg_seq(color)
    if fg == "39":
        return "49"
    if fg.startswith("38;2;"):
        return "48;2;" + fg[len("38;2;"):]
    # 命名色：30-37 → 40-47；90-97 → 100-107
    return str(int(fg) + 10)


class FullscreenOverlay:
    """全屏程序的内存屏渲染器。

    用法：
      ov = FullscreenOverlay()
      ov.enter()                    # 进 alt-screen，建好 cols×lines 内存屏
      ov.feed(pty_bytes)            # 每读到一段 pty 字节就喂进来 + 差量渲染
      ... 反复 feed ...
      ov.exit()                     # 离开 alt-screen，回到 aish 提示符
    """

    def __init__(self, rows: Optional[int] = None, cols: Optional[int] = None) -> None:
        if rows is None or cols is None:
            from .osc import _real_tty_size
            rows, cols = _real_tty_size()
        self._rows = rows
        self._cols = cols
        self._screen = None          # pyte.Screen（enter 时建）
        self._stream = None          # pyte.ByteStream
        self._active = False
        # 上一帧已渲染到真终端的行内容缓存（按行比对做差量，避免整帧闪烁）。
        self._painted: List[str] = []

    # ---- 生命周期 ----

    def enter(self) -> None:
        """进入全屏：发「进 alt-screen + 清屏 + 光标归位」，建好内存屏。"""
        import pyte
        self._screen = pyte.Screen(self._cols, self._rows)
        self._stream = pyte.ByteStream(self._screen)
        self._painted = [""] * self._rows
        # ?1049h 进 alt-screen（保存主屏），?25l 先藏光标避免重绘过程乱跳
        self._write("\x1b[?1049h\x1b[2J\x1b[H\x1b[?25l")
        self._active = True

    def exit(self) -> None:
        """离开全屏：显示光标 + 离开 alt-screen（恢复主屏 aish 提示符所在的画面）。"""
        if not self._active:
            return
        self._write("\x1b[?25h\x1b[?1049l")
        self._active = False
        self._screen = None
        self._stream = None
        self._painted = []

    def resize(self, rows: int, cols: int) -> None:
        """窗口尺寸变化时，把内存屏与渲染基准调整到新尺寸（pyte 保留已有内容）。

        由 shell_backend 在读循环里轮询真终端尺寸变化时调用（刻意不用 SIGWINCH
        handler——避免与 prompt_toolkit 的 handler 互相覆盖）。内存屏尺寸必须与 pty
        新尺寸一致，否则全屏程序（vim/top 收到内核转来的 SIGWINCH 后）重排的字节
        会在旧网格里错位。尺寸变了就重置已绘缓存，强制下次整屏重绘。
        """
        if rows == self._rows and cols == self._cols:
            return
        self._rows = rows
        self._cols = cols
        if self._screen is not None:
            try:
                self._screen.resize(lines=rows, columns=cols)
            except Exception:
                pass
        # 尺寸变了，逐行内容对不齐，重置已绘缓存强制下次全量重绘
        self._painted = [""] * rows

    # ---- 喂字节 + 渲染 ----

    def feed(self, data: bytes) -> None:
        """喂一段 pty 原始字节进内存屏，并把脏行差量渲染到真终端。

        只在全屏活跃期调用。pyte 负责把光标定位/清屏/滚动/alt-screen 翻译成内存网格；
        这里只把「与上一帧不同」的行重写到真终端，再放置光标——这就是光标永远精确的原因。
        """
        if not self._active or self._screen is None:
            return
        try:
            self._stream.feed(data)
        except Exception:
            # 个别私有序列 pyte 不认：跳过这段字节，绝不让渲染器崩掉整个会话。
            return
        self._render_dirty()

    def _render_dirty(self) -> None:
        """把内存屏里「脏了/与上一帧不同」的行重写到真终端，再放置光标。"""
        screen = self._screen
        if screen is None:
            return
        out: List[str] = []
        # screen.dirty 是 pyte 标记的脏行号集合；渲染后清空。整屏事件（清屏/滚动/
        # 进 alt-screen）会把所有行标脏，天然兜底——不需特判。
        dirty_rows = sorted(screen.dirty) if screen.dirty else []
        for y in dirty_rows:
            if y >= self._rows:
                continue
            line = self._render_row(y)
            if line == self._painted[y]:
                continue                    # 内容没变，跳过（光标移动也标脏但无需重画）
            # CUP 到行首（终端行列从 1 起）写整行，再 EL 清掉行尾残留
            out.append(f"\x1b[{y + 1};1H{line}\x1b[K")
            self._painted[y] = line
        # 光标永远以内存屏为准：CUP 到 Screen 的光标坐标（1 起）
        cur_x = min(screen.cursor.x, self._cols - 1)
        cur_y = min(screen.cursor.y, self._rows - 1)
        out.append(f"\x1b[{cur_y + 1};{cur_x + 1}H")
        out.append("\x1b[?25h")            # 渲染完显示光标
        if out:
            self._write("".join(out))
        screen.dirty.clear()

    def _render_row(self, y: int) -> str:
        """把内存屏第 y 行渲染成带 SGR 的 ANSI 串（按属性分段，相邻同属性合并）。"""
        screen = self._screen
        if screen is None:
            return ""
        row = screen.buffer.get(y, {})
        if not row:
            return ""
        parts: List[str] = []
        prev_sig = None
        for x in range(self._cols):
            ch = row.get(x)
            if ch is None:
                data, sig = " ", ("", "", False, False, False, False, False, False)
            else:
                # 宽字符（中文等占 2 列）在 pyte 里是「主格 + 后一格空 stub（data=""）」。
                # stub 必须补成空串（不写任何字节）——宽字符本身已占满 2 列；若像空格
                # 那样补 " "，每多一个中文就把后续内容整体右移一列，光标与实际显示错位。
                data = ch.data
                sig = (ch.fg, ch.bg, ch.bold, ch.italics, ch.underscore,
                       ch.strikethrough, ch.reverse, ch.blink)
            if sig != prev_sig:
                if sig == ("", "", False, False, False, False, False, False) or \
                        (ch is not None and self._is_default(ch)):
                    parts.append("\x1b[0m")     # 默认属性段：复位即可
                else:
                    # 非默认属性段：先 \x1b[0m 全复位再设新属性。否则上一段的
                    # reverse/bold 等属性会漏到下一段——vim 的状态行是反向/粗体，紧邻的
                    # 正文若只发 \x1b[31m（设前景色）不清 reverse，整屏会被「选中式」高亮。
                    parts.append("\x1b[0m" + self._sgr_for(ch))
                prev_sig = sig
            parts.append(data)
        return "".join(parts)

    @staticmethod
    def _is_default(ch) -> bool:
        return (ch.fg in ("", "default") and ch.bg in ("", "default")
                and not (ch.bold or ch.italics or ch.underscore
                         or ch.strikethrough or ch.reverse or ch.blink))

    @staticmethod
    def _sgr_for(ch) -> str:
        parts: List[str] = []
        if ch.bold:
            parts.append("1")
        if ch.italics:
            parts.append("3")
        if ch.underscore:
            parts.append("4")
        if ch.blink:
            parts.append("5")
        if ch.reverse:
            parts.append("7")
        if ch.strikethrough:
            parts.append("9")
        parts.append(_fg_seq(ch.fg))
        parts.append(_bg_seq(ch.bg))
        return "\x1b[" + ";".join(parts) + "m"

    # ---- 底部 ----

    @staticmethod
    def _write(text: str) -> None:
        """写一段 ANSI 到真终端（全屏期间 aish 是唯一写者）。"""
        try:
            write_stdout(text)
        except (OSError, ValueError):
            pass

    # 测试/观察用：当前内存屏内容（剥离为纯文本行）。
    def display_lines(self) -> List[str]:
        return list(self._screen.display) if self._screen is not None else []

    @property
    def cursor(self) -> tuple:
        """当前内存屏光标 (x, y)，0 起。"""
        if self._screen is None:
            return (0, 0)
        return (self._screen.cursor.x, self._screen.cursor.y)
