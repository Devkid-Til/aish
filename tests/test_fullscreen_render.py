"""全屏内存屏渲染器（FullscreenOverlay）测试。

核心断言：
  - 喂字节后内存屏内容正确（pyte 仿真光标定位/清屏/颜色）；
  - 渲染到真终端的字节是「CUP 定位 + 行内容 + 光标归位」，光标永远以内存屏为准；
  - 差量渲染：未变的行不重写（防闪烁）；脏行才重写；
  - 进出 alt-screen 序列正确（?1049h / ?1049l）；
  - pyte 不认的私有字节不崩（跳过）。

用假的 _write 捕获渲染输出，不真碰终端。pyte 是硬依赖（pyproject 已列）。
"""

from __future__ import annotations

import pytest

import aish.fullscreen as fs
from aish.fullscreen import FullscreenOverlay, _fg_seq, _bg_seq


@pytest.fixture()
def overlay(monkeypatch):
    """固定 30×6 的 overlay，渲染输出捕获到列表（不写真终端）。"""
    written = []
    monkeypatch.setattr(FullscreenOverlay, "_write", staticmethod(lambda t: written.append(t)))
    ov = FullscreenOverlay(rows=6, cols=30)
    ov._captured = written           # 测试侧取用
    return ov


def _text(ov):
    """把捕获到的渲染字节拼成一串便于断言。"""
    return "".join(ov._captured)


# ---- 颜色映射 ----

def test_fg_named_and_default():
    assert _fg_seq("red") == "31"
    assert _fg_seq("brightgreen") == "92"
    assert _fg_seq("default") == "39"
    assert _fg_seq("") == "39"


def test_fg_hex_to_truecolor():
    # pyte 把 256 色/真彩色归一化成 hex → 38;2;r;g;b
    assert _fg_seq("ff8700") == "38;2;255;135;0"
    assert _fg_seq("0a141e") == "38;2;10;20;30"


def test_bg_offset_from_fg():
    assert _bg_seq("red") == "41"          # 30→40
    assert _bg_seq("brightgreen") == "102" # 90→100
    assert _bg_seq("ff8700") == "48;2;255;135;0"
    assert _bg_seq("default") == "49"


# ---- 进/出 alt-screen ----

def test_enter_emits_alt_screen_and_hide_cursor(overlay):
    overlay.enter()
    out = _text(overlay)
    assert "\x1b[?1049h" in out            # 进 alt-screen
    assert "\x1b[?25l" in out              # 先藏光标


def test_exit_emits_show_cursor_and_leave_alt_screen(overlay):
    overlay.enter()
    overlay._captured.clear()
    overlay.exit()
    out = _text(overlay)
    assert "\x1b[?25h" in out              # 显示光标
    assert "\x1b[?1049l" in out            # 离开 alt-screen
    assert not overlay._active


def test_resize_updates_screen_and_forces_repaint(overlay):
    """窗口尺寸变化：内存屏调到新尺寸 + 已绘缓存重置（强制下次全量重绘）。"""
    overlay.enter()
    overlay.feed(b"\x1b[1;1Hfirst")
    overlay._captured.clear()
    overlay.resize(rows=10, cols=40)
    assert overlay._rows == 10 and overlay._cols == 40
    assert overlay._screen is not None
    assert overlay._screen.columns == 40 and overlay._screen.lines == 10
    # 已绘缓存重置为新行数：尺寸变了旧行内容对不齐，必须全量重绘
    assert len(overlay._painted) == 10
    # 新尺寸下再喂字节不越界、光标仍在屏幕内
    overlay.feed(b"\x1b[1;1Hresized")
    assert overlay.cursor[0] < 10 and overlay.cursor[1] < 40


def test_resize_same_size_is_noop(overlay):
    overlay.enter()
    overlay._painted[0] = "dirty-marker"
    overlay.resize(rows=6, cols=30)        # 与构造尺寸相同
    assert overlay._painted[0] == "dirty-marker"   # 未被重置


# ---- 内存屏内容 + 光标精确 ----

def test_feed_paints_screen_content(overlay):
    overlay.enter()
    overlay._captured.clear()
    # 模拟全屏程序：清屏 + 定位写几行 + 光标到末尾
    overlay.feed(b"\x1b[2J\x1b[1;1Hfirst line\x1b[3;5HMARK\x1b[6;1H")
    lines = overlay.display_lines()
    assert lines[0].startswith("first line")
    assert lines[2][4:8] == "MARK"
    # 光标在 \x1b[6;1H 之后 = 第 6 行第 1 列 → (0, 5)
    assert overlay.cursor == (0, 5)


def test_render_wide_char_does_not_pad_stub(overlay):
    """宽字符（中文占 2 列）的 stub 格不能补成空格，否则光标与实际显示错位。

    pyte 存「中」为：主格 data='中' + 后一格 stub data=''。渲染时 stub 必须不写
    字节（宽字符本身已占满 2 列）；老实现 `ch.data or " "` 把它补成空格，导致
    「中a」被画成「中 a」，后续每多一个中文就整体右移一列。
    """
    overlay.enter()
    overlay.feed("中a好".encode("utf-8"))
    line = overlay._render_row(0)
    assert "中a好" in line                      # 连续无空格
    assert "中 a" not in line                   # 没有被补成「中 a」
    assert overlay.cursor == (5, 0)             # 中(2列)+a(1)+好(2列) → x=5


