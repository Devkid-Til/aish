"""OSC 133 / OSC 7 分帧的纯逻辑（平台无关），供 POSIX 与 Windows 两个 shell 后端复用。

基础设施层：无 aish 内部依赖、无平台判断。从 shell_backend 抽出，使两个平台后端都能
在文件顶部 import 它（不再需要 shell_backend_win 底部 import 的循环导入技巧）。
"""

from __future__ import annotations

import os
from typing import List, Optional, Tuple

# OSC 序列边界：以 ESC ] 开始，以 BEL(\x07) 或 ESC \ 终止。
_ESC = "\x1b"
_OSC_START = "\x1b]"
_BEL = "\x07"
_ST = "\x1b\\"

# 帧段（第二层状态机的状态）：
IDLE = "idle"            # 帧外（命令刚结束/尚未开始）
IN_PROMPT = "prompt"     # A→B：shell 自己的提示符段——不回显不捕获（否则与 aish 提示符重复）
IN_CMD = "cmd"           # B→C：命令回显/行编辑控制序列——回显但不进干净输出
IN_OUTPUT = "output"     # C→D：干净输出——回显 + 捕获


def _real_tty_size() -> Tuple[int, int]:
    """读真终端 (rows, cols)。非 TTY 时给一个合理兜底（80×24），绝不返回 0×0。

    全屏程序（vim/top）拿 0×0 会按 80×24 兜底、不换行——aish 的 pty 必须与真终端
    尺寸一致，pyte 内存屏也用同一尺寸，三者对齐渲染才不错位。
    """
    try:
        sz = os.get_terminal_size(1)         # 以 stdout 为准（aish 输出到它）
        if sz.columns > 0 and sz.lines > 0:
            return sz.lines, sz.columns
    except OSError:
        pass
    return 24, 80


# ---- 终端查询应答：aish 扮演终端模拟器 ----
#
# 命令（gh/ls/delta/bat 等）为探测终端能力，会往 stdout 发「查询」序列（DSR/DA/OSC 颜色）。
# 真终端会应答；但 aish 的常驻 shell 跑在 pty 里——pty 不是终端模拟器、不会回答。命令
# 收不到回答就按 no-color 兜底。更糟的是若把这些查询原样转给真终端，真终端的应答会漏
# 成 ^[[28;1R 乱码。所以 OscParser 把它们转成 ("query", kind) 事件，由 shell 后端把
# 应答写回 pty（命令从其 stdin 读到，就像面对真终端一样）。这就是 Warp/iTerm2 的做法。

# 暗色主题默认色（查询真终端失败/非 tty 时的兜底），形如 xterm 的 rgb:RRRR/GGGG/BBBB。
_DEFAULT_FG = "rgb:e4e4/e4e4/e4e4"
_DEFAULT_BG = "rgb:0000/0000/0000"


def _classify_csi_query(final: str, buf: str) -> Optional[str]:
    """分类一条 CSI 序列：终端查询返回 kind（cpr/dsr/da/da2），非查询返回 None。

    buf 含 final byte（如 "6n" / "c" / ">0c"）。
    """
    if final == "n":
        # ESC[6n 光标位置查询（CPR）/ ESC[5n 设备状态（DSR）/ 其它 DSR 一律按 dsr
        return "cpr" if "6" in buf[:-1] else "dsr"
    if final == "c":
        # ESC[c / ESC[0c 主设备属性；ESC[>c / ESC[>0c 次级设备属性
        return "da2" if buf[:-1].startswith(">") else "da"
    return None


def terminal_query_response(kind: str, fg: str = _DEFAULT_FG,
                            bg: str = _DEFAULT_BG) -> str:
    """返回对某类终端查询的应答字节。fg/bg 是 rgb:RRRR/GGGG/BBBB 形式（OSC 颜色查询用）。"""
    if kind == "cpr":
        return "\x1b[1;1R"               # 光标位置报告：报告 (1,1)——能力探测只看有无应答
    if kind == "dsr":
        return "\x1b[0n"                 # 设备状态报告：就绪
    if kind == "da":
        return "\x1b[?1;2c"              # 主设备属性：VT100 + ANSI 颜色
    if kind == "da2":
        return "\x1b[>0;0;0c"            # 次级设备属性
    if kind == "osc_bg":
        return f"\x1b]11;{bg}\x1b\\"     # 背景色报告
    if kind == "osc_fg":
        return f"\x1b]10;{fg}\x1b\\"     # 前景色报告
    return ""


