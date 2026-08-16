"""路由模块：判断用户输入是「shell 命令」还是「自然语言」。

策略（MVP 版，纯启发式，零 LLM 开销）：
  1. 含有任何非 ASCII 字符（如中文）→ 视为自然语言。
  2. 第一个 token 是系统里真实存在的可执行命令 → 视为 shell 命令。
  3. 第一个 token 以常见 shell 操作开头（管道、重定向、变量赋值等）→ 视为命令。
  4. 其余情况 → 视为自然语言（交给 LLM 兜底判断）。

后续可扩展：用一个小模型做分类，处理 `ls 中文目录` 这类混合输入。
"""

from __future__ import annotations

import os
import re
import shutil
from enum import Enum

from .context import which_real


class Route(Enum):
    COMMAND = "command"        # 直接当 shell 命令执行
    NATURAL = "natural"        # 交给 LLM 翻译
    UNKNOWN = "unknown"        # 不确定，让 LLM 自己判断
    NOT_INSTALLED = "not_installed"  # 首词是合法命令形状、可安装但未装 → 安装引导
    UNDEFINED = "undefined"    # 命令形状但哪都没有（非命令/别名/函数，包管理器也无）→ 如实告知
    ABOUT = "about"            # 在问 aish 自身（能力/是什么/怎么用）→ 自我介绍，不翻成命令


# 常见 shell 内建/符号开头，基本可断定是命令。
# 注意：不含裸 "/"——绝对路径由 classify 里专门的 first_token.startswith("/") 分支
# 直通（存在与否都算），无需进此前缀表；元命令 /config /status 已在 meta 层按有限
# 白名单拦下。保留 "./"（相对路径）与 "~"。
_COMMAND_PREFIXES = (
    "cd ", "ls", "pwd", "echo ", "cat ", "grep ", "find ", "rm ", "cp ",
    "mv ", "mkdir ", "touch ", "chmod ", "chown ", "sudo ", "git ", "npm ",
    "pip ", "python", "curl ", "wget ", "tar ", "zip ", "unzip ", "ps ",
    "kill ", "top", "df ", "du ", "head ", "tail ", "awk ", "sed ", "export ",
    "source ", ".", "./", "~", "|", ">", "<", "$(",
    # ---- Windows / PowerShell 命令前缀（POSIX 上无害）----
    "dir ", "del ", "copy ", "move ", "ren ", "rd ", "md ", "cls", "type ",
    "Get-", "Set-", "Remove-", "New-", "Copy-", "Move-", "Write-", "Select-",
    "ForEach-", "Where-", "Clear-", "Invoke-", "Test-", "Start-", "Stop-", "Out-",
)

# 纯赋值 / 变量引用，是命令
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# shell 内建命令：没有独立可执行文件，shutil.which 查不到，
# 若不单独列出，单字输入（如 "history"、"alias"）会被误判成自然语言。
# 覆盖 POSIX + zsh 常用内建。
_SHELL_BUILTINS = {
    "cd", "pwd", "echo", "history", "alias", "unalias", "jobs", "fg", "bg",
    "set", "unset", "export", "readonly", "local", "typeset", "declare",
    "source", ".", "eval", "exec", "exit", "return", "break", "continue",
    "shift", "test", "[", "[[", "type", "which", "whence", "hash", "umask",
    "ulimit", "wait", "trap", "kill", "let", "read", "printf", "getopts",
    "pushd", "popd", "dirs", "disown", "suspend", "builtin", "command",
    "times", "true", "false", ":", "fc", "bindkey", "zle", "setopt", "unsetopt",
    # ---- PowerShell 内建/别名（POSIX 上无害；Windows 上让 dir/del/copy 等不靠 which 直通）----
    "dir", "del", "erase", "copy", "move", "ren", "rename", "rd", "rmdir",
    "md", "mkdir", "cls", "clear", "type", "where", "cat", "cp", "mv", "rm",
    "Get-ChildItem", "Get-Content", "Get-Location", "Get-Process", "Get-Service",
    "Get-Date", "Get-Command", "Get-Help", "Get-Alias", "Set-Location",
    "Remove-Item", "Copy-Item", "Move-Item", "New-Item", "Write-Output",
    "Write-Host", "Select-String", "ForEach-Object", "Where-Object", "Clear-Host",
    "Test-Path", "Get-Item", "Invoke-WebRequest", "Set-ExecutionPolicy",
}

# 命令名形状：小写字母/数字开头，可含 . _ + -（如 ffmpeg、python3、docker-compose）
_CMD_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._+-]*$")

