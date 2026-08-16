"""平台抽象层：基础设施层只依赖这里定义的接口，不直接依赖 posix/windows 实现。

各平台实现（platform/posix/、platform/windows/，未来 platform/harmonyos/）实现这些接口，
由 platform/__init__.py 按 sys.platform 选择并暴露。新增平台 = 实现这些接口 + 注册。

设计要点（见 docs/multi-platform-architecture.md）：
  - POSIX 是天然平台边界：macOS + Linux + 国产 OS（UOS/麒麟）都是 POSIX，共用一个实现；
    它们之间的差异（包管理器、shell 口味）是「数据级」，不是「平台级」。
  - 只有「行为」才抽象成 ABC（这里是 ShellBackend：pty.fork vs ConPTY，代码完全不同）。
    其余能力是「数据」或「函数」，不设 ABC：
      · 包管理器（detect/install/is_installable/is_installed）→ 数据（platform/*/packages.py），
        通用算法在基础设施层 executor.py，靠 argv+match 字段区分。
      · 命令分类（风险分级/缺失识别）→ 数据（platform/*/commands.py）+ executor.py。
      · 平台上下文（os_desc/shell_desc）→ 各平台模块里的同名函数，facade 直接暴露。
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
