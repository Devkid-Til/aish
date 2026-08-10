"""aish 命令行入口：REPL + 单条 + 子命令。

用法：
  aish                     进入交互模式（REPL）
  aish 查看磁盘占用          单条自然语言
  aish ls -la             单条命令
  aish --config           重新探测并选择/配置后端

架构（按职责拆分，单向依赖无环）：
  cli.py        本文件：瘦入口（repl / main / route / translate 子命令）
  agent.py      核心处理 + agentic loop（handle_input 及执行辅助）
  meta.py       元命令体系（/config /status /clear /help 的分发与 handler）
  backend_ui.py 后端选择 / 录入交互（choose_backend 等）
  ui.py         终端颜色常量 C
下方对本项目常用名做再导出（re-export），保持 aish.cli.X 旧路径可用。
"""

from __future__ import annotations

import sys

from .config import BackendConfig, load_saved
from .llm import translate_to_command, LLMError
from .memory import Memory
from .router import classify, Route
from .ui import C

# ---- 再导出：保持 aish.cli.X 旧路径可用（外部/脚本/测试可能按旧路径引用）----
from .agent import (  # noqa: F401
    handle_input, _execute_checked, _offer_install, _diagnose,
    _is_safe_look, _finalize_command_turn, MAX_LOOK_ROUNDS, MAX_TOTAL_ACTIONS,
)
from .meta import (  # noqa: F401
    _dispatch_meta, _cmd_status, _cmd_config, _is_meta_command,
    _print_meta_help, _handle_unknown_meta,
)
from .backend_ui import choose_backend, _interactive_add, _command_only_backend  # noqa: F401


def _enable_gnu_readline() -> None:
    """优先启用 GNU readline（gnureadline 包），修复中文/宽字符的退格删除。

    背景：input() 的行编辑能力取决于底层 readline 库。macOS 上 Python 默认链
    libedit，它按字节而非显示宽度处理字符——中文（占 2 列）退格时删不干净、
    光标错位、残留半个字。GNU readline 按显示宽度正确处理。

    注意：光 `import gnureadline` 不会生效——它不会自动替换内置 readline，
    input() 仍走 libedit。必须把它注入 sys.modules['readline']，内置 input()
    才会改用它。没装 gnureadline 则退回 libedit 现状（不报错）。
    """
    try:
        import gnureadline
        sys.modules["readline"] = gnureadline
    except ImportError:
        pass
    # 装好 readline（GNU 或退回）后注册 Tab 补全：命令名（Trie）+ 路径。
    # libedit 无 completer 接口，install_completion 静默返回 False。
    try:
        from .completion import install_completion
        install_completion()
    except Exception:
        pass


# 模块导入时即尝试启用 GNU readline：让 REPL 的 input() 与 executor 的 _ask()
# 都能正确编辑中文/宽字符（libedit 按字节算宽度，中文退格删不干净）。
_enable_gnu_readline()


def _capture_line_buffer() -> str:
    """读取当前 readline 输入行内容（Ctrl+C 时还剩什么）。读不到（libedit/无 readline）返回 ""。"""
    try:
        import readline
        return readline.get_line_buffer() or ""
    except Exception:
        return ""


def _prime_next_input(text: str) -> None:
    """让下一次 input() 预填 text：借 readline 的 pre_input_hook 一次性插入文本并重绘。

    钩子只生效一次（用后即摘），不污染后续输入。仅在 GNU readline 下有效
    （libedit 无 pre_input_hook/insert_text，静默跳过）。失败不报错，退化为不恢复。
    """
    if not text:
        return
    try:
        import readline
    except ImportError:
        return
    def _hook() -> None:
        try:
            readline.insert_text(text)
            readline.redisplay()
        except Exception:
            pass
        finally:
            try:
                readline.set_pre_input_hook(None)   # 一次性：用后即摘
            except Exception:
                pass
    try:
        readline.set_pre_input_hook(_hook)
    except Exception:
        pass


