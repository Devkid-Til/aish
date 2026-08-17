"""执行模块：运行 shell 命令，并对 AI 生成的命令做风险分级 + 确认。

另含「命令未安装」处理：
  - run_captured：捕获输出执行，用于检测 command not found
  - detect_pkg_manager：识别系统包管理器（brew/apt/dnf/yum/pacman）
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from enum import Enum
from typing import Optional, Tuple

from .context import which_real
from .platform.posix.commands import (
    DANGEROUS_PATTERNS as _POSIX_DANGEROUS_PATTERNS,
    SAFE_COMMANDS as _POSIX_SAFE_COMMANDS,
)
from .platform.windows.commands import (
    DANGEROUS_PATTERNS as _WIN_DANGEROUS_PATTERNS,
    SAFE_COMMANDS as _WIN_SAFE_COMMANDS,
    missing_command_windows,
)
from .platform.posix.packages import PKG_MANAGERS as _POSIX_PKG_MANAGERS
from .platform.windows.packages import PKG_MANAGERS as _WIN_PKG_MANAGERS


def _ask(prompt: str) -> Optional[str]:
    """统一的用户输入：优雅处理 Ctrl+C / Ctrl+D。

    返回 None 表示用户中断（取消）；否则返回输入文本（已 strip）。
    中断时不抛栈，只换行，由调用方决定如何收尾。
    走 input 模块的 ask（prompt_toolkit），不带幽灵建议/补全，干净确认。
    """
    from .input import ask
    return ask(prompt)


class Risk(Enum):
    SAFE = "safe"          # 只读操作：ls, cat, df, ps...
    WRITE = "write"        # 写入/修改：cp, mv, mkdir, git commit...
    DANGEROUS = "danger"   # 高危：rm -rf, dd, mkfs, 删库, fork bomb...


# 高危命令特征（POSIX 部分在 platform/posix/commands.py，Windows 部分在 platform/windows/commands.py）
_DANGEROUS_PATTERNS = _POSIX_DANGEROUS_PATTERNS + _WIN_DANGEROUS_PATTERNS

# 只读安全命令白名单（首词匹配）。
# 注意：绝不能包含「命令包装器」（env/xargs/nice/stdbuf/timeout/nohup/watch/sudo...）——
# 它们的"首词"不代表真实命令，`env sh` 的首词是 env 但跑的是 sh。
_SAFE_COMMANDS = _POSIX_SAFE_COMMANDS | _WIN_SAFE_COMMANDS

# 命令包装器：首词是个"运行别的命令"的壳。对其分级必须剥掉壳、取真实命令重新判。
# 否则 `env sh`、`xargs rm` 会因壳被判只读而漏过。sudo 同理：sudo vim 的真身是 vim。
_WRAPPERS = {"env", "xargs", "nice", "stdbuf", "timeout", "nohup", "watch", "time", "command", "exec", "sudo", "doas"}

# 即便首词是只读命令，出现这些元字符/写标志也意味着可能有副作用，
# 此时绝不能判 SAFE（否则 LOOK 会把 "find . -delete"、"cat x > y"、
# "ls `rm -rf ~`" 这类当成纯只读而自动执行）。判 SAFE 前先挡掉它们。
# 注意：管道 | 不在此列——它由 assess_risk 拆段逐段判只读（见下），
# 以便 history|tail、ps|grep 这类纯只读管道不被误伤。
#
# 判这些元字符前会先做 shell 词法分析（_shell_level_chars），只看「非引号包裹」
# 那部分——否则 echo "R&D"、grep "a&b" 这类引号内的 & 会被误伤成 WRITE（r2 发现）。
_WRITE_METACHARS = (">", "<", ";", "&&", "||", "`", "$(", "&")

# 「写标志」分两类，区别在于是否按命令归属：
# 1) _WRITE_FLAGS_ANY：对任何命令都无歧义地表写/执行，见到就 WRITE
#    （find 的 -delete/-exec/-fprintf，git 的 -D/--hard/--force 等）。
# 2) _WRITE_FLAGS_BY_CMD：短标志含义随命令而定，只在「该命令里它确实表写」时才算。
#    -w 在 grep 里是整词匹配（只读）、在 wc 里是数词数（只读），但在许多工具里表
#    写文件/写模式——若把 -w 全局禁，grep -w / wc -w 这类高频只读命令会被误伤（r2）。
#    所以 -w 只对「已知它表写」的命令判 WRITE，其余命令的 -w 不算写标志。
_WRITE_FLAGS_ANY = (
    "-delete", "--delete", "-exec", "-execdir",   # find 的「执行命令」标志
    "-ok", "-okdir",                               # find 的交互式执行（同 -exec 攻击面）
    "-fprintf", "-fprint", "-fprint0", "-fls",     # find 的「写文件」标志
    "--write",                                     # 明确的长写标志（无歧义）
    "-D",                                          # git branch -D 强删分支（大写，短且危险）
    "--hard",                                      # git reset --hard
    "--force",                                     # git push --force 等
)
# -w 在这些命令里表「写/覆盖」，故这些命令带 -w 时判 WRITE。
# 不在表里的命令（grep/wc/tail 等）的 -w 不算写标志——保守但不误伤只读。
_W_FLAGS_WRITE_FOR = {
    # 例：某些下载/打包/文本处理工具的 -w 是写文件。按需扩充。
    "curl", "wget", "tar", "sed", "awk", "dd", "tee",
}
_WRITE_FLAGS_BY_CMD = {"-w": _W_FLAGS_WRITE_FOR}

# git 只读子命令前缀（命中这些才谈得上只读），但命中后仍要确认没有写标志。
# 用「前缀 + 词边界」匹配。注意 stash 只放行「stash list」这种纯查看，
# stash pop/apply/drop 会改工作区/删 stash，不在此列。
_GIT_READONLY_PREFIXES = ("status", "log", "diff", "show", "branch", "remote",
                          "ls-files", "rev-parse", "blame", "stash list")


def _shell_metachars(cmd: str) -> set:
    """提取命令里「shell 层面」（引号外）的元字符/操作符集合。

    用 shlex 的 punctuation_chars 把 > & ; | ( ) 等操作符独立成 token；
    被引号包裹的字符串会成为带引号的一个整体 token（如 '"R&D"'），其内部的
    & > | 不会独立成操作符 token，自然不会出现在结果里——这正是「引号感知」。

    只收集「纯操作符 token」（整个 token 就是操作符），因此：
      cat x > y      → {'>'}          真重定向，捕获
      cmd &          → {'&'}          真后台，捕获
      ls && rm x     → {'&&'}         真连接，捕获
      echo "R&D"     → {}             & 在引号内，不捕获（字符串字面量）
      grep "a|b" f   → {}             | 在引号内，不当管道
      echo $(date)   → {'$', '(', ')'} 命令替换，捕获（保守判 WRITE）
    解析失败（引号未闭合等）→ 返回全体元字符，保守兜底（宁可误判 WRITE 不漏判）。
    """
    try:
        lexer = shlex.shlex(cmd, posix=False, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return set(_WRITE_METACHARS) | {"|", "$("}
    meta = set()
    for t in tokens:
        # 整个 token 由操作符字符构成 → shell 层面的操作符
        if t and all(ch in "><;&|`$()|" for ch in t):
            meta.add(t)
        # $( 命令替换：$ 与 ( 可能分开成两个 token，单独捕获 $ 再配 ( 判断
        elif t == "$" or t.startswith("$"):
            meta.add("$")
    # 反引号命令替换：shlex 的 punctuation_chars 不含反引号，posix=False 下
    # `hostname` 可能整段留在一个 token 里而不独立成操作符。命令替换能藏
    # `rm -rf ~`，必须保守捕获——只要 shell 层面（任一 token）含反引号即算。
    # （引号内反引号在 posix=False 下仍在带引号的 token 里，这里 substring 检查
    #   会连引号内的一起算——保守方向，可接受：宁可把 echo "`x`" 误判 WRITE。）
    if any("`" in t for t in tokens):
        meta.add("`")
    return meta


def _split_pipeline(cmd: str) -> "list[str] | None":
    """按「shell 层面」（引号外）的管道符 | 把命令拆成各段。

    引号内的 |（grep "a|b"）不拆。返回 None 表示没有管道。
    实现：逐段累积 token，遇纯 | 操作符（非 || ）切分。段内容用去引号后的
    token 重拼——引号内字符串不影响该段命令的风险面（风险由命令名+标志决定）。
    """
    try:
        lexer = shlex.shlex(cmd, posix=False, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return [cmd]                    # 解析失败 → 当单段保守处理
    if not any(t == "|" for t in tokens):
        return None                     # 无 shell 层面的管道
    segs, cur = [], []
    for t in tokens:
        if t == "|":
            segs.append(" ".join(cur)); cur = []
        else:
            cur.append(t)
    segs.append(" ".join(cur))
    return segs


def _unwrap(tokens: list) -> list:
    """剥掉命令包装器与「VAR=值」前缀，返回真实命令的 tokens。

    例：['env', 'FOO=1', 'sh', '-i'] → ['sh', '-i']；['nice', '-n', '5', 'rm', 'x'] → ['rm', 'x']。
    只剥一层已知包装器；剥不出真实命令时原样返回。
    """
    if not tokens or tokens[0] not in _WRAPPERS:
        return tokens
    rest = tokens[1:]
    # 跳过包装器自身的选项（-i / -n 5 / -- 等）与 VAR=val 赋值
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "--":
            i += 1
            break
        if t.startswith("-"):
            # 有的选项带值（如 nice -n 5、timeout 10）：-n/-t 后跟一个非选项值则一并跳过
            if t in ("-n", "-t", "-s", "-u", "-g") and i + 1 < len(rest):
                i += 2
            else:
                i += 1
            continue
        if "=" in t and not t.startswith("="):
            i += 1
            continue
        break
    return rest[i:] if i < len(rest) else tokens


def assess_risk(command: str) -> Risk:
    """对一条命令做风险分级。

    判定顺序：高危模式 → DANGEROUS；
    含管道 → 拆段，每段递归判，全 SAFE 才 SAFE（任一段非只读则 WRITE）；
    剥掉命令包装器（env/nice/xargs…）取真实命令；
    含写元字符/写标志 → 至多 WRITE（绝不 SAFE）；
    纯只读首词 + 干净参数 → SAFE；其余 → WRITE。
    """
    cmd = command.strip()

    for pattern in _DANGEROUS_PATTERNS:
        if re.search(pattern, cmd, re.IGNORECASE):
            return Risk.DANGEROUS

    # 含管道：拆段逐段递归判。每段都是独立的命令，全 SAFE 则整条管道 SAFE。
    # history|tail、ps aux|grep py 这类纯只读管道因此不误判 WRITE；
    # cat x|sh、cat x|tee f 因 sh/tee 不在只读表，对应段判 WRITE → 整条 WRITE。
    # 只在「shell 层面」（引号外）的 | 才拆段——grep "a|b" 的 | 是字符串字面量，
    # 拆了会把后半截 "b" 当命令误判（r2 引号感知修复）。
    pipe_segs = _split_pipeline(cmd)
    if pipe_segs is not None:
        segs = [s for s in (s.strip() for s in pipe_segs) if s]
        if not segs:
            return Risk.WRITE             # 空段（如 "ls |"）异常，保守兜底
        risks = [assess_risk(s) for s in segs]
        return Risk.SAFE if all(r == Risk.SAFE for r in risks) else Risk.WRITE

    # 剥掉命令包装器取真实命令（env sh → sh），否则壳会骗过只读首词判定
    tokens = _unwrap(cmd.split())
    real_cmd = " ".join(tokens)
    first = tokens[0] if tokens else ""

    # shell 层面（引号外）的元字符：> < ; && || & ` $( 等。
    # 引号内的 & > | 只是字符串内容，不算（echo "R&D" / grep "a>b" 不误伤）。
    meta = _shell_metachars(cmd)
    has_meta = bool(meta)                 # 提取到任一 shell 操作符即保守判 WRITE

    # 写标志分两类：无歧义的（任何命令见到都算）+ 按命令归属的（如 -w）。
    has_write_flag = any(t in _WRITE_FLAGS_ANY for t in tokens[1:])
    if not has_write_flag:
        for flag, cmds in _WRITE_FLAGS_BY_CMD.items():
            if flag in tokens[1:] and first in cmds:
                has_write_flag = True
                break
    if has_meta or has_write_flag:
        return Risk.WRITE

    if first in _SAFE_COMMANDS:
        return Risk.SAFE
    # 命中只读复合前缀（"git status"/"kubectl get" 这类），用剥壳后的真实命令比。
    if any(real_cmd.startswith(s) for s in _SAFE_COMMANDS if " " in s):
        return Risk.SAFE
    # git 只读子命令接线（r2 修复死代码）：git remote -v / stash list / blame 等。
    # 前缀 + 词边界：子命令恰好等于前缀，或紧随其后是空格，避免误命中。
    # 写标志（-D/--hard/--force）已在上面拦截，这里只放纯只读形态。
    # 注意「git remote」只放 -v/无参（列出）；remote add/rename/remove 写配置，不放。
    if first == "git":
        sub = real_cmd[len("git"):].strip()
        for p in _GIT_READONLY_PREFIXES:
            if sub == p or sub.startswith(p + " "):
                # remote 特例：只有「remote」或「remote -v」是只读列出，
                # remote add/rename/remove/set-url 都写配置，排除。
                if p == "remote" and sub != "remote" and sub != "remote -v":
                    break
                return Risk.SAFE

    return Risk.WRITE


def run_command(command: str) -> int:
    """用当前 shell 执行命令，返回退出码。输出直接走终端。

    Ctrl+C 中断命令时返回 130（128+SIGINT，shell 惯例），不抛栈。
    """
    # 用 shell=True 让用户可以用管道、重定向等；继承当前终端的 stdin/stdout/stderr
    try:
        completed = subprocess.run(command, shell=True)
        return completed.returncode
    except KeyboardInterrupt:
        print()
        return 130


# 真·全屏程序：进 alt-screen、按光标定位重绘整个屏幕（vim/top/less…）。
# 它们配进 pyte 内存屏渲染（aish 差量重绘、光标精确）。
_FULLSCREEN_COMMANDS = {
    "top", "htop", "btop", "atop", "glances",       # 进程监控（全屏刷新）
    "vi", "vim", "nvim", "nano", "emacs", "pico",   # 编辑器
    "less", "more", "most",                          # 分页器（aish 自己有 /o 分页）
    "man", "info",                                   # 文档查看（默认走分页器）
    "screen", "tmux",                                # 终端复用器
    "watch",                                         # 周期性全屏刷新
    "python", "python3", "node", "irb", "lua",       # 无参时是交互 REPL
    "mysql", "psql", "sqlite3", "redis-cli", "mongo",  # 数据库交互客户端
}

# 行式交互命令：逐行输入/输出、需要把用户按键转发进 pty，但**不是全屏**——
# 它们不进 alt-screen、不按光标重绘，而是像普通 shell 会话一样一行行走。
# 典型：ssh/telnet/sftp（host-key 提问 yes/no、密码提示、登录后的远端 shell 全是行式）。
# 这类若被误当全屏塞进 pyte 内存屏，行式输出与用户输入在字符网格里错位，
# 表现为「连上后输不进/画面乱刷」（macOS 上 ssh 卡死即此）。
# 故单独成类：interactive_stdin=True（转发按键）+ 直接回显，但不进 alt-screen 内存屏。
_LINE_INTERACTIVE_COMMANDS = {
    "ssh", "telnet", "mosh", "sftp", "ftp",          # 交互式远程会话（行式）
    "python", "python3", "node", "irb", "lua",       # 无参交互 REPL（行式）
    "mysql", "psql", "sqlite3", "redis-cli", "mongo",  # 数据库交互客户端（行式）
    "su",                                            # 切换用户的交互 shell
}


def is_fullscreen_command(command: str) -> bool:
    """判断命令是否是真·全屏（vim/top/less…），该进 pyte 内存屏渲染。

    全屏 → capture=False（丢弃 alt-screen 涂鸦）+ interactive_stdin=True + 内存屏渲染。
    剥掉 sudo 等包装器取真实命令再判；python/node 仅无参时算交互 REPL（且算行式，
    见 is_line_interactive_command——REPL 逐行交互，不该进 alt-screen 内存屏）。
    """
    tokens = _unwrap(command.strip().split())
    if not tokens:
        return False
    first = tokens[0]
    # python/node 等无参 REPL 归为行式交互，不算全屏（不进内存屏）
    if first in ("python", "python3", "node", "irb", "lua"):
        return False
    return first in _FULLSCREEN_COMMANDS


def is_line_interactive_command(command: str) -> bool:
    """判断命令是否需要**行式 stdin 转发**（ssh/telnet/REPL…），但不进内存屏。

    与 is_fullscreen_command 互补：全屏重绘整个屏幕（进 pyte 内存屏），
    行式只是逐行读写（直接回显 + stdin 转发）。命中 → interactive_stdin=True、
    不进 alt-screen。剥掉包装器取真实命令；python/node 仅无参时是交互 REPL。

    注意这里**只判「要不要转发按键」**，不判捕获策略——批处理 ssh
    （`ssh host 'cmd'`）也算行式（密码/host-key 提示需要按键能进 pty，
    ssh 从 /dev/tty 读密码，stdin 不转发会永久挂起）。捕获策略看
    is_unbounded_session_command。
    """
    tokens = _unwrap(command.strip().split())
    if not tokens:
        return False
    first = tokens[0]
    if first in ("python", "python3", "node", "irb", "lua"):
        return len(tokens) == 1                 # 仅无参才是交互 REPL
    return first in _LINE_INTERACTIVE_COMMANDS


def is_unbounded_session_command(command: str) -> bool:
    """判断命令是否是「无自然终点的真交互会话」（裸 ssh 登录、telnet、REPL…）。

    与 is_line_interactive_command 的差别就在 ssh：`ssh host 'cmd'` 是**批处理**
    （有终点、输出有限、从不进交互）→ False，走正常全量捕获；裸 `ssh host`
    （登录 shell）→ True，走「尾部环形缓冲进记忆 + 全量会话日志落盘」双轨。
    不分这两者会让 ? 诊断对批处理 ssh 的快速失败（Could not resolve /
    Permission denied）完全失明（真机惨案）。
    """
    tokens = _unwrap(command.strip().split())
    if not tokens:
        return False
    first = tokens[0]
    if first in ("python", "python3", "node", "irb", "lua"):
        return len(tokens) == 1                 # 仅无参 REPL 才是无界会话
    if first == "ssh":
        return not _ssh_has_remote_command(tokens)
    return first in _LINE_INTERACTIVE_COMMANDS


# ssh 家族里「会向用户索要输入但**有自然终点**」的命令：host-key 确认 / 密码 / 口令都
# 需要把用户按键转发进 pty（否则命令永久挂起等输入、且 `_show_running` 计时一直走），
# 但它们拷完/装完即退、不是无界会话——故**单独一类**，只驱动 stdin 转发 + 实时回显，
# 不进 is_unbounded_session_command（那会误建会话日志 + 尾部环形缓冲，把长输出截断）。
_PROMPT_INTERACTIVE_COMMANDS = {"scp", "rsync", "ssh-copy-id", "ssh-add", "sshfs"}


def needs_stdin_forwarding(command: str) -> bool:
    """命令是否需要把用户按键转发进 pty：行式交互（ssh/telnet/REPL/su）+ ssh 家族索输入命令。

    与 is_line_interactive_command 的差别：本函数额外覆盖 _PROMPT_INTERACTIVE_COMMANDS
    （scp/rsync/ssh-copy-id/ssh-add/sshfs）——它们不是无界会话，但同样会向用户索要
    host-key/密码/口令，stdin 不转发就会挂死等输入。供 run_captured 判断「要不要
    interactive_stdin + 实时回显」，不参与 is_unbounded_session_command 的判定。
    """
    if is_line_interactive_command(command):
        return True
    tokens = _unwrap(command.strip().split())
    if not tokens:
        return False
    return tokens[0] in _PROMPT_INTERACTIVE_COMMANDS


# ssh 的「值旗标」（后跟一个独立参数的选项）——解析「host 之后还有没有远程命令」
# 时要连值一起跳过。连体形式（-p2222）不在此列：直接整词跳过即可。
_SSH_VALUE_FLAGS = {"-B", "-b", "-c", "-D", "-E", "-F", "-I", "-i", "-J",
                    "-L", "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S",
                    "-W", "-w"}


def _ssh_has_remote_command(tokens: list) -> bool:
    """ssh 参数里「host 之后还有非旗标词」→ 批处理（ssh host 'cmd'），非无界会话。

    跳过旗标（值旗标连值一起跳），第一个非旗标词是 host；其后还有词即远程命令。
    保守：认不出（没有 host / 全是旗标）→ False（按无界会话处理，是安全侧——
    顶多全量日志多记一点，反过来才会让批处理丢捕获）。
    """
    args = tokens[1:]
    i = 0
    host_seen = False
    while i < len(args):
        t = args[i]
        if t == "--":
            i += 1
            continue
        if t.startswith("-") and not host_seen:
            i += 2 if t in _SSH_VALUE_FLAGS else 1
            continue
        if host_seen:
            return True                          # host 之后还有词 → 远程命令
        host_seen = True
        i += 1
    return False


# 会触发「交互式密码提示」的命令：首词是 sudo/su/doas，或经这些包装器套了别的命令。
# 它们不在全屏名单里（不接管整个屏幕），但会从 pty 读密码——必须把用户按键转发进 pty，
# 否则密码输不进、还会被 pty echo 显示成明码。与全屏的区别是渲染：密码提示走遮罩
# （绘出提示后光标挪回行首），不进 alt-screen 内存屏。
_PRIV_PROMPT_WRAPPERS = {"sudo", "su", "doas"}


def needs_password_prompt(command: str) -> bool:
    """判断命令是否可能触发交互式密码提示（sudo/su/doas…）。

    与 is_fullscreen_command 互补：全屏取真实命令（剥包装器）判断，本判断看**首词**
    是不是提权包装器。命中 → 执行时 interactive_stdin=True（按键转发进 pty 作密码
    输入）+ mask_output=True（不透明显示，密码不在真终端留痕）。宁可误判（sudo -n
    无密码时遮罩只是少几行回显，输出仍在）也不漏判（漏了密码就明码+输不进）。
    """
    tokens = command.strip().split()
    if not tokens:
        return False
    return tokens[0] in _PRIV_PROMPT_WRAPPERS


def _show_running():
    """静默捕获（display 非空、非交互）时长命令的运行指示：后台线程显示「⏳ 正在执行… Ns」。

    返回 finish() 函数：停线程 + 清掉这一行。目的：安装类长命令（winget/brew 装包）
    在 echo=False 时毫无输出，用户会误以为卡死；给个实时耗时提示。
    """
    import sys
    import threading
    import time
    stop = threading.Event()
    start = time.time()

    def _tick():
        while not stop.is_set():
            elapsed = int(time.time() - start)
            # 走 sys.stdout（随 print 的编码路径）而非 os.write(1, utf-8)：os.write 写原始
            # 字节、绕过编码层，中文 Windows 的 GBK 控制台会把 UTF-8 字节当 GBK 读 → 乱码。
            sys.stdout.write(f"\r\x1b[K⏳ 正在执行… {elapsed}s")
            sys.stdout.flush()
            stop.wait(0.2)

    t = threading.Thread(target=_tick, daemon=True)
    t.start()

    def _finish():
        stop.set()
        t.join(timeout=0.5)
        sys.stdout.write("\r\x1b[K")   # 清掉指示行，接后续结果/折叠摘要
        sys.stdout.flush()

    return _finish


def run_captured(command: str, display=None, use_tty: bool = True) -> Tuple[int, str]:
    """执行命令并捕获 stdout+stderr，返回 (退出码, 合并输出)。

    用于需要检查失败原因（如 command not found）的场景。Ctrl+C 中断返回 (130, "")。

    use_tty：True（默认）→ 优先走**常驻真 shell 后端**（OSC 133 分帧）：cd/history/
    alias 等内建状态跨命令持久，命令以为在真终端里因而**带颜色**，实时回显所见即所得。
    后端注入失败/被禁用（AISH_NO_PERSISTENT_SHELL=1）自动回落独立 pty（旧行为）；
    pty 不可用（非 Unix）回退 subprocess.PIPE。返回的仍是**剥掉 ANSI 的纯文本**
    （供记忆/回喂）。display：可选输出展示回调 display(text)；传入时改为不实时回显、
    把剥净的输出交给 display（AI 探查据此折叠展示，避免刷屏）。
    """
    if use_tty:
        # 优先：常驻真 shell 后端（OSC 133 分帧）。交互命令分三类，各走各的通路：
        #   真·全屏（vim/top）：进 pyte alt-screen 内存屏渲染（fullscreen=True），不捕获。
        #   行式交互（ssh/telnet/REPL）：interactive_stdin 转发按键 + 直接回显，
        #       但 fullscreen=False 不进内存屏——行式输出在字符网格里错位会卡死
        #       （macOS 上 ssh 连上后输不进即被误当全屏）。捕获再分两种：
        #       批处理 ssh（有终点）→ 全量捕获；无界会话（裸 ssh 登录）→
        #       尾部环形缓冲进记忆 + 全量会话日志落盘（双轨，见 shell_backend）。
        #   密码提示（sudo/su/doas）：行式交互 + mask_output 遮罩（密码不留痕）。
        # display 非空 → echo=False 走 display 折叠（AI 探查）。
        import os as _os
        # 交互命令分类**先于**后端选择计算（回落独立 pty 也要用 interactive 转发 stdin，
        # 否则 AISH_NO_PERSISTENT_SHELL 或后端异常时交互命令拿不到 stdin 转发 → 挂死）。
        fullscreen = is_fullscreen_command(command)
        line_interactive = is_line_interactive_command(command)
        unbounded = is_unbounded_session_command(command)
        prompt_forward = needs_stdin_forwarding(command)  # 行式交互 + ssh 家族索输入
        password = needs_password_prompt(command) and not (fullscreen or line_interactive)
        interactive = fullscreen or prompt_forward or password
        # 交互命令必须实时回显、可交互：AI 提案路径会传 display（静默折叠进 /o），
        # 但 ssh/vim/sudo 密码这类被静默会不可见、输出被塞进 /o、用户没法输入——
        # 强制 live 模式（echo=True、不进 /o、不起「运行中」计时）。
        if interactive:
            display = None
        if not _os.environ.get("AISH_NO_PERSISTENT_SHELL"):
            try:
                from .platform import run_persistent
                log_path = None
                if unbounded:
                    from .config import new_session_log
                    log_path = new_session_log(command)     # 全量落盘（0600），失败静默
                # 静默捕获（AI 探查/安装类长命令）时给个「运行中」耗时提示，避免像卡死。
                finish = _show_running() if (display is not None and not interactive) else None
                try:
                    code, out = run_persistent(
                        command,
                        capture=not fullscreen,     # 全屏的 alt-screen 涂鸦无捕获价值；其余都捕获
                        interactive_stdin=interactive,
                        echo=(display is None),
                        mask_output=password,
                        fullscreen=fullscreen,        # 只有真·全屏才进 pyte 内存屏
                        tail_capture=unbounded,       # 无界会话：记忆只留尾部，全量在日志文件
                        log_file=log_path,
                    )
                finally:
                    if finish is not None:
                        finish()
                if display is not None and out:
                    display(out)
                # 无界会话：输出里附上「这是尾部 + 全量日志路径」——? 诊断与记忆据此
                # 知道数据边界（尾部不够可 LOOK grep/tail 日志文件），不再失明。
                # 后端回落（log 没写出来）时不附注，防指向不存在的文件。
                if unbounded and log_path is not None and _os.path.exists(log_path):
                    pointer = (f"\n[交互会话] 以上为输出尾部；全量日志：{log_path}"
                               f"（需要更多上下文可 grep/tail 该文件）")
                    out = (out + pointer) if out.strip() else pointer.lstrip("\n")
                return code, out
            except Exception:
                pass                            # 后端异常 → 回落独立 pty
        try:
            from .prompt import run_captured_tty
            return run_captured_tty(command, interactive_stdin=interactive)
        except Exception:
            pass                                # pty 失败 → 回退 PIPE
    try:
        proc = subprocess.run(
            command, shell=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
        )
    except KeyboardInterrupt:
        print()
        return 130, ""
    out = proc.stdout or ""
    if out:
        if display is None:
            print(out, end="" if out.endswith("\n") else "\n")
        else:
            display(out)
    return proc.returncode, out


def missing_command(returncode: int, output: str) -> Optional[str]:
    """从执行结果判断是否「命令未安装」。是则返回缺失的命令名，否则 None。

    依据：POSIX shell 对「命令不存在」返回退出码 127，stderr 常见
    "command not found" / "not found" 字样；Windows PowerShell 抛
    CommandNotFoundException，输出含 "is not recognized as the name of a cmdlet…"。
    PowerShell 对终止错误的退出码语义与 POSIX 不同（rc 可能是 1 甚至陈旧值），
    故 Windows 侧**优先按输出特征识别，不看 rc**，避免漏判。
    """
    out = output or ""

    # Windows PowerShell「命令不存在」：按输出特征识别（rc 不可靠，不卡 rc）。
    miss = missing_command_windows(out)
    if miss:
        return miss

    # POSIX「命令不存在」：rc=127 + "command not found"
    if returncode != 127:
        return None
    m = re.search(r"[: ]\s*([A-Za-z0-9_.+-]+)\s*:\s*(?:command )?not found", out)
    if m:
        return m.group(1)
    m = re.search(r"command not found[:\s]+([A-Za-z0-9_.+-]+)", out)
    if m:
        return m.group(1)
    return None  # 是 127 但解析不出名字，调用方可用首词兜底


# 每个包管理器：安装命令模板 + 「是否可安装」查询命令模板 + 「是否已安装」查询命令模板。
# check 必须满足：只读、不真正安装、退出码为 0 表示该包存在可安装（远程查，未装也能查）。
# installed 必须满足：只读、退出码为 0 表示该包**已装在本机**（本地查，列出已装清单）。
# 两者是不同事实源：check 看「仓库里有没有这个包」，installed 看「本机装没装过」。
# 包名≠命令名（miniconda→conda）时 shutil.which 查不到命令，得靠 installed 才发现已装。
# {pkg} 为包名占位符；installed 是一组候选命令（任一退出码 0 即视为已装）。
_PKG_MANAGERS = _POSIX_PKG_MANAGERS + _WIN_PKG_MANAGERS


def detect_pkg_manager() -> Optional[dict]:
    """返回当前系统可用的包管理器配置 dict，找不到返回 None。"""
    for pm in _PKG_MANAGERS:
        if shutil.which(pm["name"]):
            return pm
    return None


def install_command(pkg: str) -> Optional[str]:
    """给出安装某包的完整命令；无包管理器返回 None。"""
    pm = detect_pkg_manager()
    if not pm:
        return None
    return pm["install"].format(pkg=pkg)


# is_pkg_installed / is_installable 的结果缓存：winget search/list、brew info 是网络/子进程
# 查询（数秒到数十秒），同一词在同一会话反复查（路由分类 + 诊断链路）纯浪费。
# 装完包后调用 _clear_pkg_caches() 失效（_offer_install 装完即清），让新装上的包
# 下一次查询就能被识别（已装/可装状态变化）。
_PKG_INSTALLED_CACHE: dict = {}
_INSTALLABLE_CACHE: dict = {}
# 已装包全集枚举缓存：winget list 全集只要 2.7s，而 winget list <模糊词> 单查 30s+。
# 枚举一次、缓存全集输出，之后 is_pkg_installed 变内存正则查表（match 型探测用）。
_INSTALLED_ENUM_CACHE: dict = {}


def _clear_pkg_caches() -> None:
    """安装/重 hash 后清空包查询缓存。"""
    _PKG_INSTALLED_CACHE.clear()
    _INSTALLABLE_CACHE.clear()
    _INSTALLED_ENUM_CACHE.clear()


def _installed_cache_file():
    """已装包全集缓存的磁盘路径（~/.config/aish/installed_packages.json）。"""
    from .config import CONFIG_DIR
    return CONFIG_DIR / "installed_packages.json"


def _load_installed_cache_file():
    """读磁盘缓存 → {tuple(argv): output}；缺失/损坏 → None（回退真枚举）。"""
    try:
        data = json.loads(_installed_cache_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # ValueError 覆盖 json.JSONDecodeError（损坏 JSON）+ UnicodeDecodeError（非 UTF-8 字节）
        return None
    if not isinstance(data, dict):
        return None
    result = {}
    for k, v in data.items():
        try:
            key = tuple(json.loads(k))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if v is None:
            # None = 枚举失败标记（非空结果）。不落盘信任，丢弃让下次重枚举——
            # 否则一次 winget list 超时会把「已装检测」整层打穿且跨会话持久。
            continue
        result[key] = str(v)
    return result if result else None


def _save_installed_cache_file() -> None:
    """把内存里的枚举缓存落盘（best-effort，失败静默——缓存只是提速，非正确性）。

    只落盘成功结果（非 None）；None 表示「枚举失败」，不持久化。
    """
    try:
        f = _installed_cache_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        data = {json.dumps(list(k)): v for k, v in _INSTALLED_ENUM_CACHE.items() if v is not None}
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, f)   # 原子替换，避免中途崩溃留半截坏缓存
    except (OSError, ValueError):
        pass


def _enumerate_installed() -> None:
    """枚举一次「已装包全集」填内存缓存——**唯一**跑 winget list 全集的地方。

    rc 型探测（brew list pkg）本地查询本就快，不预枚举，保持逐词 rc 判定。
    """
    pm = detect_pkg_manager()
    if not pm:
        return
    for probe in pm.get("installed", []):
        if isinstance(probe, dict):
            argv_tpl, match_re = probe["argv"], probe.get("match")
        else:
            argv_tpl, match_re = probe, None
        if match_re is None:
            continue        # rc 型（brew）：本地快，无需预枚举
        key = tuple(argv_tpl)
        enum_argv = [a for a in argv_tpl if "{pkg}" not in a]
        try:
            proc = subprocess.run(
                enum_argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, errors="replace", timeout=30,
            )
            _INSTALLED_ENUM_CACHE[key] = proc.stdout or ""
        except (OSError, subprocess.TimeoutExpired):
            _INSTALLED_ENUM_CACHE[key] = None   # 枚举失败，记空避免重复重试


def init_installed_cache() -> None:
    """启动时初始化「已装包全集」缓存。

    首次启动：枚举 winget list 全集 + 落盘；之后启动：直接读磁盘缓存（0 枚举）。
    is_pkg_installed 只读内存缓存，不再跑子进程。
    """
    if _INSTALLED_ENUM_CACHE:
        return                          # 已初始化（本进程内）
    loaded = _load_installed_cache_file()
    if loaded is not None:
        _INSTALLED_ENUM_CACHE.update(loaded)
        return
    _enumerate_installed()
    _save_installed_cache_file()


def refresh_installed_cache() -> None:
    """装完新包后：重新枚举 + 更新磁盘缓存（含新装的包）。"""
    _INSTALLED_ENUM_CACHE.clear()
    _enumerate_installed()
    _save_installed_cache_file()


def is_pkg_installed(pkg: str, timeout: int = 30) -> bool:
    """查询某**包**是否已装在本机（本地包管理器清单，不查 PATH、不查远程仓库）。

    与 shutil.which 互补：which 查的是「**命令**是否在 PATH」，本函数查的是「**包**是否装过」。
    包名≠命令名时（miniconda 装出来的命令是 conda）which 必查不到，但包确实已装——
    本函数就是「已装还提示装」第三形态（cask 包名≠命令名）的根治。

    installed 探测是「一组候选命令 + 判定方式」，任一命中即视为已装。判定方式两种：
      - 退出码（默认）：命令 rc=0 即已装。如 brew（`brew list {pkg}`，rc=0 已装/rc=1 未装）。
      - 输出正则（"match" 字段）：apt 的 `apt list --installed` 退出码不可靠（已装/未装
        都 rc=0，只列出空结果），须看输出里有没有该包的 `[installed]` 行（`^<pkg>/`）。
    已实测（brew 于 macOS、apt 于 Ubuntu 26.04）：
      brew list miniconda → rc=0（cask 已装）；brew list 未装包 → rc=1
      apt list --installed python3-requests | grep ^python3-requests/ → 命中（已装）
      apt list --installed nosuchpkg-xyz  → 输出仅 "Listing..."，无包行（未装）
    查询失败/超时/无包管理器/无 installed 字段 → False（保守：不耽误可装判定）。
    """
    if pkg in _PKG_INSTALLED_CACHE:
        return _PKG_INSTALLED_CACHE[pkg]
    result = False
    pm = detect_pkg_manager()
    if pm:
        for probe in pm.get("installed", []):
            # 兼容两种形态：纯命令列表 ["brew","list","{pkg}"] 用退出码；
            #               dict {"argv":[...], "match":"正则"} 用输出正则。
            if isinstance(probe, dict):
                argv_tpl, match_re = probe["argv"], probe.get("match")
            else:
                argv_tpl, match_re = probe, None
            if match_re is not None:
                # match 型（winget/apt）：纯读全集缓存。缓存已由 init_installed_cache()
                # 在启动时初始化、装包后更新，此处内存正则匹配，不再跑子进程。
                key = tuple(argv_tpl)
                out = _INSTALLED_ENUM_CACHE.get(key)
                if out is not None:
                    pattern = match_re.format(pkg=re.escape(pkg))
                    # IGNORECASE 与 is_installable 的 check 对齐：winget list 输出的包显示名
                    # 大小写不定（ffmpeg 显示为 FFmpeg），大小写敏感会漏判「已装」。
                    if re.search(pattern, out, re.MULTILINE | re.IGNORECASE):
                        result = True
                        break
            else:
                # rc 型（brew list pkg）：本地查询快，保持按 rc 判（rc=0 即已装）。
                argv = [part.format(pkg=pkg) for part in argv_tpl]
                try:
                    proc = subprocess.run(
                        argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        text=True, errors="replace", timeout=timeout,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    continue                        # 这路探测失败 → 试下一路
                if proc.returncode == 0:
                    result = True
                    break
    _PKG_INSTALLED_CACHE[pkg] = result
    return result


def is_installable(pkg: str, timeout: int = 30) -> bool:
    """查询某命令是否可通过当前包管理器安装（只读，不真正安装）。

    返回 True 表示「这是一个真实存在、可安装的包」；查询失败/超时/无包管理器
    一律返回 False（宁可漏判、不误判，交给后续逻辑处理）。

    顺序（性能关键）：先远程探测「仓库里有没有」（winget search，较快）——不存在
    直接 False，避免对压根不存在的词（敲错/单字母）跑昂贵的 winget list（真机：
    list a 60s 超时、search 只要 4s）。只有仓库里真有，才落两道本地闸判「已装」：
      闸1 命令已在本地 PATH（shutil.which 命中）→ 已装。盖「命令名=包名」的常规情形。
      闸2 包已在本地包管理器清单（is_pkg_installed）→ 已装。盖「包名≠命令名」
          （miniconda→conda，which 查不到命令但包装过）。
    """
    if pkg in _INSTALLABLE_CACHE:
        return _INSTALLABLE_CACHE[pkg]

    def _compute() -> bool:
        # 闸1：命令已在本机 PATH（排除 Store 0 字节伪命令）→ 已装，无需安装
        if which_real(pkg):
            return False
        pm = detect_pkg_manager()
        if not pm:
            return False
        # 远程探测「仓库里有没有」（winget search，较快）。不存在 → 不可装，直接返回，
        # 省去后面昂贵的 winget list。
        # check 同 installed 支持两种形态：纯命令列表（rc 判定）+ dict(argv+match，输出正则判定）。
        # winget 的 search 无结果也 rc=0，必须靠 match 输出正则判「确实有结果」。
        check = pm["check"]
        if isinstance(check, dict):
            argv_tpl, match_re = check["argv"], check.get("match")
        else:
            argv_tpl, match_re = check, None
        argv = [part.format(pkg=pkg) for part in argv_tpl]
        try:
            if match_re is not None:
                proc = subprocess.run(
                    argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, errors="replace", timeout=timeout,
                )
            else:
                proc = subprocess.run(
                    argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=timeout,
                )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if match_re is not None:
            pattern = match_re.format(pkg=re.escape(pkg))
            in_repo = bool(re.search(pattern, proc.stdout or "", re.IGNORECASE))
        else:
            in_repo = proc.returncode == 0
        if not in_repo:
            return False                # 仓库里没有 → 不可装（已省去昂贵的 list）
        # 闸2：仓库里真有这个包，但可能「已装且包名≠命令名」（miniconda→conda）→ 已装，无需安装
        if is_pkg_installed(pkg, timeout=timeout):
            return False
        return True

    result = _compute()
    _INSTALLABLE_CACHE[pkg] = result
    return result


def package_provided_command(pkg: str,
                             bindirs: Tuple[str, ...] = ("/usr/local/bin",
                                                         "/opt/homebrew/bin")) -> Optional[str]:
    """推断刚装好的包提供的「真实命令名」（包名 ≠ 命令名是常态）。

    典型：装的是 miniconda，命令却是 conda；装的是 net-tools，命令是 ifconfig。
    包名本身是命令（git→git）时优先返回包名，避免被同包的 git-receive-pack 等带偏。

    分管理器两条路：
      brew  扫 bin 目录符号链接找「target 指向本包安装目录（Caskroom/Cellar/<pkg>）」的链接，
            basename 即命令名——cask/formula 通吃，不受多可执行干扰（miniconda→conda 实测）。
            （符号链接的 target 是本包安装目录，天然过滤掉无关包的多可执行。）
      其它  跑该管理器的 `provided` 探测（apt `dpkg -L`、dnf/yum/zypper `rpm -ql`、
            pacman `pacman -Ql`），取输出里落在 /bin|/sbin 下的文件 basename。
    bindirs 可注入（测试用）。找到返回命令名；找不到 / 无管理器 / 异常返回 None。
    """
    pm = detect_pkg_manager()
    if not pm:
        return None

    if pm["name"] == "brew":
        # 扫 bin 目录符号链接：target 指向本包安装目录的链接名即命令名。
        try:
            import glob
            # 包名本身就是个可执行（git、wget 这种）→ 就是它，别去多可执行里瞎挑
            # （git 会提供 git-receive-pack 等一堆，任挑一个会误报）。
            for bindir in bindirs:
                direct = os.path.join(bindir, pkg)
                if os.path.islink(direct):
                    target = os.readlink(direct)
                    if f"/{pkg}/" in target or target.endswith(f"/{pkg}"):
                        return pkg
            # 包名≠命令名（miniconda→conda）：扫 bin 里指向本包安装目录的链接取命令名
            for bindir in bindirs:
                for link in sorted(glob.glob(os.path.join(bindir, "*"))):
                    try:
                        if not os.path.islink(link):
                            continue
                        target = os.readlink(link)
                    except OSError:
                        continue
                    if f"/{pkg}/" in target or target.endswith(f"/{pkg}"):
                        return os.path.basename(link)
        except Exception:
            pass
        return None

    # 非 brew（apt/dnf/yum/zypper/pacman）：跑 provided 探测，取 /bin|/sbin 下的文件名。
    for probe in pm.get("provided", []):
        argv = [part.format(pkg=pkg) for part in probe]
        try:
            proc = subprocess.run(
                argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, errors="replace", timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode != 0 or not proc.stdout:
            continue
        direct = None          # 包名本身就是命令
        provided = None        # 第一个筛到的可执行名
        for line in proc.stdout.splitlines():
            line = line.strip()
            # pacman -Ql 输出带包名前缀 "net-tools /usr/bin/ifconfig"，取最后一段
            path = line.split()[-1] if line.split() else ""
            if not re.search(r"/(s?bin)/[^/]+$", path):
                continue
            name = os.path.basename(path)
            if name == pkg:
                direct = pkg
            elif provided is None:
                provided = name
        if direct:
            return direct
        if provided:
            return provided
    return None


def confirm(command: str, risk: Risk) -> bool:
    """根据风险等级决定是否确认。返回 True 表示执行。中断（Ctrl+C）视为取消。"""
    if risk == Risk.SAFE:
        return True  # 只读命令直接执行，不打扰

    # 风险越高提示越重
    if risk == Risk.DANGEROUS:
        print(f"\n⚠️  【高危命令】请仔细确认：")
        print(f"    {command}")
        ans = _ask("确认执行？输入 yes 才会执行 [yes/N]: ")
        return ans is not None and ans.lower() == "yes"

    # WRITE：普通确认
    ans = _ask(f"执行以上命令？[Y/n] ")
    return ans is not None and ans.lower() in ("", "y", "yes")
