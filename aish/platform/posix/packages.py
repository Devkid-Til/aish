"""POSIX 平台包管理器（数据）：brew / apt / dnf / yum / pacman / zypper / apk。"""

from __future__ import annotations

# 每个包管理器：安装命令模板 + 「是否可安装」查询 + 「是否已安装」查询 + 「提供命令」查询。
# check 必须只读、不真正安装、rc=0 表示包存在可安装；installed 只读、rc=0 表示已装本机。
PKG_MANAGERS = [
    {
        "name": "brew",
        "install": "brew install {pkg}",
        "check": ["brew", "info", "{pkg}"],
        "installed": [["brew", "list", "{pkg}"]],
        "provided": [["brew", "list", "{pkg}"]],
    },
    {
        "name": "apt",
        "install": "sudo apt install {pkg}",
        "check": ["apt", "show", "{pkg}"],
        "installed": [{
            "argv": ["apt", "list", "--installed", "{pkg}"],
            "match": "^{pkg}/",
        }],
        "provided": [["dpkg", "-L", "{pkg}"]],
    },
    {
        "name": "dnf",
        "install": "sudo dnf install {pkg}",
        "check": ["dnf", "info", "{pkg}"],
        "installed": [["rpm", "-q", "{pkg}"]],
        "provided": [["rpm", "-ql", "{pkg}"]],
    },
    {
        "name": "yum",
        "install": "sudo yum install {pkg}",
        "check": ["yum", "info", "{pkg}"],
        "installed": [["rpm", "-q", "{pkg}"]],
        "provided": [["rpm", "-ql", "{pkg}"]],
    },
    {
        "name": "pacman",
        "install": "sudo pacman -S {pkg}",
        "check": ["pacman", "-Si", "{pkg}"],
        "installed": [["pacman", "-Q", "{pkg}"]],
        "provided": [["pacman", "-Ql", "{pkg}"]],
    },
    {
        "name": "zypper",
        "install": "sudo zypper install {pkg}",
        "check": ["zypper", "info", "{pkg}"],
        "installed": [["rpm", "-q", "{pkg}"]],
        "provided": [["rpm", "-ql", "{pkg}"]],
    },
    {
        "name": "apk",
        "install": "sudo apk add {pkg}",
        "check": ["apk", "info", "--description", "{pkg}"],
        "installed": [["apk", "info", "-e", "{pkg}"]],  # -e 仅判包是否已装
    },
]