def repl(cfg: BackendConfig) -> None:
    print(f"{C.BOLD}aish{C.RESET} {C.GRAY}— 命令直接执行，自然语言交给 AI。exit 退出，/help 查看命令。{C.RESET}")
    memory = Memory()   # REPL 常驻进程 → 内存态记忆；exit/Ctrl+D 进程退出即销毁
    from .prompt import build_prompt
    while True:
        try:
            line = input(build_prompt())
        except KeyboardInterrupt:
            # Ctrl+C：取消当前行、回到新提示符（不退出 REPL），但把刚才敲到一半的
            # 内容恢复到新提示符上可继续编辑——不像「已取消」那样把输入清空。
            partial = _capture_line_buffer()
            print()
            if partial.strip():
                _prime_next_input(partial)
            continue
        except EOFError:
            # Ctrl+D：退出
            print(f"\n{C.GRAY}再见 👋{C.RESET}")
            break
        s = line.strip()
        if s in ("exit", "quit"):
            print(f"{C.GRAY}再见 👋{C.RESET}")
            break
        # 元命令统一分发（与 handle_input 同一套）：已处理则 continue 并取用可能重绑的 cfg。
        handled, cfg = _dispatch_meta(s, cfg, memory)
        if handled:
            continue
        handle_input(line, cfg, memory)


def _cmd_route(text: str) -> None:
    """只输出路由结果（command/natural/unknown/not_installed），供 shell hook 用。"""
    route = classify(text)
    # 命令直通 / 未安装 都视为「命令类」由 shell 正常执行（未安装由执行兜底）
    if route in (Route.COMMAND, Route.NOT_INSTALLED):
        print("command")
    else:
        print("natural")


def _cmd_translate(text: str) -> None:
    """只翻译不执行：把自然语言翻成命令并打印，供 shell hook 填回命令行。"""
    cfg = load_saved()
    # 无需 api_key 即可用的来源：ollama（本地）、local_proxy（代理自鉴权，如 cc-switch）
    keyless_sources = ("ollama", "local_proxy")
    if not cfg or (not cfg.api_key and cfg.source not in keyless_sources and cfg.provider != "ollama"):
        # 没配置后端：静默失败（输出空），由 hook 决定 fallback
        return
    try:
        cmd = translate_to_command(text, cfg)
        if cmd:
            print(cmd)
    except LLMError:
        return  # 失败输出空，hook 会原样交给 shell


def main() -> None:
    args = sys.argv[1:]

    # ---- 子命令：不触发后端选择交互，先分流 ----
    if args and args[0] == "shell-init":
        from .shell import zsh_init
        shell = args[1] if len(args) > 1 else "zsh"
        if shell != "zsh":
            print("目前仅支持 zsh。", file=sys.stderr)
            sys.exit(2)
        print(zsh_init())
        return
    if args and args[0] == "shell-install":
        from .shell import install
        print(install())
        return
    if args and args[0] == "shell-uninstall":
        from .shell import uninstall
        print(uninstall())
        return
    if args and args[0] == "route":
        text = " ".join(a for a in args[1:] if a != "--")
        _cmd_route(text)
        return
    if args and args[0] == "translate":
        text = " ".join(a for a in args[1:] if a != "--")
        _cmd_translate(text)
        return

    # ---- 常规：选择后端 → 单条 / REPL ----
    force_config = "--config" in args
    args = [a for a in args if a not in ("--config", "--")]  # -- 是 hook 的分隔符，剥掉

    cfg = choose_backend(force=force_config)
    if not cfg:
        sys.exit(1)

    try:
        if args:
            handle_input(" ".join(args), cfg)
        else:
            repl(cfg)
    except KeyboardInterrupt:
        # 顶层兜底：任何遗漏的 Ctrl+C 都优雅退出，不抛栈
        print(f"\n{C.GRAY}已中断。{C.RESET}")
        sys.exit(130)


if __name__ == "__main__":
    main()
