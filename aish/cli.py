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
from .platform.windows.console import enable_vt_processing

# ---- 再导出：保持 aish.cli.X 旧路径可用（外部/脚本/测试可能按旧路径引用）----
from .agent import (  # noqa: F401
    handle_input, _execute_checked, _offer_install,
    _is_safe_look, _finalize_command_turn, MAX_LOOK_ROUNDS, MAX_TOTAL_ACTIONS,
)
from .meta import (  # noqa: F401
    _dispatch_meta, _cmd_status, _cmd_config, _is_meta_command,
    _print_meta_help,
)
from .backend_ui import choose_backend, _interactive_add, _command_only_backend  # noqa: F401


def _graceful_exit() -> None:
    """程序级退出的统一出口（Ctrl+D / exit / quit 三条路径收敛于此）。

    职责：打「再见」→ 显式回收常驻 shell（不等进程退出时的 atexit——主动 close
    让子进程按 exit→SIGHUP→SIGKILL 正当终止、临时 rc 当场清理，退得更干净、更快）。
    close 幂等且内部吞异常，反复调/未起后端都安全。
    """
    print(f"{C.GRAY}再见 👋{C.RESET}")
    try:
        from .platform import ShellBackend
        # 显式 close（幂等）：主动回收常驻 shell，不等进程退出时的 atexit。
        # close 内部吞异常、可重入，atexit 若再触发一次也无害。
        ShellBackend.get().close()
    except Exception:
        pass                            # 回收失败不阻碍退出


def _build_memory() -> Memory:
    """按 settings 构造分层记忆：热窗口阈值可调 + 本地冷层归档（全量 JSONL）。

    阈值来自 settings.json（mem_max_turns 等），用户可调大热窗口；归档文件每次
    REPL 会话一个（history-*.jsonl），失败静默降级为纯内存（不归档）。
    重启续上下文：建完新归档后，把上一份非空归档的尾巴预热回热窗口——
    「上次聊到哪」不再随进程退出而丢。
    """
    from .config import load_settings, new_history_file, latest_history_file
    s = load_settings()
    archive = new_history_file()
    mem = Memory(
        max_turns=s["mem_max_turns"],
        max_total_chars=s["mem_max_total_chars"],
        max_output_chars=s["mem_max_output_chars"],
        full_turns=s["mem_full_turns"],
        archive_path=archive,
    )
    prev = latest_history_file(exclude=archive)
    if prev is not None:
        mem.warm_from_archive(prev)
    return mem