class OscParser:
    """OSC 133/OSC 7 增量解析器：feed(字节串) → 切出帧段与事件。

    用法：循环里 select 读 pty master，把 chunk 喂给 feed()；它返回本 chunk 里
    「可见输出段（按帧过滤）」与「发生的事件列表」（退出码/cwd/帧结束）。

    两层状态机：
      第一层(字节拆分)：GROUND 遇 ESC]→收集 OSC，直到 BEL 或 ESC\\ 得完整 payload。
      第二层(帧语义)：对完整 OSC payload 分类，驱动 IDLE/IN_PROMPT/IN_CMD/IN_OUTPUT 迁移，
                     并据此决定每段可见字节「回显吗、捕获吗」。
    """

    def __init__(self) -> None:
        # 第一层：OSC 收集态
        self._in_osc = False          # 是否正在收集一条 OSC 序列
        self._osc_buf = ""            # 已收集的 OSC 内容（不含起始 ESC]）
        self._osc_esc_pending = False # OSC 收集中段尾遇到孤立 ESC（可能是 ST 前半）
        self._esc_pending = False     # GROUND 态刚收到一个 ESC，等下一字节判断是不是 OSC/转义
        self._in_csi = False          # 是否正在收集一条 CSI 序列（ESC[ 之后）
        self._csi_buf = ""            # 已收集的 CSI 内容（不含起始 ESC[）
        # 第二层：帧语义态
        self.state = IDLE
        self.exit_code: Optional[int] = None   # 最近一帧 D;<code> 的退出码
        self.cwd: Optional[str] = None         # 最近 OSC 7 报的工作目录（已剥 host）
        self.frame_done = False                # 收到合法 D（带 aid）置真

    def begin_command(self) -> None:
        """发起一条命令前调用：清上一帧结果。帧边界由带 aid 的 A/C/D 标记驱动，
        解析器无需记期望 aid（逐命令重置下，命令边界本身即足够）。"""
        self.exit_code = None
        self.frame_done = False

    # ---- 主入口 ----

    def feed(self, data: str) -> Tuple[str, List[Tuple[str, object]]]:
        """喂一段字节流，返回 (本段应回显的可见文本, 事件列表)。

        事件：(kind, value)，kind ∈ {"exit", "cwd", "frame_done", "output"}。
        "output" 事件的 value 是捕获进干净输出的文本段（IN_OUTPUT 段）。
        """
        echo_parts: List[str] = []
        events: List[Tuple[str, object]] = []
        i = 0
        n = len(data)
        while i < n:
            ch = data[i]
            if self._in_osc:
                # 段首：上一段 OSC 收集到一半以孤立 ESC 结尾（疑似 ST 前半被拆）
                if self._osc_esc_pending:
                    self._osc_esc_pending = False
                    if ch == "\\":
                        # 确认是 ST：收尾这条 OSC
                        self._handle_osc(self._osc_buf, echo_parts, events)
                        self._in_osc = False
                        self._osc_buf = ""
                        i += 1
                        continue
                    # 不是 \：那条 OSC 非法作废；当前 ch 按 OSC 收集态重新判
                # OSC 收集态：直到 BEL 或 ESC\ 收尾
                if ch == _BEL:
                    self._handle_osc(self._osc_buf, echo_parts, events)
                    self._in_osc = False
                    self._osc_buf = ""
                elif ch == _ESC:
                    if i + 1 < n and data[i + 1] == "\\":
                        # 完整 ST（ESC\）收尾
                        self._handle_osc(self._osc_buf, echo_parts, events)
                        self._in_osc = False
                        self._osc_buf = ""
                        i += 1                  # 连同 \ 一起消费
                    elif i + 1 >= n:
                        # ESC 是段尾：可能是被拆到下次 read 的 ST 前半——先不累积，
                        # 标记待决，下次 feed 若是 \ 则收尾，否则这条 OSC 作废。
                        self._osc_esc_pending = True
                    else:
                        # ESC 后不是 \：非法 OSC 内容，作废本条，重回 GROUND 重新判
                        self._in_osc = False
                        self._osc_buf = ""
                        continue                # 不消费 ch，按 GROUND 重处理这个 ESC
                else:
                    self._osc_buf += ch
                i += 1
                continue
            # CSI 收集态：ESC[ 之后，直到 final byte（\x40-\x7e）收尾。
            # 终端查询（n=DSR 如 ESC[6n、c=DA 如 ESC[c）转成 query 事件、由后端应答，
            # 不回显（也不转给真终端，否则漏成 ^[[28;1R）；其余 CSI（颜色/光标/清屏）
            # 照常回显。
            if self._in_csi:
                self._csi_buf += ch
                if "\x40" <= ch <= "\x7e" or len(self._csi_buf) >= 64:
                    q = _classify_csi_query(ch, self._csi_buf)
                    if q is None:
                        # 非查询 CSI（颜色/光标等）或过长伪 CSI（命令打印了字面 ESC[）
                        self._emit_visible(_ESC + "[" + self._csi_buf,
                                           echo_parts, events)
                    else:
                        events.append(("query", q))   # 终端查询 → 后端把应答写回 pty
                    self._in_csi = False
                    self._csi_buf = ""
                i += 1
                continue
            # GROUND 态
            if self._esc_pending:
                # 上一段尾是个孤立 ESC：现在看这段首字节是不是 ]（OSC）或 [（CSI）
                if ch == "]":
                    self._in_osc = True
                    self._osc_buf = ""
                elif ch == "[":
                    # ESC[ → CSI：进入收集态（终端查询序列 n/c 结尾要吞掉）
                    self._in_csi = True
                    self._csi_buf = ""
                else:
                    # 不是 OSC/CSI：ESC 是别的转义序列开头（字符集等），原样当可见输出
                    self._emit_visible(_ESC, echo_parts, events)
                    # 当前 ch 仍需按 GROUND 重新处理
                    self._esc_pending = False
                    continue
                self._esc_pending = False
                i += 1
                continue
            if ch == _ESC:
                if i + 1 < n:
                    if data[i + 1] == "]":
                        self._in_osc = True
                        self._osc_buf = ""
                        i += 2
                        continue
                    if data[i + 1] == "[":
                        # ESC[ → CSI：进入收集态（终端查询序列 n/c 结尾要吞掉）
                        self._in_csi = True
                        self._csi_buf = ""
                        i += 2
                        continue
                    # 其它转义（字符集等）：ESC 与后续都当可见输出
                    self._emit_visible(ch, echo_parts, events)
                    i += 1
                    continue
                # ESC 是本段最后一字节：记下，等下段判断（跨 read 边界的 OSC 头）
                self._esc_pending = True
                i += 1
                continue
            # 普通可见字节
            self._emit_visible(ch, echo_parts, events)
            i += 1
        return "".join(echo_parts), events

    # ---- 内部 ----

    def _emit_visible(self, text: str, echo_parts: List[str],
                      events: List[Tuple[str, object]]) -> None:
        """按当前帧段决定这段可见字节：回显吗？捕获进干净输出吗？"""
        if self.state == IN_PROMPT:
            return                                # shell 自己的提示符：不回显不捕获
        echo_parts.append(text)                   # IN_CMD / IN_OUTPUT / IDLE：回显
        if self.state == IN_OUTPUT:
            events.append(("output", text))       # 只有干净输出段进捕获

    def _handle_osc(self, payload: str, echo_parts: List[str],
                    events: List[Tuple[str, object]]) -> None:
        """处理一条完整 OSC payload（已去掉 ESC] 与终止符）。OSC 序列本身永不回显。"""
        if payload.startswith("133;"):
            self._handle_133(payload[4:], events)
        elif payload.startswith("7;"):
            self._handle_osc7(payload[2:], events)
        elif payload == "11;?":
            events.append(("query", "osc_bg"))   # 背景色查询 → 后端应答
        elif payload == "10;?":
            events.append(("query", "osc_fg"))   # 前景色查询 → 后端应答
        # 其它 OSC（设标题等）：不影响帧状态，也不回显（控制序列不是给人看的）

    def _handle_133(self, body: str, events: List[Tuple[str, object]]) -> None:
        """解析 133;<X>[;params]，驱动帧迁移。params 里可能带 aid=<seq>。

        设计：aish 驱动 shell 时 PS1 为空、无 readline 输入——命令不回显、无 B 段，
        真实帧是 C(输出开始)→D(结束)。B/A 仅作状态记录，退出码唯一权威是 D。
        只认**带 aid 的标记**（aish 注入的都带 aid=<seq>）；命令输出里伪造/回放的
        无 aid 133 序列（cat 日志、终端录屏）一律忽略，不驱动帧——既不丢退出码，
        也不会把帧提前关掉截断输出。
        """
        parts = body.split(";")
        mark = parts[0]
        params = {}
        for p in parts[1:]:
            if "=" in p:
                k, v = p.split("=", 1)
                params[k] = v
        aid = params.get("aid")
        # 帧切换只看「带 aid 的标记」（aish 注入的标记都带 aid=<seq>）。不带 aid 的
        # 133 序列一律视为命令输出里的伪造/杂音（cat 日志、终端回放等），忽略不驱动帧。
        # 因 aish 驱动时 PS1 为空、无 readline，每个 OscParser 只服务一条命令、重置后
        # 就处在「等 C」的状态——帧边界本身（A/C/D）已足够切换，无需也不做 aid 自学习
        # （自学习是跨命令复用解析器时的陈旧防护；逐命令重置下它反而会被上一条命令
        #  残留的 A;aid=<prev> 带偏——那才是真正的失同步挂死根源）。
        if aid is None:
            return
        if mark == "A":
            self.state = IN_PROMPT
        elif mark == "B":
            self.state = IN_CMD
        elif mark == "C":
            self.state = IN_OUTPUT
            events.append(("output_start", True))   # 输出开始：Windows 端据此丢弃此前的回显
        elif mark == "D":
            # D 的第一个分号参数是退出码（可能是空/非数字——兜底 0）
            try:
                self.exit_code = int(parts[1]) if len(parts) > 1 else 0
            except ValueError:
                self.exit_code = 0
            self.state = IDLE
            self.frame_done = True
            events.append(("exit", self.exit_code))
            events.append(("frame_done", True))

    def _handle_osc7(self, body: str, events: List[Tuple[str, object]]) -> None:
        """解析 7;file://host/path，只取 path（剥掉 file://host）。

        兼容两种形态：
          POSIX   file://hostname/usr/local    → /usr/local（第一个 / 之后是 path）
          Windows file://hostnameC:\\Users\\x  → C:\\Users\\x（反斜杠，无 /，找盘符 [字母]:）
        """
        if body.startswith("file://"):
            rest = body[len("file://"):]
            slash = rest.find("/")
            if slash >= 0:
                path = rest[slash:]            # POSIX：第一个 / 之后是 path
            else:
                # Windows 盘符路径（反斜杠，无 /）：找第一个「字母:」作为 path 起点
                path = ""
                for i in range(len(rest) - 1):
                    if rest[i].isalpha() and rest[i + 1] == ":":
                        path = rest[i:]
                        break
        else:
            path = body
        if path:
            self.cwd = path
            events.append(("cwd", path))