def test_render_row_resets_before_attribute_change(overlay):
    """反向视频段 → 相邻彩色段：必须在彩色段前发 \\x1b[0m 复位，否则 reverse 漏到后面。

    vim 状态行/选区是反向(7)或粗体(1)，紧邻的正文若只发 \\x1b[31m（设前景色）不清
    reverse，整屏会被「选中式」高亮。回归：非默认→非默认的属性切换必须先全复位再设新
    属性，不能只发新属性（旧实现漏发复位）。
    """
    overlay.enter()
    # 同一行：反向 "A" → 复位 → 红色 "B"（reverse 关、前景红）
    overlay.feed(b"\x1b[1;1H\x1b[7mA\x1b[0m\x1b[31mB")
    line = overlay._render_row(0)
    assert "A" in line and "B" in line
    # 红色段前必须有复位（\x1b[0m 紧跟 \x1b[31…），且不能出现「反向+红」合体 SGR
    assert "\x1b[0m\x1b[31" in line
    assert "\x1b[7;31" not in line


def test_render_emits_cup_and_cursor_home(overlay):
    overlay.enter()
    overlay._captured.clear()
    overlay.feed(b"\x1b[1;1HHELLO\x1b[4;10H")   # 写 HELLO，光标到 row4 col10
    out = _text(overlay)
    assert "\x1b[1;1H" in out                   # 重写第 1 行
    assert "HELLO" in out                       # 行内容
    assert out.rstrip().endswith("\x1b[?25h")   # 末尾显示光标
    # 光标 CUP 到 (row4, col10) → \x1b[4;10H
    assert "\x1b[4;10H" in out


def test_cursor_always_tracks_memory_screen(overlay):
    """光标位置永远以内存屏为准——这是方案的核心承诺。"""
    overlay.enter()
    overlay._captured.clear()
    overlay.feed(b"\x1b[2J\x1b[5;7HX")          # 在 (5,7) 写 X，光标随后在其右
    out = _text(overlay)
    # pyte 写完 X 光标前进一格 → (7, 4)，CUP 应是 1 起的 (5,8)
    cx, cy = overlay.cursor
    assert f"\x1b[{cy + 1};{cx + 1}H" in out


# ---- 差量渲染 ----

def test_unchanged_rows_not_repainted(overlay):
    overlay.enter()
    overlay.feed(b"\x1b[1;1Haaa\x1b[2;1Hbbb\x1b[3;1Hccc")
    overlay._captured.clear()
    # 只改第 2 行 → 只重写第 2 行
    overlay.feed(b"\x1b[2;1HBBB")
    out = _text(overlay)
    assert "\x1b[2;1H" in out and "BBB" in out
    assert "aaa" not in out                      # 第 1 行没重画
    assert "ccc" not in out                      # 第 3 行没重画


def test_full_repaint_after_clear(overlay):
    """清屏把所有行标脏 → 整帧重写（兜底正确）。"""
    overlay.enter()
    overlay.feed(b"\x1b[1;1Hold\x1b[2;1Hstuff")
    overlay._captured.clear()
    overlay.feed(b"\x1b[2J\x1b[1;1HNEW")          # 清屏后写 NEW
    out = _text(overlay)
    assert "NEW" in out


# ---- 颜色保留 ----

def test_color_attributes_rendered(overlay):
    overlay.enter()
    overlay._captured.clear()
    overlay.feed(b"\x1b[1;1H\x1b[1;31mRED\x1b[0m")
    out = _text(overlay)
    assert "\x1b[1;" in out or "\x1b[" in out
    assert "31" in out                           # 红色前景 SGR 出现
    assert "RED" in out


# ---- 健壮性 ----

def test_garbage_bytes_do_not_crash(overlay):
    """pyte 不认的私有序列/C1 控制字符：跳过不崩，内存屏仍可用。"""
    overlay.enter()
    overlay.feed(b"\x1b[?9999h\x99\xaaweird\x1b]8;;http://x\x07")  # 私有/C1 + 已终止 OSC
    # 之后仍能正常渲染（清屏 + 光标归位 + 写入）——证明渲染器没被脏字节搞挂
    overlay.feed(b"\x1b[2J\x1b[H" + b"O" * 30)
    assert overlay.display_lines()[0] == "O" * 30
    assert overlay.cursor[0] == 30                 # 光标在整行之后


def test_feed_before_enter_is_noop():
    ov = FullscreenOverlay(rows=4, cols=10)
    ov.feed(b"anything")                          # 未 enter：静默忽略，不崩
    ov.exit()                                     # 未 active：exit 幂等


def test_display_lines_empty_when_inactive():
    ov = FullscreenOverlay(rows=4, cols=10)
    assert ov.display_lines() == []
    assert ov.cursor == (0, 0)
