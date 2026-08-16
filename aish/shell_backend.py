"""常驻真 shell 执行后端：pty 里跑一个真 zsh/bash + OSC 133 标记分帧。

为什么换这个骨架：aish 原来每条命令 `sh -c` 起新子进程，跑完即焚——cd/history/alias
等内建状态留不住，只能靠主进程逐个拦截打补丁（发散、不像真 shell）。本模块在 pty 里
常驻一个**真 shell**，注入 OSC 133 shell integration 标记，按标记把字节流切成帧，
精确拿到每条命令的干净输出 + 退出码 + 当前目录。cd/history/alias/全屏命令全真，
颜色天然保留（命令 stdout 是 pty 从端）。Warp/iTerm2/VS Code 都是这个模式。

OSC 133 帧结构（shell 在每条命令边界 printf 这些标记）：
  OSC 133;A  prompt 开始     OSC 133;B  命令输入开始
  OSC 133;C  输出开始        OSC 133;D;<code>  命令结束(带退出码)
  OSC 7;file://host<cwd>     每条命令后报当前目录

本文件分两层：
  - OscParser：增量解析器（纯逻辑，不起 shell），把 pty 字节流按 OSC 标记切成帧段。
    设计要点是**跨 read 边界**——pty 一次 read 不保证给到一条完整的 OSC 序列，
    状态与缓冲驻留在实例上，下次 feed 继续。
  - ShellBackend：常驻 shell 生命周期（pty.fork + 注入 + 握手），用 OscParser 切帧执行
    命令。注入失败（shell 太老/非交互/fish）自动降级为「每条 sh -c 独立 pty」的旧行为。
"""

from __future__ import annotations

import os
import select
import signal as _signal
import struct
import threading
import time
from typing import List, Optional, Tuple

try:
    import pty as _pty      # POSIX 专属；Windows 无 pty 模块（仅 PosixShellBackend 用）
except ImportError:
    _pty = None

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

# 窗口尺寸变化信号（仅 POSIX；Windows 无此信号）。命令运行期间用它即时同步 pty 尺寸。
_SIGWINCH = getattr(_signal, "SIGWINCH", None)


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


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    """把 pty master 的窗口尺寸设为 rows×cols（TIOCSWINSZ）。

    winsize 结构是 unsigned short 四元组 (rows, cols, xpixel, ypixel)。
    失败静默——尺寸同步是增强，不能因此中断执行。
    """
    try:
        import fcntl
        import termios
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except Exception:
        pass


def _wrap_line_interactive(command: str) -> str:
    """行式交互命令（ssh/telnet/REPL）执行包装：临时开回显，再保原退出码。

    常驻 shell 的注入脚本里有 `stty -echo`（压掉 aish 写的命令被 pty 回显、二次显示）。
    但 ssh 会把它当成本地终端模式写进 pty-req 传给远端 → 远端也关回显，出现「登录
    成功但敲字不回显」。故执行前 `stty echo` 临时开回显、结束后 `stty -echo` 关回。

    整行仍在同一 `-echo` 下读入（一次 os.write 成行），不产生命令回显污染。关键是
    保住原命令的退出码：末条 `stty -echo` 返回 0 会盖掉 ssh 的真实退出码，破坏失败
    诊断/记忆标记，故 `__aish_rc=$?` 存下后用 `(exit $__aish_rc)` 把它还原为整行的
    最终状态（precmd 据此发 D;<code>）。
    """
    return (f"stty echo 2>/dev/null; {command}; __aish_rc=$?; "
            f"stty -echo 2>/dev/null; (exit $__aish_rc)")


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
            # GROUND 态
            if self._esc_pending:
                # 上一段尾是个孤立 ESC：现在看这段首字节是不是 ]
                if ch == "]":
                    self._in_osc = True
                    self._osc_buf = ""
                else:
                    # 不是 OSC：那 ESC 是别的转义序列开头（CSI 等），原样当可见输出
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
                    # 其它转义（CSI/字符集等）：ESC 与后续都当可见输出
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


# ============================================================================
# 常驻 shell 后端
# ============================================================================

# zsh 注入脚本（主路径）。precmd 发 D;退出码+OSC7 cwd+A；preexec 发 C（seq 自增）。
# 用 print -n 输出标记（无换行）。标记带 aid=<seq> 供解析器校验防伪造/陈旧。
#
# 这段被「追加」在用户真实 ~/.zshrc 之后（见 _spawn 的 wrapper ZDOTDIR）：用户配置
# 先加载（别名/函数/conda/nvm 全生效，shell「认识你」），这段再压掉对分帧有害的设置
# （PS1/zle/echo/历史落盘），并挂上 OSC 标记函数。
_ZSH_INJECT = r'''
export PAGER=cat GIT_PAGER=cat SYSTEMD_PAGER=cat
export PS1=''
export PROMPT_EOL_MARK=''
unsetopt zle 2>/dev/null
unsetopt prompt_cr prompt_sp 2>/dev/null
stty -echo 2>/dev/null
# 隐私硬约束：aish 绝不把命令历史落盘。zsh 交互默认写 $HISTFILE——显式禁掉，
# 历史只活在内存（INC_APPEND_HISTORY 等一律不开），进程退出即销毁。
unset HISTFILE
SAVEHIST=0
HISTSIZE=1000
setopt NO_INC_APPEND_HISTORY NO_SHARE_HISTORY 2>/dev/null
# 内部维护命令（探活 echo __AISH_PROBE_OK__、whence 解析）带前导空格发送，
# 配 HIST_IGNORE_SPACE 不进内存历史——用户跑 history/fc 不该看到这些噪音。
setopt HIST_IGNORE_SPACE 2>/dev/null
__aish_seq=0
__aish_precmd() {
  local st=$?
  print -n '\e]133;D;'$st';aid='$__aish_seq'\a'
  print -n '\e]7;file://'$(hostname -s 2>/dev/null || hostname)$PWD'\a'
  print -n '\e]133;A;aid='$__aish_seq'\a'
}
__aish_preexec() { __aish_seq=$((__aish_seq+1)); print -n '\e]133;C;aid='$__aish_seq'\a' }
precmd_functions+=(__aish_precmd)
preexec_functions+=(__aish_preexec)
'''