# ---- POSIX 命令解析纯逻辑（whence -w / type 输出归一化），测试用 ----

# whence -w 输出的「word: 类别」里我们认的类别 → 归一化。
# zsh: alias / builtin / function / command / hashed / reserved / none
_WHENCE_KINDS = ("alias", "builtin", "function", "command", "reserved")

def _parse_whence(word: str, out: str, shell_kind: str) -> str:
    """解析 whence -w（zsh）/ type（bash）的输出为归一化类别。纯函数，便于测试。

    zsh `whence -w ll`   → "ll: alias" / "ls: command" / "cd: builtin" / "foo: none"
    bash `type ll`       → "ll is aliased to 'ls -l'"
    bash `type myfn`     → "myfn is a function"
    bash `type cd`       → "cd is a shell builtin"
    bash `type ls`       → "ls is /usr/bin/ls"（或 "ls is hashed (/usr/bin/ls)"）
    bash `type foo`      → "bash: type: foo: not found"
    """
    text = (out or "").strip()
    if not text:
        return "none"
    first_line = text.splitlines()[0].strip()

    if shell_kind == "bash":
        low = first_line.lower()
        if "not found" in low:
            return "none"
        if "aliased" in low:
            return "alias"
        if "is a function" in low:
            return "function"
        if "is a shell builtin" in low or "is a special builtin" in low:
            return "builtin"
        if "is hashed" in low or " is /" in low or "is /" in low:
            return "command"                    # type ls → "ls is /usr/bin/ls"
        return "none"

    # zsh：取第一行最后一个字段："ll: alias" → "alias"
    token = first_line.split()[-1].strip() if first_line.split() else ""
    if token == "hashed":
        return "command"
    if token in _WHENCE_KINDS:
        return token
    return "none"
