"""Windows 平台包管理器（数据）：winget / scoop / choco。"""

from __future__ import annotations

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
