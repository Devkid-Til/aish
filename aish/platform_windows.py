"""Windows 平台专属的命令集与判断逻辑，供 executor / router 在需要时合并。

设计动机（降低跨平台维护成本）：把 Windows 专属的「高危命令模式 / 只读命令 / 包管理器 /
PowerShell 内建与命令前缀 / 缺失命令识别」从通用模块（executor.py / router.py）里抽出来，
集中到一个文件。通用模块只 import 并合并，改 Windows 行为只碰本文件，通用逻辑不被平台
差异污染。POSIX 上这些命令名/模式不出现，合并进通用集合无害。
"""

from __future__ import annotations

import re
from typing import Optional

# ---- 高危命令（assess_risk 的 Windows 分支）：cmd/PowerShell 的破坏面 ----
DANGEROUS_PATTERNS = [
    r"\bRemove-Item\b[^\r\n]*-(Recurse|Force)",   # PowerShell 递归/强删（rm -rf 的 cmdlet 原形）
    r"\bdel\s+/[sq]",                             # cmd 删除（del /s /q）
    r"\brd\s+/[sq]",                              # cmd 删目录（rd /s /q）
    r"\bformat\s+[a-z]:",                         # 格式化磁盘（format c:）
    r"\bdiskpart\b",                              # 磁盘分区工具
    r"\bStop-Computer\b",                         # 关机
    r"\bRestart-Computer\b",                      # 重启
]

# ---- 只读命令（assess_risk 的 Windows 分支）----
SAFE_COMMANDS = {
    "dir", "type", "where", "findstr", "tasklist", "systeminfo",
    "Get-ChildItem", "Get-Content", "Get-Location", "Get-Process", "Get-Service",
    "Get-Date", "Get-Command", "Get-History", "Get-Help", "Get-Alias",
    "Select-String", "Write-Output", "Test-Path", "Get-Item",
}

# ---- 包管理器（_PKG_MANAGERS 的 Windows 分支）----
# winget 的 search/list 无结果也可能 rc=0，故 check/installed 都用 match 输出正则。
# winget 包 id 不透明（Microsoft.WindowsTerminal），无法从 id 反推命令名 → provided 缺省，
# package_provided_command 对 winget 返回 None，交 LLM 兜底（包名≠命令名在 winget 少见）。
PKG_MANAGERS = [
    {
        "name": "winget",
        "install": "winget install --id {pkg}",
        "check": {
            "argv": ["winget", "search", "--id", "{pkg}"],
            "match": r"{pkg}",
        },
        "installed": [{
            "argv": ["winget", "list", "--id", "{pkg}"],
            "match": r"{pkg}",
        }],
    },
    # scoop：用户态（免管理员），最像 Homebrew。命令名≈包名，shims 在 ~/scoop/shims。
    {
        "name": "scoop",
        "install": "scoop install {pkg}",
        "check": {
            "argv": ["scoop", "search", "{pkg}"],
            "match": r"{pkg}",
        },
        "installed": [{
            "argv": ["scoop", "list", "{pkg}"],
            "match": r"^{pkg}\s",
        }],
    },
    # choco：需管理员。命令名≈包名，shims 在 %ChocolateyInstall%\bin。
    {
        "name": "choco",
        "install": "choco install {pkg}",
        "check": ["choco", "search", "{pkg}", "--exact"],   # --exact 精确查，rc=0 即存在
        "installed": [{
            "argv": ["choco", "list", "--local-only", "{pkg}"],
            "match": r"^{pkg}\s",
        }],
    },
]

# ---- PowerShell 命令前缀（router._COMMAND_PREFIXES 的 Windows 分支）----
COMMAND_PREFIXES = (
    "dir ", "del ", "copy ", "move ", "ren ", "rd ", "md ", "cls", "type ",
    "Get-", "Set-", "Remove-", "New-", "Copy-", "Move-", "Write-", "Select-",
    "ForEach-", "Where-", "Clear-", "Invoke-", "Test-", "Start-", "Stop-", "Out-",
)

# ---- PowerShell 内建/别名（router._SHELL_BUILTINS 的 Windows 分支）----
SHELL_BUILTINS = {
    "dir", "del", "erase", "copy", "move", "ren", "rename", "rd", "rmdir",
    "md", "mkdir", "cls", "clear", "type", "where", "cat", "cp", "mv", "rm",
    "Get-ChildItem", "Get-Content", "Get-Location", "Get-Process", "Get-Service",
    "Get-Date", "Get-Command", "Get-Help", "Get-Alias", "Set-Location",
    "Remove-Item", "Copy-Item", "Move-Item", "New-Item", "Write-Output",
    "Write-Host", "Select-String", "ForEach-Object", "Where-Object", "Clear-Host",
    "Test-Path", "Get-Item", "Invoke-WebRequest", "Set-ExecutionPolicy",
}


def missing_command_windows(output: str) -> Optional[str]:
    """Windows PowerShell 的「命令不存在」识别：按输出特征（不看 rc）。

    PowerShell 对终止错误的退出码语义与 POSIX 不同（rc 可能是 1 甚至陈旧值），
    故按输出特征识别：CommandNotFoundException / "is not recognized" / 中文「无法将…识别为」。
    返回缺失的命令名，非该场景返回 None。
    """
    out = output or ""
    m = re.search(
        r"(?:the term|无法将)\s*['\"“「]?([A-Za-z0-9_.+-]+)['\"”」]?\s*(?:is not recognized|识别为)",
        out, re.IGNORECASE)
    if m:
        return m.group(1)
    if "CommandNotFoundException" in out:
        m = re.search(r"['\"]([A-Za-z0-9_.+-]+)['\"]", out)
        if m:
            return m.group(1)
    return None
