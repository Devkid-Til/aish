"""平台抽象层：基础设施层只依赖这里定义的接口，不直接依赖 posix/windows 实现。

各平台实现（platform/posix/、platform/windows/，未来 platform/harmonyos/）实现这些接口，
由 platform/__init__.py 按 sys.platform 选择并暴露。新增平台 = 实现这些接口 + 注册。

设计要点（见 docs/multi-platform-architecture.md）：
  - POSIX 是天然平台边界：macOS + Linux + 国产 OS（UOS/麒麟）都是 POSIX，共用一个实现；
    它们之间的差异（包管理器、shell 口味）是「数据级」，不是「平台级」。
  - 包管理器 / 注入脚本 / 命令集是「数据」不是「行为」，放各平台包的数据文件里。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional, Tuple


class ShellBackend(ABC):
    """常驻真 shell 后端：起真 shell、执行命令、读回 cwd、解析命令身份。"""

    @property
    @abstractmethod
    def available(self) -> bool:
        """后端是否已成功启动（注入成功、握手通过）。"""

    @property
    @abstractmethod
    def cwd(self) -> str:
        """后端持有的 shell 当前目录（跨命令存活，OSC7 读回）。"""

    @abstractmethod
    def run(self, command: str, *, capture: bool = True, interactive_stdin: bool = False,
            echo: bool = True, mask_output: bool = False, fullscreen: bool = True,
            tail_capture: bool = False, log_file=None) -> Tuple[int, str]:
        """在常驻 shell 里跑一条命令，返回 (退出码, 剥 ANSI 的干净输出)。"""

    @abstractmethod
    def resolve(self, word: str) -> str:
        """查一个词在常驻 shell 里的身份：alias / function / builtin / command / none。"""

    @abstractmethod
    def rehash(self) -> None:
        """重建命令哈希/发现（新装命令本会话即可用）。"""

    @abstractmethod
    def interrupt(self) -> None:
        """向 shell 前台进程发中断（Ctrl+C）。"""

    @abstractmethod
    def close(self) -> None:
        """终止常驻 shell 并回收资源。"""


class PackageManagers(ABC):
    """包管理器：检测当前平台可用的管理器 + 安装/可装/已装/提供命令查询。"""

    @abstractmethod
    def detect(self) -> Optional[dict]:
        """返回当前平台第一个可用的包管理器配置 dict，找不到返回 None。"""

    @abstractmethod
    def install_command(self, pkg: str) -> Optional[str]:
        """给出安装某包的完整命令；无可用管理器返回 None。"""

    @abstractmethod
    def is_installable(self, pkg: str) -> bool:
        """某命令是否可通过当前包管理器安装（只读，不真正安装）。"""

    @abstractmethod
    def is_installed(self, pkg: str) -> bool:
        """某**包**是否已装在本机（包名≠命令名时也能查到）。"""

    @abstractmethod
    def provided_command(self, pkg: str) -> Optional[str]:
        """推断刚装好的包提供的「真实命令名」（包名≠命令名是常态）。"""


class CommandClassifier(ABC):
    """命令分类：风险分级 + 命令缺失识别。"""

    @abstractmethod
    def assess_risk(self, command: str) -> object:
        """对一条命令做风险分级（SAFE / WRITE / DANGEROUS）。"""

    @abstractmethod
    def missing_command(self, returncode: int, output: str) -> Optional[str]:
        """从执行结果判断是否「命令未安装」，是则返回缺失命令名。"""


class PlatformContext(ABC):
    """平台上下文：OS/shell 描述 + 已装工具，注入 LLM。"""

    @abstractmethod
    def describe(self) -> str:
        """返回一段简短上下文文本（OS/shell/cwd/git/已装工具/事实/归档）。"""

    @abstractmethod
    def shell_desc(self) -> str:
        """当前 shell 描述（zsh/bash/PowerShell/cmd…）。"""
