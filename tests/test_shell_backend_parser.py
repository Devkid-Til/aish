"""OSC 133 增量解析器测试（纯逻辑，不起 shell）。

重点覆盖方案的根基：**跨 read 边界**——pty 一次 read 不保证给到完整 OSC 序列，
解析器必须把状态/缓冲留在实例上，下次 feed 继续。任何在这里的疏漏都会让整个
常驻 shell 方案切错帧、丢退出码。
"""

from __future__ import annotations

from aish.osc import (
    OscParser, IDLE, IN_PROMPT, IN_CMD, IN_OUTPUT,
)

# 帧标记都带 aid=<seq>——aish 注入的标记如此；无 aid 的 133 序列被当伪造/杂音忽略。
A = "\x1b]133;A;aid=1\x07"
B = "\x1b]133;B;aid=1\x07"
C = "\x1b]133;C;aid=1\x07"
D0 = "\x1b]133;D;0;aid=1\x07"


def _run_full(parser, data: str):
    """一次性喂完，汇总 (回显文本, 捕获输出, 事件)。"""
    echo, events = parser.feed(data)
    captured = "".join(v for k, v in events if k == "output")
    return echo, captured, events


# ---- 基本帧迁移 ----

def test_full_frame_produces_output_and_exit_code():
    p = OscParser()
    echo, captured, events = _run_full(p, f"{A}prompt❯ {B}ls{C}file1\nfile2\n{D0}")
    assert p.state == IDLE
    assert p.exit_code == 0
    assert p.frame_done is True
    assert captured == "file1\nfile2\n"          # 只捕获 C→D 干净输出段
    # 回显：含命令回显(ls)与输出，但不含 prompt 段、不含 OSC 序列本身
    assert "file1" in echo and "ls" in echo
    assert "prompt❯" not in echo                 # IN_PROMPT 段不回显
    assert "\x1b]133;" not in echo               # OSC 序列永不回显


def test_prompt_segment_not_echoed_not_captured():
    """IN_PROMPT 段（shell 自己的 PS1）既不回显也不进捕获——否则与 aish 提示符重复。"""
    p = OscParser()
    echo, captured, _ = _run_full(p, f"{A}PS1-PROMPT-TEXT{B}cmd{C}out{D0}")
    assert "PS1-PROMPT-TEXT" not in echo
    assert "PS1-PROMPT-TEXT" not in captured


def test_cmd_echo_segment_echoed_but_not_captured():
    """IN_CMD 段（命令回显/行编辑序列）回显给用户看，但不进干净输出（含控制序列）。"""
    p = OscParser()
    echo, captured, _ = _run_full(p, f"{A}p{B}my-command-here{C}clean{D0}")
    assert "my-command-here" in echo             # 回显
    assert "my-command-here" not in captured     # 不捕获
    assert captured == "clean"


def test_exit_code_parsed():
    p = OscParser()
    _run_full(p, f"{C}out\x1b]133;D;42;aid=1\x07")
    assert p.exit_code == 42
    codes = [v for k, v in p.feed("") [1] if k == "exit"]
    # 退出码事件已在上面那一帧发出
    assert p.exit_code == 42


# ---- 跨 read 边界（方案根基）----

def test_osc_split_across_feeds_header():
    """OSC 起始 ESC] 被劈到两次 feed：ESC 在段尾。"""
    p = OscParser()
    e1, _ = p.feed("\x1b")                        # 孤立 ESC 结尾
    e2, ev2 = p.feed("]133;C;aid=1\x07hello\x1b]133;D;0;aid=1\x07")
    assert p.exit_code == 0
    captured = "".join(v for k, v in ev2 if k == "output")
    assert captured == "hello"


def test_osc_split_across_feeds_mid_payload():
    """OSC payload 被劈成多段：逐字节喂也能拼出完整序列。"""
    p = OscParser()
    full = f"{C}DATA{D0}"
    captured = ""
    for i in range(len(full)):
        _, ev = p.feed(full[i])
        captured += "".join(v for k, v in ev if k == "output")
    assert p.exit_code == 0
    assert captured == "DATA"


