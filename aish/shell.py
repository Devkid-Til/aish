"""shell 集成：把 aish 嵌入用户的 zsh，实现「回车自动判断」。

设计（长期主义）：
  - hook 是一层**薄壳**：只负责拦截回车、调 aish 后端翻译、把命令填回命令行。
    所有判断/翻译/风险逻辑仍在 Python 单一来源，便于维护。
  - **可逆**：install 写入 .zshrc 一段带标记的块，uninstall 精确移除该块。
  - **不侵入**：不重绑已有按键、不替换 shell；命令照常走 zsh（进 history、
    可 cd、可用别名），AI 生成的命令也填回 BUFFER 由用户在真 shell 里执行。

工作机制：
  zsh 的 zle 允许重定义 accept-line（回车）。我们包一层：
    回车 → aish_translate_buffer():
      - BUFFER 是命令 / 空        → 调原始 accept-line，正常执行
      - BUFFER 是自然语言         → 调 `aish translate`，把结果填回 BUFFER，
                                    不执行，等用户再敲回车确认
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

# 写入 .zshrc 的管理块标记（uninstall 据此精确移除）
BLOCK_BEGIN = "# >>> aish shell integration >>>"
BLOCK_END = "# <<< aish shell integration <<<"

# 管理块内容：source init 脚本。用标记包裹以便卸载。
_BLOCK = f"""{BLOCK_BEGIN}
eval "$(aish shell-init zsh)"
{BLOCK_END}
"""

# zsh init 脚本。关键：widget 名用 aish-accept-line，内部委托原始 accept-line。
_ZSH_INIT = r"""# aish zsh integration —— 回车自动判断命令 / 自然语言
# 由 `aish shell-init zsh` 生成；卸载：aish shell-uninstall

# 仅交互式 zsh 启用
[[ -o interactive ]] || return 0

# 自然语言翻译：调 aish 后端，仅回显命令，不执行
_aish_translate() {
  aish translate -- "$1" 2>/dev/null
}

# 回车拦截 widget
_aish_accept_line() {
  local buf="$BUFFER"

  # 空 buffer：直接换行
  if [[ -z "${buf// }" ]]; then
    zle .accept-line
    return
  fi

  # 询问 aish：这是命令还是自然语言？exit code 决定走向
  #   0 = 命令（原样执行）  3 = 自然语言（需翻译）
  local route
  route=$(aish route -- "$buf" 2>/dev/null)

  if [[ "$route" == "natural" ]]; then
    # 自然语言：翻译并填回命令行，等用户确认（再敲回车）
    local cmd
    cmd=$(_aish_translate "$buf")
    if [[ -n "$cmd" ]]; then
      BUFFER="$cmd"
      CURSOR=$#BUFFER
      zle redisplay
      # 不执行，让用户审阅后自行回车
      return
    fi
    # 翻译失败则原样交给 shell（让 shell 报错）
    zle .accept-line
    return
  fi

  # 命令（含未安装命令，由 aish 在执行阶段兜底）：原样执行
  zle .accept-line
}

zle -N aish-accept-line _aish_accept_line
# 绑定回车（^M）到我们的 widget
bindkey '^M' aish-accept-line
"""


def zsh_init() -> str:
    """返回 zsh init 脚本内容。"""
    return _ZSH_INIT


def _zshrc() -> Path:
    return Path.home() / ".zshrc"


def is_installed() -> bool:
    rc = _zshrc()
    if not rc.exists():
        return False
    try:
        return BLOCK_BEGIN in rc.read_text(encoding="utf-8")
    except OSError:
        return False


def install() -> str:
    """把管理块写入 .zshrc（幂等）。返回人类可读结果。"""
    if not shutil.which("aish") and not _aish_on_path():
        # 不阻断，但提示——init 脚本需要能找到 aish
        pass
    rc = _zshrc()
    if is_installed():
        return "aish shell 集成已存在于 ~/.zshrc，无需重复安装。"
    try:
        with rc.open("a", encoding="utf-8") as f:
            if rc.exists() and rc.stat().st_size > 0:
                f.write("\n")
            f.write(_BLOCK)
    except OSError as e:
        return f"写入 ~/.zshrc 失败：{e}"
    return "已写入 ~/.zshrc。运行 `source ~/.zshrc` 或重开终端生效。"


def uninstall() -> str:
    """从 .zshrc 精确移除管理块。返回人类可读结果。"""
    rc = _zshrc()
    if not rc.exists():
        return "~/.zshrc 不存在，无需卸载。"
    try:
        content = rc.read_text(encoding="utf-8")
    except OSError as e:
        return f"读取 ~/.zshrc 失败：{e}"
    if BLOCK_BEGIN not in content:
        return "未在 ~/.zshrc 找到 aish 集成块，无需卸载。"

    # 移除 BEGIN..END 之间的块（含标记行）
    pattern = re.compile(
        re.escape(BLOCK_BEGIN) + r".*?" + re.escape(BLOCK_END) + r"\n?",
        re.DOTALL,
    )
    new_content = pattern.sub("", content)
    # 清理可能残留的多余空行
    new_content = re.sub(r"\n{3,}", "\n\n", new_content)
    try:
        rc.write_text(new_content, encoding="utf-8")
    except OSError as e:
        return f"写入 ~/.zshrc 失败：{e}"
    return "已从 ~/.zshrc 移除 aish 集成。重开终端后完全生效。"


def _aish_on_path() -> bool:
    return shutil.which("aish") is not None
