"""Windows 平台包管理器（数据）：winget / scoop / choco。"""

from __future__ import annotations

# winget 的 search/list 无结果也可能 rc=0，故 check/installed 都用 match 输出正则。
# winget 包 id 不透明（Microsoft.WindowsTerminal），无法从 id 反推命令名 → provided 缺省，
# package_provided_command 对 winget 返回 None，交 LLM 兜底（包名≠命令名在 winget 少见）。
PKG_MANAGERS = [
    {
        "name": "winget",
        # winget 的包 id 不透明（如 ffmpeg 的 id 是 Gyan.FFmpeg），--id 精确匹配会漏。
        # 改用名称搜索（search/install/list 不带 --id），按命令名模糊匹配；
        # --accept-* 避免首跑卡在源/包协议确认。
        # --disable-interactivity 关键：非交互模式下 winget 走流式输出（下载进度实时可见），
        # 而非 ConPTY 下 block-buffer 到命令结束才一次性吐出；同时避免卡在交互提示
        # （aish 常驻 shell 不转发安装命令的 stdin，交互提问会永久挂起）。
        "install": "winget install --disable-interactivity --source winget --accept-source-agreements --accept-package-agreements {pkg}",
        "check": {
            "argv": ["winget", "search", "--disable-interactivity", "--source", "winget", "--accept-source-agreements", "{pkg}"],
            "match": r"{pkg}",
        },
        "installed": [{
            "argv": ["winget", "list", "{pkg}"],
            # 精确匹配 Name 列（行首 + 空白）：枚举全集后按名精确匹配。子串匹配会让
            # 单字母 "a" 命中所有名字含 a 的包（Obsidian 等）→ 误判「已装」。
            "match": r"^{pkg}\s",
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