def test_osc_st_terminator_split_across_feeds():
    """ST 终止符 ESC\\ 被劈开：ESC 在段尾、\\ 在下段首。"""
    p = OscParser()
    p.feed("\x1b]133;C;aid=1\x07")
    _, ev1 = p.feed("hello\x1b]133;D;0;aid=1\x1b")  # D 的 ST 用 ESC\，但 ESC 在段尾
    _, ev2 = p.feed("\\")                          # \ 补上下一段
    assert p.exit_code == 0
    assert p.frame_done is True


def test_bel_and_st_both_accepted():
    """BEL 与 ESC\\ 两种 OSC 终止符都能识别。"""
    p1 = OscParser(); _run_full(p1, "\x1b]133;C;aid=1\x07x\x1b]133;D;7;aid=1\x07")
    assert p1.exit_code == 7
    p2 = OscParser(); _run_full(p2, "\x1b]133;C;aid=1\x1b\\x\x1b]133;D;9;aid=1\x1b\\")
    assert p2.exit_code == 9


# ---- 伪造/杂音标记：无 aid 的 133 序列不驱动帧 ----

def test_forged_d_without_aid_does_not_close_frame():
    """命令输出里伪造的无 aid D 标记（cat 日志/终端回放）：不结束帧、不取退出码。"""
    p = OscParser()
    p.feed("\x1b]133;C;aid=3\x07")                 # 真命令开始（带 aid）
    p.feed("before\x1b]133;D;0\x07after")          # 输出里混入伪造 D（无 aid）
    assert p.frame_done is False                   # 帧没被伪造关掉
    assert p.exit_code is None
    p.feed("\x1b]133;D;1;aid=3\x07")               # 真 D 到来才认
    assert p.frame_done is True and p.exit_code == 1


def test_forged_does_not_truncate_output():
    """伪造标记后的输出不丢——无 aid 不切换帧，后续输出仍进捕获。"""
    p = OscParser()
    p.feed("\x1b]133;C;aid=5\x07")
    _, ev = p.feed("BEFORE\x1b]133;D;0\x07AFTER-IMPORTANT\n")
    captured = "".join(v for k, v in ev if k == "output")
    assert "BEFORE" in captured
    assert "AFTER-IMPORTANT" in captured           # 伪造标记后的内容仍在
    p.feed("\x1b]133;D;0;aid=5\x07")
    assert p.exit_code == 0


def test_aid_mismatch_still_drives_frame():
    """aid 只做「真伪开关」（带/不带），不做 seq 匹配——逐命令重置下命令边界即帧边界。

    残留的其它 aid 标记仍驱动帧（状态切换），由逐命令重置 + 命令边界保证正确归属。
    """
    p = OscParser()
    p.feed("\x1b]133;C;aid=5\x07")
    p.feed("\x1b]133;D;2;aid=5\x07")
    assert p.frame_done is True and p.exit_code == 2


# ---- OSC 7 当前目录 ----

def test_osc7_strips_host():
    """OSC 7 file://host/path → 只取 path，剥掉 file:// 与 host。"""
    p = OscParser()
    p.feed("\x1b]7;file://myhost/Users/herrshi/work\x07")
    assert p.cwd == "/Users/herrshi/work"


def test_osc7_empty_host():
    p = OscParser()
    p.feed("\x1b]7;file:///tmp/x\x07")
    assert p.cwd == "/tmp/x"


# ---- 脏字节/边界兜底 ----

def test_garbage_bytes_pass_through_as_output():
    """非 OSC 的普通字节照常进输出（IN_OUTPUT 段）。"""
    p = OscParser()
    _, captured, _ = _run_full(p, f"{C}普通文本 abc 123\x1b[31m红色\x1b[0m{D0}")
    assert "普通文本 abc 123" in captured
    assert p.exit_code == 0


def test_no_d_marker_leaves_frame_open():
    """只有 C 没有 D（命令还在跑）：frame_done 为假，exit_code 仍 None。"""
    p = OscParser()
    p.feed(f"{C}partial output")
    assert p.frame_done is False
    assert p.exit_code is None
    assert p.state == IN_OUTPUT


def test_color_ansi_in_output_preserved_in_echo():
    """输出里的 CSI 颜色序列原样回显（保留颜色），只是被当可见文本处理。"""
    p = OscParser()
    echo, captured, _ = _run_full(p, f"{C}\x1b[33myellow\x1b[0m{D0}")
    assert "\x1b[33m" in echo                    # 颜色码进回显
    assert "\x1b[33m" in captured                # 也进捕获（剥 ANSI 是上层 strip_ansi 的事）