# 疑问意图标记：出现在命令后的中文文本里，说明用户在「问」这个命令，
# 而不是要「执行」它。用于区分 `ls 中文目录`（命令+中文操作数 → 直通）
# 与 `tar 命令怎么用`（询问 tar 的用法 → 交给 AI 回答）。
_QUESTION_MARKERS = (
    "怎么", "如何", "什么", "为啥", "为什么", "吗", "呢", "哪",
    "用法", "意思", "区别", "含义", "原理", "是啥", "是什么",
    "？", "?",
)


def _has_non_ascii(text: str) -> bool:
    return any(ord(ch) > 127 for ch in text)


# 「问 aish 自身」的识别：用户问的是 aish 这个工具能做什么/是什么/怎么用，
# 而不是要执行某条 shell 命令。这类元问题若当普通自然语言丢给翻译 prompt，
# 会被强行翻成命令/命令清单（且翻译 prompt 有「绝不自我介绍」铁律，正好答非所问）。
#
# 判定要**保守**：只在「明确指向 aish 自身」时命中，绝不误伤正常命令与操作提问。
# 两类命中：
#   1. 直呼其名：aish 作主语（句首）或显式「什么是/啥是 aish」提问。
#      注意 aish 恰是本机可执行文件——这条必须排在「首词是命令直通」之前，
#      否则「aish 能干嘛」会被当命令执行掉。
#      但**绝不能**全句搜 \baish\b：aish 常是别的命令的参数（cd aish、
#      ls aish-x、echo aish、grep aish），全句搜会把它们误判成自我介绍。
#   2. 「你…」元问句：以「你」为主语、问**能力/身份/用法**——
#      「你会/能 + 什么/哪些/啥」（你会什么、你能做哪些）、「你是谁/你是什么」、
#      「怎么 + 使用/用 + 你」。aish 是本工具的第一人称，用户对它说话。
# 不命中（仍走正常路由）：「你会 + 具体动词短语」是真实求助（你会帮我写代码吗 →
# NATURAL 交给 AI 做），不是问能力；「怎么压缩文件」「git 怎么用」含具体宾语，
# 同样 NATURAL。宁可漏判成 NATURAL，不误伤真实意图。
_ABOUT_NAME_RE = re.compile(
    r"(?:^\s*aish\b|(?:什么|啥)\s*(?:是|叫)\s*aish\b)",
    re.IGNORECASE,
)
# 「你 + (会/能/可以) + 可选单动词(做/干) + 什么/哪些/啥」→ 问能力。
# 「做/干」只允许单个，否则「你能帮我做什么」这类真实求助（带宾语）会被误吞——
# 后面跟「我」的排除掉（帮我/给我），那才是请求协助而非问能力。
_ABOUT_YOU_RE = re.compile(
    r"^(?:"
    r"你(?:会|能|可以)(?:(?:做|干)(?![的了呢吧啊]))?(?:什么|哪些|啥|嘛|吗)|"  # 你会什么/你能做什么/你能干嘛
    r"你(?:是|有)(?:什么|哪些|啥)|"                          # 你有什么 / 你有哪些
    r"你是(?:谁|什么)|"                                      # 你是谁 / 你是什么
    r"怎么(?:使用|用)你"                                     # 怎么用你 / 怎么使用你
    r")")


def _is_about_aish(text: str) -> bool:
    """是否「在问 aish 自身」的元问题（能力/是什么/怎么用）。"""
    s = text.strip()
    if not s:
        return False
    if _ABOUT_NAME_RE.search(s):
        return True
    # 「你…」元问句：只认句首主语为「你」的能力/身份/用法问法，避免误伤
    # 「你会帮我写代码吗」「你说那个文件多大」这类带具体宾语的真实意图（进 NATURAL）。
    if _ABOUT_YOU_RE.search(s):
        return True
    return False


def _is_question_about(text_after_first_token: str) -> bool:
    """判断「命令后面的那段文本」是否是在提问（而非操作数）。

    含疑问词/疑问标点即视为提问。`ls 中文目录` 的「中文目录」不含这些 → False（是操作数）；
    `tar 命令怎么用` 的「命令怎么用」含「怎么」→ True（在问用法）。
    """
    return any(marker in text_after_first_token for marker in _QUESTION_MARKERS)