# wrapper .zshrc 的用户配置引导段：先加载用户真实 ~/.zshrc（若存在）。
# 这就是「认识你」的关键——用户的别名/函数/PATH/conda/nvm 都在这一步进入常驻 shell。
# 出错不阻断（|| true）：用户 zshrc 里个别命令失败不该拖垮整个后端（交给握手判活）。
# AISH_NO_USER_RC=1 时跳过——用于排查「是不是我的 zshrc 把分帧搞乱了」。
_ZSH_USER_RC = r'''
if [[ -z "$AISH_NO_USER_RC" && -r "$HOME/.zshrc" ]]; then
  source "$HOME/.zshrc" 2>/dev/null || true
fi
'''

# bash 注入脚本（兜底，3.2 兼容）。3.2 无 PS0，C 用 DEBUG trap 兜底；COMP_LINE 守卫
# 防 readline 补全误触发 DEBUG trap。
_BASH_INJECT = r'''
export PAGER=cat GIT_PAGER=cat SYSTEMD_PAGER=cat
export PS1=''
stty -echo 2>/dev/null
# 隐私硬约束：命令历史不落盘（bash 默认写 ~/.bash_history——显式禁掉，只留内存）。
unset HISTFILE
HISTSIZE=1000
HISTFILESIZE=0
# 内部维护命令带前导空格发送，配 ignorespace 不进内存历史（同 zsh 的 HIST_IGNORE_SPACE）。
HISTCONTROL=ignorespace
__aish_seq=0
__aish_osc7() { printf '\033]7;file://%s%s\a' "$(hostname -s 2>/dev/null || hostname)" "$PWD"; }
__aish_preexec() {
  [ -n "$COMP_LINE" ] && return
  __aish_seq=$((__aish_seq+1))
  printf '\033]133;C;aid=%s\a' "$__aish_seq"
}
trap '__aish_preexec' DEBUG
__aish_prompt() {
  local st=$?
  printf '\033]133;D;%s;aid=%s\a' "$st" "$__aish_seq"
  __aish_osc7
  printf '\033]133;A;aid=%s\a' "$__aish_seq"
}
PROMPT_COMMAND='__aish_prompt'
'''

# bash wrapper rc 的用户配置引导段：先加载用户真实 ~/.bashrc（若存在）。
# 与 zsh 的 _ZSH_USER_RC 同义。关键差异：bash 非交互默认不展开别名——
# `shopt -s expand_aliases` 必须在 source 用户 bashrc **之前**打开，否则用户别名
# 既不被展开、type/resolve 也查不到（Bug：bash 下「认识你」失效）。
_BASH_USER_RC = r'''
shopt -s expand_aliases
if [[ -z "$AISH_NO_USER_RC" && -r "$HOME/.bashrc" ]]; then
  source "$HOME/.bashrc" 2>/dev/null || true
fi
'''

# 握手探针：起 shell 后送这条命令，期待 2s 内见 C→输出→D;0 三者齐全 → 注入成功。
_PROBE = "__AISH_PROBE_OK__"
_HANDSHAKE_TIMEOUT = 3.0


def _detect_shell() -> Optional[str]:
    """选后端 shell：跟随用户 $SHELL（zsh 优先），bash 兜底，不支持的返回 None。"""
    sh = os.environ.get("SHELL", "")
    for cand in (sh, "/bin/zsh", "/bin/bash", "/bin/sh"):
        if not cand:
            continue
        name = os.path.basename(cand)
        if name == "zsh" and os.path.exists(cand):
            return "zsh"
        if name in ("bash", "sh") and os.path.exists(cand):
            return "bash"
    return None