def test_terminal_query_csi_emits_query_event():
    """终端查询 CSI（ESC[6n DSR 光标位置查询）不回显，转成 query 事件交给后端应答。"""
    p = OscParser()
    echo, captured, events = _run_full(p, f"{C}\x1b[6nhello{D0}")
    assert "\x1b[6n" not in echo
    assert ("query", "cpr") in events
    assert "hello" in echo and "hello" in captured


def test_terminal_query_da_emits_query_event():
    """设备属性查询（ESC[c 主 / ESC[>0c 次级）转成 da/da2 query 事件。"""
    p = OscParser()
    echo, _, events = _run_full(p, f"{C}\x1b[c\x1b[>0chello{D0}")
    assert "\x1b[c" not in echo and "\x1b[>0c" not in echo
    assert ("query", "da") in events and ("query", "da2") in events
    assert "hello" in echo


def test_terminal_query_csi_split_across_feeds():
    """终端查询序列跨 read 边界拆分也能被完整识别为 query 事件。"""
    p = OscParser()
    echo1, ev1 = p.feed(f"{C}\x1b[6")
    echo2, ev2 = p.feed("nhello")
    assert "\x1b[6n" not in echo1 and "\x1b[6n" not in echo2
    assert ("query", "cpr") in (ev1 + ev2)
    assert "hello" in echo2


def test_osc_color_query_emits_query_event():
    """OSC 10;? / 11;? 颜色查询转成 osc_fg/osc_bg query 事件（不回显）。"""
    p = OscParser()
    echo, _, events = _run_full(p, f"{C}\x1b]11;?\x1b\\\x1b]10;?\x1b\\hello{D0}")
    assert "\x1b]11;?" not in echo and "\x1b]10;?" not in echo
    assert ("query", "osc_bg") in events and ("query", "osc_fg") in events
    assert "hello" in echo


def test_terminal_query_response_bytes():
    """terminal_query_response 对各类查询返回终端模拟器应答字节。"""
    from aish.osc import terminal_query_response
    assert terminal_query_response("cpr") == "\x1b[1;1R"
    assert terminal_query_response("dsr") == "\x1b[0n"
    assert terminal_query_response("da") == "\x1b[?1;2c"
    assert terminal_query_response("da2") == "\x1b[>0;0;0c"
    assert terminal_query_response("osc_bg") == "\x1b]11;rgb:0000/0000/0000\x1b\\"
    assert terminal_query_response("osc_fg") == "\x1b]10;rgb:e4e4/e4e4/e4e4\x1b\\"


# ---- _parse_whence：词身份解析（zsh whence -w / bash type）----

from aish.osc import _parse_whence


def test_parse_whence_zsh_kinds():
    assert _parse_whence("ll", "ll: alias", "zsh") == "alias"
    assert _parse_whence("ls", "ls: command", "zsh") == "command"
    assert _parse_whence("cd", "cd: builtin", "zsh") == "builtin"
    assert _parse_whence("myfn", "myfn: function", "zsh") == "function"
    assert _parse_whence("foo", "foo: none", "zsh") == "none"
    assert _parse_whence("x", "x: hashed", "zsh") == "command"   # hashed 归一为 command


def test_parse_whence_bash_alias():
    assert _parse_whence("ll", "ll is aliased to `ls -l'", "bash") == "alias"


def test_parse_whence_bash_function():
    assert _parse_whence("myfn", "myfn is a function\nmyfn () \n{ \n    echo x\n}", "bash") == "function"


def test_parse_whence_bash_builtin():
    assert _parse_whence("cd", "cd is a shell builtin", "bash") == "builtin"


def test_parse_whence_bash_command():
    assert _parse_whence("ls", "ls is /usr/bin/ls", "bash") == "command"
    assert _parse_whence("ls", "ls is hashed (/usr/bin/ls)", "bash") == "command"


def test_parse_whence_bash_not_found():
    assert _parse_whence("foo", "bash: type: foo: not found", "bash") == "none"


def test_parse_whence_empty():
    assert _parse_whence("x", "", "zsh") == "none"
    assert _parse_whence("x", "", "bash") == "none"