def classify(text: str) -> Route:
    """对一行输入做路由分类。"""
    stripped = text.strip()
    if not stripped:
        return Route.COMMAND  # 空输入直接交给 shell（无害）

    first_token = stripped.split()[0]
    tokens = stripped.split()

    # 规则 -1（最优先）：「问 aish 自身」的元问题（能力/是什么/怎么用）→ 自我介绍。
    # 必须排在规则 0（命令直通）之前——aish 恰是本机可执行文件，「aish 能干嘛」
    # 若先走规则 0 会被当成执行 aish 自己；「你有哪些能力」含中文，也得抢在规则 1
    # （非 ASCII→NATURAL）之前，否则丢给翻译 prompt 被翻成命令（答非所问）。
    if _is_about_aish(stripped):
        return Route.ABOUT

    # 规则 0（最高优先）：首词是「确定的命令」→ 整段就是命令，直接直通。
    #   不管后续参数是否含中文：`ls 中文目录`、`git commit -m 修复` 都是命令。
    #   必须放在中文判断之前，否则这类「命令+中文参数」会被误判成自然语言。
    # 例外：命令后面跟的是「疑问」而非操作数时（`tar 命令怎么用`、`git 怎么撤销`），
    #   用户是在「问」这个命令，不是要执行它——不直通，落到后面交给 AI 回答。
    rest = stripped[len(first_token):]
    if which_real(first_token):      # 已安装的可执行文件（排除 Store 0 字节伪命令）
        if not _is_question_about(rest):
            return Route.COMMAND
        # 是提问：继续往下走（含中文 → NATURAL，英文问句 → UNKNOWN 交 LLM）
    elif first_token in _SHELL_BUILTINS:            # shell 内建（which 查不到）
        if not _is_question_about(rest):
            return Route.COMMAND
    elif first_token.startswith("/"):
        # 绝对路径分两类，别把「元命令意图」当路径直通给 shell 烧 127：
        #   · 多段路径（/a/b，含后续 /）或真实存在的单段路径（/tmp /etc）→ 直通 shell
        #     （存在就执行，不存在由 shell 报 no such file / is a directory）。
        #   · 单段 /word 且**不存在**（如 /usage）→ 既非已知元命令（meta 层已按有限
        #     白名单拦下），也非真实路径，是「想敲 /xxx 元命令但敲错了」→ 与 ll 这类
        #     未知词一致，落 UNDEFINED 带证据交 LLM 兜底，而不是 shell 报 127。
        if _is_question_about(rest):
            pass                          # 提问（/foo 怎么用）→ 落后面：含中文 NATURAL
        elif "/" in first_token[1:] or os.path.exists(first_token):
            return Route.COMMAND
        else:
            return Route.UNDEFINED
    elif stripped.startswith(_COMMAND_PREFIXES):
        return Route.COMMAND                        # 内建/路径/符号开头

    # 规则 1：含中文等非 ASCII 且首词不是命令 → 自然语言
    if _has_non_ascii(stripped):
        return Route.NATURAL

    # 规则 2：变量赋值 → 命令
    if _ASSIGNMENT_RE.match(stripped):
        return Route.COMMAND

    # 规则 3：首词是「命令形状」（单词，或带 - 参数），但 which 查不到 → 三层递进。
    # 这是「ll」这类词的归属：它不是标准命令，which 找不到，但它可能是你的别名/函数，
    # 也可能是个没装的包，也可能压根不存在。逐层查清楚再定性，别一口咬定或瞎猜。
    # 性能保护：resolve/包管理器查询都只对「像命令」的输入触发——多词英文句子直接
    # 跳过走后续逻辑，避免拖慢正常提问（沿用 looks_commandish 护栏）。
    looks_commandish = (
        _CMD_TOKEN_RE.match(first_token)
        and (len(tokens) == 1 or any(t.startswith("-") for t in tokens[1:]))
    )
    if looks_commandish:
        # L1 查常驻 shell（已加载用户 zshrc）：这个词到底是别名/函数/内建/命令还是无。
        # 主进程的非交互 which 永远看不到别名/函数——只有常驻 shell 认识你的环境。
        from .shell_backend import resolve_in_shell  # 延迟导入，避免循环依赖
        if resolve_in_shell(first_token) != "none":
            return Route.COMMAND                     # 别名/函数/内建/命令 → 直通执行
        # L2 查包管理器：是个真实可装的包 → 未安装引导
        from .executor import is_installable  # 延迟导入，避免循环依赖
        if is_installable(first_token):
            return Route.NOT_INSTALLED
        # L3 哪都没有：命令形状但非命令/别名/函数、包管理器也查不到 → 未定义，如实告知
        return Route.UNDEFINED

    # 规则 4：以常见命令前缀开头 → 命令
    if stripped.startswith(_COMMAND_PREFIXES):
        return Route.COMMAND

    # 规则 5：含有 shell 元字符且首 token 像命令 → 命令
    if any(sym in stripped for sym in ("|", "&&", "||", ";", ">", "<", "`")):
        return Route.COMMAND

    # 其余：无法确定，交给 LLM 判断
    return Route.UNKNOWN