def repl(cfg: BackendConfig) -> None:
    print(f"{C.BOLD}aish{C.RESET} {C.GRAY}— 命令直接执行，自然语言交给 AI。exit 退出，/help 查看命令。{C.RESET}")
    # 后台预热常驻 shell（一次性 daemon 线程，spawn 完即退）：把 source ~/.zshrc +
    # 握手的 ~2s 启动成本从第一条命令挪到后台，与下面 memory 构建并发。run() 里的
    # _spawn 锁兜底竞态：若用户手速快到 shell 还没好，首条命令会同步等它 boot 完。
    import threading
    from .platform import prewarm
    threading.Thread(target=prewarm, daemon=True).start()
    # 初始化「已装包全集」缓存：首次启动枚举 winget list 并落盘（约 2.7s），之后启动
    # 直接读磁盘缓存（瞬时）；is_pkg_installed 纯读内存缓存。macOS 上 brew 是 rc 型、此处瞬时。
    from .executor import init_installed_cache
    init_installed_cache()
    memory = _build_memory()   # REPL 常驻进程 → 内存态热窗口 + 本地冷层归档
    from .prompt import build_prompt
    from .input import read_line, read_line_prefill, _get_session
    from .suggest import trigger_prediction
    trigger_prediction(cfg, memory)   # 启动首屏：预测第一条「下一步命令」（历史兜底即时，LLM 异步）
    prefill = ""        # Ctrl+C 后待恢复的半截输入
    while True:
        try:
            if prefill:
                line = read_line_prefill(build_prompt(), prefill)
                prefill = ""
            else:
                line = read_line(build_prompt())
        except KeyboardInterrupt:
            # Ctrl+C：取消当前行、回到新提示符（不退出 REPL），把刚才敲到一半的
            # 内容恢复到新提示符上可继续编辑。prompt_toolkit 中断后不 reset
            # default_buffer，其 .text 仍是中断时的行内容——取出预填到下一轮。
            print()
            try:
                partial = _get_session().default_buffer.text
            except Exception:
                partial = ""
            if partial.strip():
                prefill = partial
            continue
        except EOFError:
            # Ctrl+D：与 exit/quit 同一出口
            print()                      # EOF 时光标还在提示符行，先换行再说再见
            _graceful_exit()
            return
        s = line.strip()
        # exit / quit：与 Ctrl+D 同一出口。摘掉它刚进的 prompt_toolkit 历史（↑ 不该翻出
        # exit 这种噪音），并提前 return——不进 bump_freq（否则 exit 混进 Tab 补全高频）。
        if s in ("exit", "quit"):
            from .input import remove_last_history
            remove_last_history()
            _graceful_exit()
            return
        # 命令执行后累加频次（供 Tab 补全高频优先）；元命令/空输入跳过。
        # prompt_toolkit 历史已自动记录，这里只更新频次缓存避免下次补全重扫。
        from .completion import bump_freq
        bump_freq(s)
        try:
            # 元命令统一分发（与 handle_input 同一套）：已处理则 continue 并取用可能重绑的 cfg。
            handled, cfg = _dispatch_meta(s, cfg, memory)
            if handled:
                continue
            handle_input(line, cfg, memory)
            trigger_prediction(cfg, memory)   # 命令跑完 → 预测下一步（下一空提示符浮现幽灵）
        except KeyboardInterrupt:
            # Ctrl+C 在处理过程中（AI 思考/查证/子进程探测等，非提示符、非运行中命令——
            # 运行中命令由后端内部拦截返回 130）：取消当前操作、回到提示符，不退出 REPL。
            print(f"\n{C.GRAY}已取消。{C.RESET}")
            continue


def _cmd_route(text: str) -> None:
    """只输出路由结果（command/natural/…）。命令类直通执行，其余归 natural。"""
    route = classify(text)
    # 命令直通 / 未安装 / 未定义 都视为「命令类」由 shell 正常执行（未安装/未定义由执行兜底）；
    # ABOUT（问 aish 自身）/ NATURAL / UNKNOWN 归 natural 一侧。
    if route in (Route.COMMAND, Route.NOT_INSTALLED, Route.UNDEFINED):
        print("command")
    else:
        print("natural")


def _cmd_translate(text: str) -> None:
    """只翻译不执行：把自然语言翻成命令并打印。"""
    cfg = load_saved()
    # 无需 api_key 即可用的来源：ollama（本地）、local_proxy（代理自鉴权，如 cc-switch）
    keyless_sources = ("ollama", "local_proxy")
    if not cfg or (not cfg.api_key and cfg.source not in keyless_sources and cfg.provider != "ollama"):
        # 没配置后端：静默失败（输出空）
        return
    try:
        cmd = translate_to_command(text, cfg)
        if cmd:
            print(cmd)
    except LLMError:
        return  # 失败输出空，交给调用方决定 fallback


def main() -> None:
    enable_vt_processing()   # Windows 旧控制台开 VT：否则彩色输出显示成原始 ANSI 码（POSIX no-op）
    args = sys.argv[1:]

    # ---- 子命令：不触发后端选择交互，先分流 ----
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
    args = [a for a in args if a not in ("--config", "--")]  # 剥掉 -- 分隔符

    cfg = choose_backend(force=force_config)
    if not cfg:
        sys.exit(1)

    try:
        if args:
            # 单条模式：把命令的退出码透传出去——aish <cmd> 失败应让脚本/CI 感知，
            # 而非恒 0。自然语言/元命令等非命令路由返回 None，按 0 处理。
            sys.exit(handle_input(" ".join(args), cfg) or 0)
        else:
            repl(cfg)
    except KeyboardInterrupt:
        # 顶层兜底：任何遗漏的 Ctrl+C 都优雅退出，不抛栈
        print(f"\n{C.GRAY}已中断。{C.RESET}")
        sys.exit(130)


if __name__ == "__main__":
    main()