class PosixShellBackend:
    """常驻 pty 真 shell + OSC 133 分帧执行后端。模块级单例，懒启动。

    生命周期：get() 取/建单例 → 起 shell + 注入 + 握手探针 → available。
    注入失败 → available=False，run() 自动切 run_fallback（每条 sh -c 独立 pty，旧行为）。

    仅 POSIX（pty.fork/termios/fcntl）。Windows 见 shell_backend_win.WindowsShellBackend。
    """

    _instance: Optional["PosixShellBackend"] = None

    def __init__(self) -> None:
        self._shell_kind = _detect_shell()
        self._pid: Optional[int] = None
        self._fd: Optional[int] = None
        self._parser = OscParser()
        self._available = False
        self._cwd: Optional[str] = None       # 后端持有的 shell cwd（OSC7 更新，跨命令存活）
        self._seq = 0
        self._booted = False
        self._spawn_lock = threading.Lock()    # 串行化 _spawn（预热线程 vs 首条命令）
        self._tmp_paths: List[str] = []        # spawn 产生的临时 rc 路径，close 时清理
        self._overlay = None                   # 当前活跃的全屏内存屏（SIGWINCH 时同步 resize）

    @classmethod
    def get(cls) -> "PosixShellBackend":
        if cls._instance is None:
            import atexit
            cls._instance = cls()
            atexit.register(cls._instance.close)   # REPL/进程退出时回收常驻 shell
        return cls._instance

    @property
    def available(self) -> bool:
        return self._available

    @property
    def cwd(self) -> str:
        return self._cwd or os.getcwd()

    # ---- 生命周期 ----

    def _spawn(self) -> None:
        """起常驻 shell：pty.fork + exec zsh/bash，注入脚本写入临时 rc。

        用锁串行化并发 _spawn：预热线程与首条命令可能同时触发 spawn，锁保证后者
        等前者跑完（拿到 _available 一致状态），不会出现「_booted 已置、_available
        还没握手完」就误判 fallback 的竞态。
        """
        with self._spawn_lock:
            if self._booted:
                return
            self._booted = True
            self._spawn_locked()

    def _spawn_locked(self) -> None:
        """spawn 主体（调用方须已持有 _spawn_lock）。"""
        if self._shell_kind is None:
            return
        # 父进程先建好注入 rc（fork 前），这样临时路径留在父进程、close 时能清理。
        import tempfile
        inject = _ZSH_INJECT if self._shell_kind == "zsh" else _BASH_INJECT
        if self._shell_kind == "zsh":
            # zsh 读 $ZDOTDIR/.zshrc：建临时 wrapper 目录，其 .zshrc 先 source 用户真实
            # ~/.zshrc（别名/函数/conda/nvm 全生效——shell「认识你」），再叠加 OSC 注入。
            # 注入在后 → 压掉用户主题/PS1/echo 对分帧的干扰。这就是 shell 级终端的地基：
            # 不再是「干净但不认识你」的隔离 shell，而是「加载你环境的真 shell」。
            zdir = tempfile.mkdtemp(prefix="aish-zdot-")
            with open(os.path.join(zdir, ".zshrc"), "w") as f:
                f.write(_ZSH_USER_RC + inject)
            self._tmp_paths.append(zdir)
            argv_env = ("zsh", ["zsh", "-i"], {"ZDOTDIR": zdir})
        else:
            # bash：--rcfile 完全取代用户 ~/.bashrc——故建一个 wrapper rc：先 source 用户
            # 真实 ~/.bashrc（别名/函数全生效，「认识你」），再叠加 _BASH_INJECT（OSC 注入）。
            # 与 zsh 的 wrapper ZDOTDIR 同构。注入在后 → 压掉用户 PS1/echo 对分帧的干扰。
            # 必须 shopt -s expand_aliases：非交互 bash 默认不展开别名，source 进来的
            # 用户别名不认、type 也查不到（Bug：bash 下「认识你」与 resolve 全失效）。
            rc = tempfile.NamedTemporaryFile("w", suffix=".bashrc", delete=False)
            rc.write(_BASH_USER_RC + inject)
            rc.close()
            self._tmp_paths.append(rc.name)
            argv_env = ("bash", ["bash", "--rcfile", rc.name, "-i"], {})

        pid, fd = _pty.fork()
        if pid == 0:
            # 子进程：exec 真 shell（交互式），套上注入环境
            os.environ["TERM"] = os.environ.get("TERM", "xterm-256color")
            try:
                prog, args, extra_env = argv_env
                os.environ.update(extra_env)
                os.execvp(prog, args)
            except Exception:
                os._exit(127)
        self._pid = pid
        self._fd = fd
        # 同步 pty 尺寸到真终端：全屏程序（vim/top）据 winsize 布局，0×0 会按 80×24
        # 兜底且不跟随终端宽度。在 spawn 时设一次，全屏命令前再刷新（终端可能已 resize）。
        rows, cols = _real_tty_size()
        _set_winsize(self._fd, rows, cols)
        self._drain_startup()
        self._available = self._handshake()
        # 握手成功后，pty 里仍残留探针命令帧尾的 OSC7 + A 标记——排掉，否则
        # 第一条真命令会先读到这个残留 A、aid 自学习学错（aid=1），把真命令的
        # C/D(aid=2)全忽略而卡死。
        if self._available:
            self._drain_startup(quiet=0.2)
        self._parser = OscParser()             # 从干净状态进入服务

    def _drain_startup(self, quiet: float = 0.4) -> None:
        """排空 shell 启动残留输出（zsh 的部分行 % 标记、banner 等），直到静默。

        启动残留里可能含注入脚本首次触发的旧标记（aid=0 的 D），会污染解析器的
        aid 自学习。排空到「quiet 秒内无新字节」为止，再重置解析器，从干净状态握手。
        """
        if self._fd is None:
            return
        while True:
            r, _, _ = select.select([self._fd], [], [], quiet)
            if self._fd not in r:
                break                          # 静默 → 启动输出已尽
            try:
                if not os.read(self._fd, 65536):
                    break
            except OSError:
                break
        self._parser = OscParser()             # 重置，丢弃启动残留的帧/aid 状态

    def _handshake(self, attempts: int = 3) -> bool:
        """握手探针：发一条命令，期待看到 C 标记 + 探针输出 + D;0 → 注入成功。

        重试若干次：启动残留/时序可能让某次探针的标记没干净闭环，重发一条通常即成。
        """
        if self._fd is None:
            return False
        for _ in range(attempts):
            if self._probe_once():
                return True
            self._drain_startup(quiet=0.2)     # 清掉这次没对齐的残留再试
        return False

    def _probe_once(self) -> bool:
        if self._fd is None:
            return False
        self._parser = OscParser()
        self._parser.begin_command()   # 干净起一帧
        # 前导空格：配 rc 里的 HIST_IGNORE_SPACE/ignorespace，探活命令不进内存历史。
        try:
            os.write(self._fd, f" echo {_PROBE}\n".encode())
        except OSError:
            return False
        deadline = time.time() + _HANDSHAKE_TIMEOUT
        captured = ""
        while time.time() < deadline:
            r, _, _ = select.select([self._fd], [], [], 0.2)
            if self._fd in r:
                try:
                    chunk = os.read(self._fd, 65536)
                except OSError:
                    return False
                if not chunk:
                    return False
                _, events = self._parser.feed(chunk.decode("utf-8", "replace"))
                for kind, val in events:
                    if kind == "output":
                        captured += str(val)
                if self._parser.frame_done:
                    return _PROBE in captured
        return False

    # ---- 执行 ----

    def run(self, command: str, capture: bool = True,
            interactive_stdin: bool = False, echo: bool = True,
            output_tap=None, mask_output: bool = False,
            fullscreen: bool = True, tail_capture: bool = False,
            log_file=None) -> Tuple[int, str]:
        """在常驻 shell 里跑一条命令，返回 (退出码, 剥 ANSI 的干净输出)。

        capture=False（真·全屏）：丢弃捕获、out 返回 ""，但仍实时回显。
        echo=False（AI LOOK）：不实时回显（外层 display 折叠处理）。
        注入不可用时回落 run_fallback。

        tail_capture=True（无界交互会话：裸 ssh 登录/telnet/REPL）：捕获只留尾部
        环形缓冲（_TAIL_CAPTURE_CHARS），防长会话 transcript 撑爆内存；
        log_file 给定时全量输出同时落盘（本地 0600，追问时 AI 可 grep/tail
        按需拉取——双轨捕获，记忆只见尾部）。log_file 与 tail_capture 正交。

        mask_output=True（sudo/su/doas 等密码提示命令）：stdin 已转发（用户的按键能进
        pty 作密码输入），但 pty 的输出**不透明显示**（隐形渲染）——密码提示这类命令
        会把终端行规范切成无回显逐键模式，aish 侧每读一段输出就把真终端光标挪回行首，
        用户敲的密码因此不在真终端留痕（既不明码、也不星号）。命令的正常输出仍进捕获
        （剥 ANSI 后供记忆/回喂），且 echo 仍为真时实时回显。

        fullscreen=True（默认，vim/top 等真·全屏）：interactive_stdin 时进 pyte alt-screen
        内存屏渲染。fullscreen=False（ssh/telnet 等行式交互）：同样 interactive_stdin
        转发按键，但**不进内存屏**——行式输出直接回显，避免行式程序在字符网格里错位
        （macOS 上 ssh 连上后输不进/乱刷即被误当全屏所致）。

        output_tap：可选回调 fn(chunk:str)，主读循环每读到一段**原始 pty 字节**就调它。
        用于「全屏程序就绪检测」这类需要在命令运行中观察输出的场景（测试/冒烟据
        prompt marker 判断何时喂输入）——它复用主循环已读的字节流，**不要**另起线程
        去读 self._fd（两个 reader 抢同一个 master 会互相吞字节、死锁）。
        """
        self._spawn()
        if not self._available or self._fd is None:
            return self.run_fallback(command, echo=echo)
        return self._run_persistent(command, capture, interactive_stdin, echo,
                                    output_tap=output_tap, mask_output=mask_output,
                                    fullscreen=fullscreen, tail_capture=tail_capture,
                                    log_file=log_file)

    def _run_persistent(self, command: str, capture: bool,
                        interactive_stdin: bool, echo: bool,
                        output_tap=None, mask_output: bool = False,
                        fullscreen: bool = True, tail_capture: bool = False,
                        log_file=None) -> Tuple[int, str]:
        """常驻 shell 执行：写命令→按 OSC 133 切帧→收退出码。带卡死兜底。

        interactive_stdin=True（全屏命令 vim/top）：起后台线程把 aish 的 stdin 转发
        进 pty（用户按键成为全屏程序输入），同时把主进程终端设为 raw——全屏程序自己
        管 echo/行编辑，主进程 terminal 必须配合否则按键被 canonical 缓冲进不去。

        mask_output=True（sudo 密码提示，与 interactive_stdin 同开但**不**进 alt-screen）：
        stdin 照常转发，但渲染走「遮罩」而非内存屏——把 pty 输出绘到真终端行首后立刻
        把光标挪回行首，用户敲的密码因此不在真终端留痕。命令正常输出仍进捕获。
        """
        assert self._fd is not None
        # 每条命令执行前，把真终端当前尺寸刷进 pty——窗口被拖大/拖小后，常驻 shell 才知道
        # 新宽度，ls 的多栏分列、tab 对齐、以及一切按 COLUMNS 布局的输出才跟着自适应。
        # 原先只在起 shell / 全屏命令前同步（且没监听 SIGWINCH），普通命令下 ls 会按
        # 旧宽度分列而错位。_set_winsize 失败静默，对普通命令也无害，故无条件刷新。
        rows, cols = _real_tty_size()
        _set_winsize(self._fd, rows, cols)

        # 每命令重置解析器，清上一命令的帧/aid 状态（aid 从本命令首个标记重新自学习）
        self._parser = OscParser()
        self._parser.begin_command()
        captured: List[str] = []
        captured_chars = 0                     # tail_capture 的运行计数（避免每段 O(n) 求和）

        # 全量会话日志（无界交互会话双轨捕获的「全量轨」）：主循环已剥好 OSC 的可见
        # 文本按段追加，单文件封顶 _SESSION_LOG_MAX_BYTES。写盘失败静默降级（只影响
        # 追问时的深挖能力，不影响会话本身）。0600 由 config.new_session_log 建好。
        log_fh = None
        log_written = 0
        if log_file:
            try:
                log_fh = open(log_file, "a", encoding="utf-8", errors="replace")
            except OSError:
                log_fh = None

        # 全屏命令：改走「内存屏渲染」通路——pty 字节不直泼真终端，而是喂给 pyte 的
        # Screen（一块 cols×lines 内存字符网格），aish 把它差量渲染到真终端、光标永远
        # 精确。OSC 133 分帧（退出码/cwd）与 stdin 转发、raw 模式、Ctrl+C 全部保留。
        # pyte 不可用（未装）时回落旧的直泼行为，绝不让全屏命令因渲染器缺失而跑不了。
        # 内存屏（pyte alt-screen）只给真·全屏程序（vim/top）：它们重绘整个屏幕。
        # 行式交互（ssh/telnet，fullscreen=False）与密码提示（mask_output）都不进——
        # 行式输出在字符网格里会错位，导致「连上后输不进/画面乱刷」。
        overlay = None
        if interactive_stdin and not mask_output and fullscreen:
            # rows/cols 已在上面刷新过（普通/全屏命令执行前都同步了一次），这里直接用。
            try:
                from .fullscreen import FullscreenOverlay
                overlay = FullscreenOverlay(rows, cols)
                overlay.enter()
            except Exception:
                overlay = None                 # 渲染器起不来 → 直泼兜底

        # 全屏/密码提示：主进程终端 raw + stdin 转发线程（密码提示也需逐键转发进 pty）
        stop_fwd = threading.Event()
        fwd_thread = None
        old_termios = None
        if interactive_stdin:
            old_termios = self._enter_raw_stdin()
            fwd_thread = threading.Thread(
                target=self._forward_stdin, args=(stop_fwd,), daemon=True)
            fwd_thread.start()

        try:
            to_send = command
            if interactive_stdin and not fullscreen and not mask_output:
                # 行式交互（ssh/telnet/REPL，非全屏非密码遮罩）：临时开回显，否则 ssh
                # 把常驻 shell 的 -echo 传进远端 pty-req，登录成功后敲字不回显。见
                # _wrap_line_interactive 的完整说明。
                to_send = _wrap_line_interactive(command)
            os.write(self._fd, to_send.encode() + b"\n")
        except OSError:
            if overlay is not None:
                overlay.exit()
            self._teardown_fullscreen(stop_fwd, fwd_thread, old_termios)
            return self.run_fallback(command, echo=echo)

        # SIGWINCH：命令运行期间拖窗口即时生效。不装成全局常驻 handler——prompt_toolkit
        # 用 asyncio loop 的 add_signal_handler 接管 SIGWINCH、退出时 remove 成 SIG_DFL
        # （会抹掉 aish 用 signal.signal 装的 handler），所以每条命令执行前重装、结束
        # 恢复旧 handler：保证只在命令运行期间接管、绝不与输入层的 handler 抢同一个开关。
        self._overlay = overlay
        prev_winch = None
        if _SIGWINCH is not None:
            prev_winch = _signal.getsignal(_SIGWINCH)
            _signal.signal(_SIGWINCH, self._on_winch)

        deadline = time.time() + 3600          # 长命令兜底上限；正常命令远早于此
        try:
            while True:
                r, _, _ = select.select([self._fd], [], [], 0.1)
                if self._fd in r:
                    try:
                        chunk = os.read(self._fd, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    if overlay is not None:
                        # 全屏内存屏通路：原始字节喂 pyte Screen + 差量渲染，不直泼。
                        # OSC 133 控制序列会让 Screen 出几个无用脏格，但全屏程序自己
                        # 进 alt-screen 时会清屏重画覆盖掉，无害。解析器仍需喂（拿退出码）。
                        overlay.feed(chunk)
                        _, events = self._parser.feed(chunk.decode("utf-8", "replace"))
                        visible = ""
                    elif mask_output:
                        # 密码提示遮罩通路：stdin 已转发（密码进 pty），但 pty 输出不透
                        # 明显示——绘出可见文本（让用户看到 "Password:" 提示）后立刻把
                        # 光标挪回行首。密码提示期间终端是逐键模式，aish 每读一段输出就
                        # 把光标拉回行首，用户敲的密码因此不在真终端留痕（既不明码也不
                        # 星号）。正常输出仍进捕获（剥 ANSI 供记忆/回喂）。
                        visible, events = self._parser.feed(chunk.decode("utf-8", "replace"))
                        if echo and visible:
                            os.write(1, visible.encode("utf-8", "replace") + b"\r")
                        visible = ""                 # 已带遮罩写完，不走下面的普通回显
                    else:
                        visible, events = self._parser.feed(chunk.decode("utf-8", "replace"))
                    if output_tap is not None:
                        output_tap(chunk)   # 就绪检测等观察用；复用主循环字节流
                    if log_fh is not None and visible:
                        # 全量轨：按段写日志，超封顶即截断标记一次后停笔
                        if log_written < _SESSION_LOG_MAX_BYTES:
                            try:
                                log_fh.write(visible)
                                log_fh.flush()
                                log_written += len(visible)
                                if log_written >= _SESSION_LOG_MAX_BYTES:
                                    log_fh.write("\n[日志已达单文件上限，后续输出未记录]\n")
                            except OSError:
                                log_fh = None
                    if echo and visible:
                        os.write(1, visible.encode("utf-8", "replace"))
                    for kind, val in events:
                        if kind == "cwd":
                            self._cwd = str(val)          # OSC7 读回 shell 当前目录
                        elif kind == "output" and capture:
                            captured.append(str(val))
                            captured_chars += len(str(val))
                            if tail_capture and captured_chars > _TAIL_CAPTURE_CHARS * 2:
                                # 尾部环形缓冲：超两倍界即重建只留尾部（摊还 O(1)）
                                tail = "".join(captured)[-_TAIL_CAPTURE_CHARS:]
                                captured.clear()
                                captured.append(tail)
                                captured_chars = len(tail)
                    if self._parser.frame_done:
                        break
                if time.time() > deadline:
                    self.interrupt()
                    break
            self._drain_trailing_a()           # 吃掉帧尾残留的 A 标记，留给下条命令干净 IDLE
        except KeyboardInterrupt:
            # 终端直接把 SIGINT 给了 aish（边角）：转发进 pty 前台组
            self.interrupt()
        finally:
            if _SIGWINCH is not None:
                _signal.signal(_SIGWINCH, prev_winch)   # 恢复旧 handler（通常 SIG_DFL）
            self._overlay = None
            if overlay is not None:
                overlay.exit()                 # aish 主动离开 alt-screen，回提示符画面
            self._teardown_fullscreen(stop_fwd, fwd_thread, old_termios)
            if log_fh is not None:
                try:
                    log_fh.close()
                except OSError:
                    pass
        code = self._parser.exit_code if self._parser.exit_code is not None else 0
        from .prompt import _strip_ansi
        out = _strip_ansi("".join(captured)) if capture else ""
        if tail_capture and len(out) > _TAIL_CAPTURE_CHARS:
            out = out[-_TAIL_CAPTURE_CHARS:]
        return code, out

    def _on_winch(self, signum, frame) -> None:
        """SIGWINCH handler：命令运行期间把真终端新尺寸写进 pty + 全屏内存屏同步 resize。

        只做两件安全的小事：_set_winsize（TIOCSWINSZ，内核转 SIGWINCH 给 pty 前台进程
        vim/top/ssh 自行重排）+ overlay.resize（调 pyte Screen.resize）。handler 在主
        线程、于 select 被信号打断时执行，与读循环同线程，不会与 overlay.feed 真正并发
        重入；即便撞上也只是下一帧重绘，不崩。装/卸见 _run_persistent。
        """
        if self._fd is None:
            return
        rows, cols = _real_tty_size()
        _set_winsize(self._fd, rows, cols)
        if self._overlay is not None:
            self._overlay.resize(rows, cols)

    # ---- 全屏：stdin 转发 + 主进程终端 raw ----

    def _enter_raw_stdin(self):
        """把主进程终端(fd 0)设为 raw，返回原 termios 供恢复。非 TTY 返回 None。

        关键点：tty.setraw 会连 OPOST（输出后处理）一起关掉——那会让远端发来的裸
        \\n 不再翻成 \\r\\n，交互程序退出时的清屏换行（screen/tmux 结束会滚一屏空行）
        被画成「光标只下移不回车」的错位。键盘转发只需要关 ECHO（别重复回显）和
        ICANON（逐键转发、别等回车），不需要关 OPOST，故 setraw 后把 OPOST+ONLCR
        重新打开：输出照常翻译换行，输入侧 raw 语义不变。
        """
        try:
            import termios, tty
            if not os.isatty(0):
                return None
            old = termios.tcgetattr(0)
            tty.setraw(0)
            attrs = termios.tcgetattr(0)
            attrs[1] |= termios.OPOST | termios.ONLCR   # 恢复输出后处理（\\n → \\r\\n）
            termios.tcsetattr(0, termios.TCSANOW, attrs)
            return old
        except Exception:
            return None

    def _forward_stdin(self, stop: "threading.Event") -> None:
        """后台线程：把 aish stdin(fd 0)的字节转发进常驻 shell 的 pty master。

        全屏程序（vim/top）的按键来源。命令结束（stop 置位）即退出——select 带超时
        轮询 stop，不长期占住 fd 0，否则会吃掉下一条命令的输入。
        """
        if self._fd is None:
            return
        while not stop.is_set():
            try:
                r, _, _ = select.select([0], [], [], 0.1)
                if 0 in r:
                    data = os.read(0, 1024)
                    if not data:
                        break
                    os.write(self._fd, data)
            except OSError:
                break

    def _teardown_fullscreen(self, stop, thread, old_termios) -> None:
        """全屏命令结束：停转发线程、恢复主进程终端、幂等兜底。"""
        if thread is not None:
            stop.set()
            thread.join(timeout=0.5)
        if old_termios is not None:
            try:
                import termios
                termios.tcsetattr(0, termios.TCSADRAIN, old_termios)
            except Exception:
                pass
        if thread is not None:
            from .prompt import _terminal_safety_net
            _terminal_safety_net()             # 幂等兜底：防全屏程序留 alt-screen 残局

    def _drain_trailing_a(self, window: float = 0.15) -> None:
        """命令帧 D 收齐后，pty 里还跟着一个 A 标记（下一 prompt 开始）。把它也读掉，
        否则下条命令会先读到这个残留 A、aid 自学习学错，把真命令的 C/D 全忽略而卡死。
        短窗口内读尽残留字节即可（A 紧跟 D，几乎立即到）。"""
        if self._fd is None:
            return
        end = time.time() + window
        while time.time() < end:
            r, _, _ = select.select([self._fd], [], [], 0.05)
            if self._fd in r:
                try:
                    chunk = os.read(self._fd, 65536)
                    if not chunk:
                        break
                except OSError:
                    break
                # 尾帧字节别白吞：D 之后、A 之前可能夹一个 OSC7（cd 后的真实 cwd，
                # 实测 bash 顺序正是 D→OSC7→A）。feed 给解析器接 cwd 事件（不回显），
                # 否则 cd 一条无输出命令后 backend.cwd 停在旧目录（bash 下必现）。
                _, events = self._parser.feed(chunk.decode("utf-8", "replace"))
                for kind, val in events:
                    if kind == "cwd":
                        self._cwd = str(val)
            else:
                break

    def run_fallback(self, command: str, echo: bool = True) -> Tuple[int, str]:
        """降级模式：每条命令 sh -c 独立 pty（=旧行为，无状态）。复用 prompt 的实现。"""
        from .prompt import run_captured_tty
        return run_captured_tty(command)

    def interrupt(self) -> None:
        """向常驻 shell 的前台进程组发 SIGINT（卡死/中断兜底）。"""
        if self._pid is None:
            return
        try:
            os.killpg(os.getpgid(self._pid), _signal.SIGINT)
        except (OSError, ProcessLookupError):
            try:
                os.kill(self._pid, _signal.SIGINT)
            except OSError:
                pass

    def _child_alive(self) -> bool:
        """shell 子进程是否还活着（含僵尸——僵尸是「死了但没收尸」，不算真正退净）。"""
        if self._pid is None:
            return False
        try:
            done, _ = os.waitpid(self._pid, os.WNOHANG)
        except OSError:
            return False                      # 不存在/已被收 → 退净
        if done:
            return False                      # 刚刚被这次 waitpid 收掉 → 退净
        return True                           # 仍在运行（或本轮没收到的僵尸）

    def _terminate_child(self) -> None:
        """先把 shell 子进程正当终止掉：exit → SIGHUP → SIGKILL 逐级升级，直到它真死。

        正确顺序是「先终止子进程、主进程再收尾」，而不是主进程干等一个没被要求退出的
        子进程（旧的 waitpid(pid,0) 就是后者：子进程没退，主进程永远等，Ctrl+D 卡死）。
        只在「确认它还活着」时才升级信号，绝不无缘无故强杀。
        """
        if self._pid is None:
            return
        # 1) 最体面：往 pty 写 exit，让 shell 自己退
        if self._fd is not None:
            try:
                os.write(self._fd, b"exit\n")
            except OSError:
                pass
        deadline = time.time() + 0.5
        while time.time() < deadline and self._child_alive():
            time.sleep(0.02)
        # 2) 还活着：发 SIGHUP（pty 挂断——关终端时 shell 本该收到的那一下）
        if self._child_alive():
            try:
                os.kill(self._pid, _signal.SIGHUP)
            except OSError:
                pass
            deadline = time.time() + 0.4
            while time.time() < deadline and self._child_alive():
                time.sleep(0.02)
        # 3) 仍活着（如跑过 sudo 后 pty 状态异常收不到挂断）：才 SIGKILL 兜底强杀
        if self._child_alive():
            try:
                os.kill(self._pid, _signal.SIGKILL)
            except OSError:
                pass
            deadline = time.time() + 0.3
            while time.time() < deadline and self._child_alive():
                time.sleep(0.02)

    def close(self) -> None:
        """先终止子进程（exit→SIGHUP→SIGKILL，确认其真死），主进程再收尾关 pty。

        修复 Ctrl+D 退不出：旧实现发 exit 后就 os.waitpid(pid, 0) 无限等——但 exit 在
        注入的非交互环境（unsetopt zle / stty -echo / ZDOTDIR 临时 rc）下不一定让 shell
        退出，子进程一直活着，主进程便永久卡死在 waitpid。现在先把子进程正当终止
        （确认它真死，必要时才升级信号），主进程再收尾，绝不无限等一个没退的子进程。

        用 _spawn_lock 与后台预热的 _spawn 串行化：堵掉「启动 2.3s 内就退出」时 close
        与 _spawn_locked 并发触碰 _pid/_fd/_tmp_paths 的竞态（临时 rc 泄漏 / fd 泄漏）。
        代价：这个极端边角下退出最多等 spawn 跑完（~2.3s）；正常退出锁无争用、零延迟。
        """
        with self._spawn_lock:
            self._close_locked()

    def _close_locked(self) -> None:
        """close 主体（调用方须已持有 _spawn_lock）。"""
        self._terminate_child()
        self._pid = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        # 清掉 spawn 产生的临时 rc（zsh 的 ZDOTDIR 目录 / bash 的 .bashrc 文件）
        for p in self._tmp_paths:
            try:
                if os.path.isdir(p):
                    import shutil
                    shutil.rmtree(p, ignore_errors=True)
                elif os.path.exists(p):
                    os.unlink(p)
            except OSError:
                pass
        self._tmp_paths.clear()


# ---- 模块级便捷接口（供 executor 调，测试可 patch）----

# 双轨捕获的两个界：
#   尾部环形缓冲——无界交互会话（裸 ssh 登录等）进记忆的输出上限，防长会话撑爆内存；
#   会话日志单文件上限——全量落盘也不能无限写（防磁盘被打爆），超过即截断并标记。
_TAIL_CAPTURE_CHARS = 8192
_SESSION_LOG_MAX_BYTES = 4 * 1024 * 1024


def run_persistent(command: str, capture: bool = True,
                   interactive_stdin: bool = False, echo: bool = True,
                   mask_output: bool = False, fullscreen: bool = True,
                   tail_capture: bool = False,
                   log_file=None) -> Tuple[int, str]:
    return ShellBackend.get().run(command, capture, interactive_stdin, echo,
                                  mask_output=mask_output, fullscreen=fullscreen,
                                  tail_capture=tail_capture, log_file=log_file)


def backend_cwd() -> str:
    return ShellBackend.get().cwd


def prewarm() -> None:
    """后台预热常驻 shell：一次性把 spawn + 握手做完，供 REPL 启动时丢进 daemon 线程，
    把「source ~/.zshrc + 握手」的 ~2s 启动成本从第一条命令挪到后台（用户敲第一条
    命令的几秒里 shell 已就绪）。幂等 + 失败静默——预热只是优化，不影响正确性。

    注意：这里会在非主线程里 forkpty（多线程进程 fork）。子进程 fork 后立即 exec
    zsh/bash、不触碰任何 Python 锁（只做 os.environ 赋值 + execvp），死锁风险可忽略；
    Python 会对此发 DeprecationWarning（默认对用户不可见，仅测试/告警模式可见）。
    """
    try:
        ShellBackend.get()._spawn()
    except Exception:
        pass


# ---- 词法解析：这个词在这个 shell 里到底是什么（三层递进的第一层）----

# 短命缓存：同一会话内 word → 类别。别名在会话中改变是低频，缓存可接受；
# 起一次常驻 shell 往返虽快，但每个候选词都问一遍仍属浪费。
_RESOLVE_CACHE: dict = {}

# whence -w 输出的「word: 类别」里我们认的类别 → 归一化。
# zsh: alias / builtin / function / command / hashed / reserved / none
_WHENCE_KINDS = ("alias", "builtin", "function", "command", "reserved")


def resolve_in_shell(word: str) -> str:
    """查一个词在常驻 shell（已加载用户 zshrc）里的身份。

    返回 "alias" | "function" | "builtin" | "command" | "reserved" | "none"。
    这是三层递进路由的第一层：主进程的非交互 which 永远看不到别名/函数，
    只有常驻 shell 知道你环境里这个词到底是什么——shell 级终端的「认识你」正由此而来。

    实现：常驻 shell 里跑 `whence -w -- word`（zsh），解析 `word: 类别`。
    后端不可用/未启动/超时/解析失败一律返回 "none"（保守——宁可落到后续
    包管理器/未定义判定，不误判成已存在而直通）。
    """
    word = (word or "").strip()
    if not word:
        return "none"
    if word in _RESOLVE_CACHE:
        return _RESOLVE_CACHE[word]

    kind = "none"
    try:
        # 直接用模块级 run_persistent：内部惰性 spawn（首调即起后端），无需预先 available。
        kind_zsh = ShellBackend.get()._shell_kind != "bash"
        # zsh 用 whence -w（输出 "word: kind"）；bash 用 type（输出 "word is ..." 描述句）。
        # 不用 bash 的 type -t：它输出裸类别但不稳定区分「无定义」，且别名需 expand_aliases。
        # 前导空格：配 HIST_IGNORE_SPACE/ignorespace，解析命令不进内存历史。
        cmd = (f" whence -w -- {word}" if kind_zsh
               else f" type -- {word} 2>&1")
        code, out = run_persistent(cmd, capture=True, echo=False)
        if out:
            kind = _parse_whence(word, out, "zsh" if kind_zsh else "bash")
    except Exception:
        kind = "none"

    _RESOLVE_CACHE[word] = kind
    return kind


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


def resolve_cache_clear() -> None:
    """清掉解析缓存（测试用；或会话中用户改了别名后手动刷新）。"""
    _RESOLVE_CACHE.clear()


def rehash_shell() -> None:
    """让常驻 shell 重建命令哈希（rehash / hash -r），使新装的命令本会话立即可用。

    brew 刚装完一个包，常驻 shell 的 PATH 哈希还是旧的——不 rehash 的话，本会话里
    敲新命令仍是 not found（得重启 aish 才行）。同时清掉解析缓存：新命令/新别名
    装进来后，之前缓存的「none」已过时。
    后端不可用/失败静默——这是增强，不能因此中断安装引导。
    """
    resolve_cache_clear()
    try:
        kind_zsh = ShellBackend.get()._shell_kind != "bash"
        run_persistent("rehash" if kind_zsh else "hash -r", capture=True, echo=False)
    except Exception:
        pass


# ============================================================================
# 平台分派：POSIX 用本文件的 PosixShellBackend，Windows 用 shell_backend_win 的
# WindowsShellBackend（ConPTY 常驻 pwsh）。放在文件**末尾**：shell_backend_win 依赖
# 本文件的 OscParser（纯逻辑），只能在本文件所有符号定义完毕后导入，避免循环导入。
#
# 外部一律 `from .shell_backend import ShellBackend / resolve_in_shell / rehash_shell`，
# 经此分派拿到正确实现。run_persistent / backend_cwd / prewarm 通过模块级 ShellBackend
# 的运行时查找自动跟随（Python 函数体里的全局名在调用时解析）。
# ============================================================================
import sys as _sys

if _sys.platform == "win32":
    from .shell_backend_win import (
        WindowsShellBackend,
        resolve_in_shell as _resolve_in_shell_win,
        rehash_shell as _rehash_shell_win,
    )
    ShellBackend = WindowsShellBackend
    # 覆盖模块级函数：agent/router 以 `from .shell_backend import resolve_in_shell`
    # 惰性导入，运行时取到的是这里覆盖后的 Windows 实现（Get-Command 解析，非 whence/type）。
    resolve_in_shell = _resolve_in_shell_win
    rehash_shell = _rehash_shell_win
else:
    ShellBackend = PosixShellBackend
