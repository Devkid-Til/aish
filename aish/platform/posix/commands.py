"""POSIX 平台命令集（数据）：高危命令模式 / 只读命令 / shell 内建 / 命令前缀。

供 executor / router 在需要时 import 合并。改 POSIX 行为只碰本文件，通用逻辑不被平台
差异污染。
"""

from __future__ import annotations

# ---- 高危命令（assess_risk 的 POSIX 分支）----
DANGEROUS_PATTERNS = [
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

# ---- 只读安全命令白名单（首词匹配，assess_risk 的 POSIX 分支）----
# 注意：绝不能包含「命令包装器」（env/xargs/nice/...）——首词不代表真实命令。
SAFE_COMMANDS = {
    "ls", "pwd", "cat", "echo", "df", "du", "ps", "top", "htop", "head",
    "tail", "grep", "find", "which", "whoami", "date", "uname", "history",
    "printenv", "wc", "file", "stat", "tree", "hostname", "uptime",
    "git status", "git log", "git diff", "git branch", "git show",
}

# ---- shell 内建命令（router._SHELL_BUILTINS 的 POSIX 分支）----
# 没有独立可执行文件，shutil.which 查不到；不单独列出会被误判成自然语言。
SHELL_BUILTINS = {
    "cd", "pwd", "echo", "history", "alias", "unalias", "jobs", "fg", "bg",
    "set", "unset", "export", "readonly", "local", "typeset", "declare",
    "source", ".", "eval", "exec", "exit", "return", "break", "continue",
    "shift", "test", "[", "[[", "type", "which", "whence", "hash", "umask",
    "ulimit", "wait", "trap", "kill", "let", "read", "printf", "getopts",
    "pushd", "popd", "dirs", "disown", "suspend", "builtin", "command",
    "times", "true", "false", ":", "fc", "bindkey", "zle", "setopt", "unsetopt",
}

# ---- 常见 shell 命令前缀（router._COMMAND_PREFIXES 的 POSIX 分支）----
COMMAND_PREFIXES = (
    "cd ", "ls", "pwd", "echo ", "cat ", "grep ", "find ", "rm ", "cp ",
    "mv ", "mkdir ", "touch ", "chmod ", "chown ", "sudo ", "git ", "npm ",
    "pip ", "python", "curl ", "wget ", "tar ", "zip ", "unzip ", "ps ",
    "kill ", "top", "df ", "du ", "head ", "tail ", "awk ", "sed ", "export ",
    "source ", ".", "./", "~", "|", ">", "<", "$(",
)
