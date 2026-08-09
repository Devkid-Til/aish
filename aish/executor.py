"""执行模块：运行 shell 命令，并对 AI 生成的命令做风险分级 + 确认。

另含「命令未安装」处理：
  - run_captured：捕获输出执行，用于检测 command not found
  - detect_pkg_manager：识别系统包管理器（brew/apt/dnf/yum/pacman）
"""

from __future__ import annotations

import re
import shutil
import subprocess
from enum import Enum
from typing import Optional, Tuple


def _ask(prompt: str) -> Optional[str]:
    """统一的用户输入：优雅处理 Ctrl+C / Ctrl+D。

    返回 None 表示用户中断（取消）；否则返回输入文本（已 strip）。
    中断时不抛栈，只换行，由调用方决定如何收尾。
    """
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()  # 换行，避免提示符粘在输入行
        return None


class Risk(Enum):
    SAFE = "safe"          # 只读操作：ls, cat, df, ps...
    WRITE = "write"        # 写入/修改：cp, mv, mkdir, git commit...
    DANGEROUS = "danger"   # 高危：rm -rf, dd, mkfs, 删库, fork bomb...


# 高危命令特征
_DANGEROUS_PATTERNS = [
    r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)?/",   # rm 根目录
    r"\brm\s+-[a-zA-Z]*[rf]",                    # rm -rf / rm -f
    r"\bmkfs\b",                                  # 格式化
    r"\bdd\s+.*of=/dev/",                         # dd 写设备
    r":\(\)\s*\{\s*:\|:\&\s*\}\s*;:",             # fork bomb
    r"\b(shutdown|reboot|halt|poweroff)\b",       # 关机重启
    r"\bDROP\s+TABLE\b",                          # 删表（不区分大小写另处理）
    r"\bmkfs\.",                                  # 各种文件系统格式化
    r">\s*/dev/sd[a-z]",                          # 写裸设备
]

# 只读安全命令白名单（首词匹配）。
# 注意：绝不能包含「命令包装器」（env/xargs/nice/stdbuf/timeout/nohup/watch/sudo...）——
# 它们的"首词"不代表真实命令，`env sh` 的首词是 env 但跑的是 sh。
_SAFE_COMMANDS = {
    "ls", "pwd", "cat", "echo", "df", "du", "ps", "top", "htop", "head",
    "tail", "grep", "find", "which", "whoami", "date", "uname", "history",
    "printenv", "wc", "file", "stat", "tree", "hostname", "uptime",
    "git status", "git log", "git diff", "git branch", "git show",
}

# 命令包装器：首词是个"运行别的命令"的壳。对其分级必须剥掉壳、取真实命令重新判。
# 否则 `env sh`、`xargs rm` 会因壳被判只读而漏过。
_WRAPPERS = {"env", "xargs", "nice", "stdbuf", "timeout", "nohup", "watch", "time", "command", "exec"}

# 即便首词是只读命令，出现这些元字符/写标志也意味着可能有副作用，
# 此时绝不能判 SAFE（否则 LOOK 会把 "find . -delete"、"cat x > y"、
# "ls `rm -rf ~`" 这类当成纯只读而自动执行）。判 SAFE 前先挡掉它们。
# 即便首词是只读命令，出现这些元字符/写标志也意味着可能有副作用，
# 此时绝不能判 SAFE（否则 LOOK 会把 "find . -delete"、"cat x > y"、
# "ls `rm -rf ~`" 这类当成纯只读而自动执行）。判 SAFE 前先挡掉它们。
# 注意：管道 | 不在此列——它由 assess_risk 拆段逐段判只读（见下），
# 以便 history|tail、ps|grep 这类纯只读管道不被误伤。
_WRITE_METACHARS = (">", "<", ";", "&&", "||", "`", "$(", "&")
_WRITE_FLAGS = (
    "-delete", "--delete", "-exec", "-execdir",   # find 的「执行命令」标志
    "-ok", "-okdir",                               # find 的交互式执行（同 -exec 攻击面）
    "-fprintf", "-fprint", "-fprint0", "-fls",     # find 的「写文件」标志
    "-w", "--write",                               # 写模式
    "-D",                                          # git branch -D 强删分支（大写，短且危险）
    "--hard",                                      # git reset --hard
    "--force",                                     # git push --force 等
)

# git 只读子命令前缀（命中这些才谈得上只读），但命中后仍要确认没有写标志。
# 用「前缀 + 词边界」匹配，且只接受「纯只读、无额外 flag」的形态。
_GIT_READONLY_PREFIXES = ("status", "log", "diff", "show", "branch", "remote",
                          "ls-files", "rev-parse", "blame", "stash list")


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
    if "|" in cmd:
        segs = [s.strip() for s in cmd.split("|")]
        if all(s for s in segs):  # 无空段
            risks = [assess_risk(s) for s in segs]
            if all(r == Risk.SAFE for r in risks):
                return Risk.SAFE
            return Risk.WRITE
        return Risk.WRITE  # 空段（如 "ls |"）异常，按 WRITE 兜底

    # 剥掉命令包装器取真实命令（env sh → sh），否则壳会骗过只读首词判定
    tokens = _unwrap(cmd.split())
    real_cmd = " ".join(tokens)

    # 含写元字符或写标志 → 不可能是纯只读，至少 WRITE
    has_meta = any(m in cmd for m in _WRITE_METACHARS)
    has_write_flag = any(t in _WRITE_FLAGS for t in tokens[1:])
    if has_meta or has_write_flag:
        return Risk.WRITE

    first = tokens[0] if tokens else ""
    if first in _SAFE_COMMANDS:
        return Risk.SAFE
    # 命中 git 只读子命令（"git status" 这类复合前缀），用剥壳后的真实命令比
    if any(real_cmd.startswith(s) for s in _SAFE_COMMANDS if " " in s):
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


def run_captured(command: str) -> Tuple[int, str]:
    """执行命令并捕获 stdout+stderr，返回 (退出码, 合并输出)。

    用于需要检查失败原因（如 command not found）的场景。输出仍会回显到终端，
    以免用户看不到结果。Ctrl+C 中断返回 (130, 已捕获的部分输出)。
    """
    try:
        proc = subprocess.run(
            command, shell=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
    except KeyboardInterrupt:
        print()
        return 130, ""
    out = proc.stdout or ""
    if out:
        print(out, end="" if out.endswith("\n") else "\n")
    return proc.returncode, out


def missing_command(returncode: int, output: str) -> Optional[str]:
    """从执行结果判断是否「命令未安装」。是则返回缺失的命令名，否则 None。

    依据：POSIX shell 对「命令不存在」返回退出码 127，stderr 常见
    "command not found" / "not found" 字样。
    """
    if returncode != 127:
        return None
    # 尝试从输出里提取缺失的命令名
    m = re.search(r"[: ]\s*([A-Za-z0-9_.+-]+)\s*:\s*(?:command )?not found", output)
    if m:
        return m.group(1)
    m = re.search(r"command not found[:\s]+([A-Za-z0-9_.+-]+)", output)
    if m:
        return m.group(1)
    return None  # 是 127 但解析不出名字，调用方可用首词兜底


# 每个包管理器：安装命令模板 + 「是否可安装」查询命令模板。
# 查询命令必须满足：只读、不真正安装、退出码为 0 表示该包存在可安装。
# {pkg} 为包名占位符。
_PKG_MANAGERS = [
    {
        "name": "brew",
        "install": "brew install {pkg}",
        "check": ["brew", "info", "{pkg}"],          # 远程 formula 可查，未装也能查
    },
    {
        "name": "apt",
        "install": "sudo apt install {pkg}",
        "check": ["apt", "show", "{pkg}"],           # apt-cache show 同义
    },
    {
        "name": "dnf",
        "install": "sudo dnf install {pkg}",
        "check": ["dnf", "info", "{pkg}"],
    },
    {
        "name": "yum",
        "install": "sudo yum install {pkg}",
        "check": ["yum", "info", "{pkg}"],
    },
    {
        "name": "pacman",
        "install": "sudo pacman -S {pkg}",
        "check": ["pacman", "-Si", "{pkg}"],         # 查同步仓库信息，只读
    },
    {
        "name": "zypper",
        "install": "sudo zypper install {pkg}",
        "check": ["zypper", "info", "{pkg}"],
    },
    {
        "name": "apk",
        "install": "sudo apk add {pkg}",
        "check": ["apk", "info", "--description", "{pkg}"],
    },
]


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


def is_installable(pkg: str, timeout: int = 8) -> bool:
    """查询某命令是否可通过当前包管理器安装（只读，不真正安装）。

    返回 True 表示「这是一个真实存在、可安装的包」；查询失败/超时/无包管理器
    一律返回 False（宁可漏判、不误判，交给后续逻辑处理）。
    """
    pm = detect_pkg_manager()
    if not pm:
        return False
    argv = [part.format(pkg=pkg) for part in pm["check"]]
    try:
        proc = subprocess.run(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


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
