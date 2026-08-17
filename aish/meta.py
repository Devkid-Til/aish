"""元命令体系：/xxx（aish 自身控制指令，不是 shell 命令）。

包含元命令的识别、分发与各个 /xxx handler（/config、/status、/clear、/help）。
统一入口是 _dispatch_meta：repl 与 handle_input 共用同一套分发，行为一致。
keymap 等将来的「输入改写」应挂在 _dispatch_meta 之前的查表替换，一处接入、两处生效。
"""

from __future__ import annotations

from .config import BackendConfig
from .memory import Memory
from .ui import C


# 已知 aish 元命令（**有限白名单**）。只有这些 /xxx 会被拦截；其余 /xxx（绝对路径
# 命令 /usr/local/bin/x、/workspace、未知词）一律放行给 shell——meta 集合是有限的，
# 拦截面也必须有限，不能「凡 / 开头皆 meta」把绝对路径执行堵死。
_META_COMMANDS = {
    "/config", "/status", "/clear", "/help",
    "/o", "/output", "/copy", "/history", "/find", "/remember", "/facts",
}


def _is_meta_command(text: str) -> bool:
    """首词是否是**已知**的 aish 元命令（有限白名单，非「凡 / 开头」）。"""
    first = text.strip().split()[0] if text.strip() else ""
    return first in _META_COMMANDS


def _print_meta_help() -> None:
    print(f"{C.BOLD}可用命令：{C.RESET}")
    print(f"  {C.GREEN}/config{C.RESET}  管理 AI 后端：list / use <名> / add / del <名> / model [模型]")
    print(f"  {C.GREEN}/clear{C.RESET}   清空当前对话记忆")
    print(f"  {C.GREEN}/status{C.RESET}  查看 aish 当前状态（后端 / 记忆）")
    print(f"  {C.GREEN}/o{C.RESET}      回看最近一次命令的完整输出（进分页器，q 退出）")
    print(f"  {C.GREEN}/copy{C.RESET}   复制最近一次 AI 回答；/copy out 复制最近命令输出")
    print(f"  {C.GREEN}/history{C.RESET} 查看命令历史（含跨会话）；/history <词> 按关键词过滤")
    print(f"  {C.GREEN}/find <描述>{C.RESET}  用自然语言搜历史命令（语义搜索）")
    print(f"  {C.GREEN}/remember <事实>{C.RESET}  记一条跨会话偏好/事实（注入 AI 背景）")
    print(f"  {C.GREEN}/facts{C.RESET}   查看持久事实（/facts clear 清空）")
    print(f"  {C.GREEN}/help{C.RESET}    显示本帮助")
    print(f"  {C.GRAY}exit / quit  退出（或 Ctrl+D）{C.RESET}")


def _dispatch_meta(text: str, cfg: BackendConfig,
                   memory: Memory | None = None) -> tuple[bool, BackendConfig]:
    """统一的元命令分发器（repl 与 handle_input 共用，行为一致）。

    返回 (是否已处理, 处理后的 cfg)：
      - 不是**已知**元命令 → (False, cfg)，调用方继续走正常路由（含绝对路径 /xxx）。
      - 已知元命令（/config /status /clear /help …）→ 处理后 (True, 可能重绑的 cfg)。
    元命令是有限白名单；其余 /xxx 都是真实路径意图，放行给 shell 执行。
    keymap 等将来的「输入改写」应挂在本函数之前的查表替换，一处接入、两处生效。
    """
    s = text.strip()
    first = s.split()[0] if s else ""
    if not _is_meta_command(s):
        return False, cfg                      # 非已知元命令：放行（绝对路径 /workspace 等）
    if first == "/config" or s.startswith("/config "):
        return True, _cmd_config(s.split()[1:], cfg)
    if first == "/status":
        _cmd_status(cfg, memory)
    elif first in ("/o", "/output"):
        from .render import show_last_output
        show_last_output()
    elif first == "/copy":
        _cmd_copy(s)
    elif first == "/history":
        _cmd_history(s)
    elif first == "/find":
        _cmd_find(s, cfg)
    elif first == "/remember":
        from .config import add_fact
        fact = s[len("/remember"):].strip()
        if not fact:
            print(f"{C.YELLOW}用法：/remember <要记住的事实>{C.RESET}")
            print(f"{C.GRAY}例：/remember 我习惯用 python3 而非 python{C.RESET}")
        elif add_fact(fact):
            print(f"{C.GREEN}✓ 已记住：{C.RESET}{fact}")
        else:
            print(f"{C.GRAY}这条已经记过了。{C.RESET}")
    elif first == "/facts":
        from .config import load_facts, clear_facts
        arg = s.split(None, 1)[1].strip() if len(s.split(None, 1)) > 1 else ""
        if arg == "clear":
            n = clear_facts()
            print(f"{C.GRAY}已清空 {n} 条持久事实。{C.RESET}")
        else:
            facts = load_facts()
            if not facts:
                print(f"{C.GRAY}还没有持久事实。/remember <事实> 记一条。{C.RESET}")
            else:
                print(f"{C.BOLD}持久事实（跨会话）：{C.RESET}")
                for i, f in enumerate(facts, 1):
                    print(f"  {C.GREEN}{i}){C.RESET} {f}")
                print(f"{C.GRAY}/facts clear 清空{C.RESET}")
    elif first == "/clear":
        if memory is not None:
            memory.clear()
        print(f"{C.GRAY}记忆已清空。{C.RESET}")
    elif first == "/help":
        _print_meta_help()
    return True, cfg


def _cmd_copy(text: str) -> None:
    """`/copy`：把内容复制进系统剪贴板。

    /copy        → 最近一次 AI 的自然语言回答
    /copy out    → 最近一次被执行命令的输出
    没有对应内容或系统无剪贴板工具（pbcopy/wl-copy/xclip/xsel）时给友好提示。
    """
    from .render import last_answer, last_command, copy_to_clipboard
    arg = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""

    if arg in ("out", "output"):
        content = str(last_command().get("output") or "")
        empty_msg = "还没有可复制的命令输出。"
        ok_msg = "已复制命令输出"
    else:
        content = last_answer()
        empty_msg = "还没有可复制的 AI 回答。"
        ok_msg = "已复制 AI 回答"

    if not content:
        print(f"{C.GRAY}{empty_msg}{C.RESET}")
        return
    if copy_to_clipboard(content):
        print(f"{C.GREEN}✓ {ok_msg}（{len(content)} 字符）{C.RESET}")
    else:
        print(f"{C.YELLOW}未找到剪贴板工具（pbcopy/wl-copy/xclip/xsel），无法复制。{C.RESET}")


def _cmd_history(text: str) -> None:
    """`/history`：查看命令历史（含跨会话持久化的），可选关键词过滤。

    /history        → 最近执行的命令（旧→新，最多 20 条）
    /history <词>   → 只看含该词的命令
    数据源是 prompt_toolkit 历史（用户敲过的行；就是「脱敏落盘」的那份，退出后仍在）。
    """
    from .input import history_strings
    parts = text.split(None, 1)
    kw = parts[1].strip() if len(parts) > 1 else ""
    items = [c for c in history_strings() if c and c.strip()]
    if kw:
        items = [c for c in items if kw.lower() in c.lower()]
    if not items:
        if kw:
            print(f"{C.GRAY}历史里没有含 {C.BOLD}{kw}{C.RESET}{C.GRAY} 的命令。{C.RESET}")
        else:
            print(f"{C.GRAY}还没有命令历史。执行过的命令会记在这里。{C.RESET}")
        return
    show = items[-20:]                     # 旧→新，只显示最近 20 条（新的在下面）
    if len(items) > len(show):
        print(f"{C.GRAY}…（共 {len(items)} 条，显示最近 {len(show)} 条）{C.RESET}")
    start = len(items) - len(show) + 1
    for i, c in enumerate(show, start):
        print(f"  {C.GRAY}{i:>3}{C.RESET}  {c}")


def _cmd_find(text: str, cfg: BackendConfig) -> None:
    """`/find <自然语言>`：语义搜索命令历史，找出最相关的历史命令。

    与 /history（关键词过滤）互补：这个是「按意思找」，比如「之前那个打包的命令」。
    结果只展示、不执行——用户看上哪条自行 ↑ 或复制。
    """
    query = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
    if not query:
        print(f"{C.YELLOW}用法：/find <自然语言描述>{C.RESET}")
        print(f"{C.GRAY}例：/find 之前那个打包的命令{C.RESET}")
        return
    from .suggest import search_history
    try:
        matches = search_history(query, cfg)
    except Exception:
        matches = []
    if not matches:
        print(f"{C.GRAY}没找到匹配的历史命令。{C.RESET}")
        return
    print(f"{C.BOLD}匹配的历史命令：{C.RESET}")
    for i, m in enumerate(matches, 1):
        print(f"  {C.GREEN}{i}){C.RESET} {m}")


# 常见模型的上下文窗口（近似，best-effort）。用于把「上次请求 prompt token」换算成占用
# 百分比；查不到就只显示绝对 token 数、不算百分比，避免用错的窗口误导（窗口随模型迭代
# 变化，这里只覆盖最常见、且刻意保守）。
_CONTEXT_WINDOWS = {
    "deepseek-chat": 64_000,
    "deepseek-reasoner": 64_000,
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-4.1": 1_000_000,
    "gpt-4.1-mini": 1_000_000,
    "claude-sonnet-4-5": 200_000,
    "claude-opus-4": 200_000,
    "claude-haiku-4-5": 200_000,
}


def _cmd_status(cfg: BackendConfig, memory: Memory | None = None) -> None:
    """`/status`：展示 aish 当前运行状态。纯本地字段，不联网、不探活（探活会阻塞+烧 token）。"""
    from . import __version__

    print(f"{C.BOLD}aish 状态{C.RESET}  {C.GRAY}v{__version__}{C.RESET}")

    # 后端
    if cfg.provider == "none":
        print(f"  {C.GRAY}后端{C.RESET}    {C.YELLOW}仅命令模式（自然语言未启用）{C.RESET}")
    else:
        print(f"  {C.GRAY}后端{C.RESET}    {cfg.display()}")
        if cfg.base_url:
            print(f"  {C.GRAY}地址{C.RESET}    {cfg.base_url}")
        if cfg.source:
            print(f"  {C.GRAY}来源{C.RESET}    {cfg.source}")

    # 记忆
    if memory is not None:
        print(f"  {C.GRAY}记忆{C.RESET}    {len(memory)}/{memory.max_turns} 轮，"
              f"{memory.total_chars()}/{memory.max_total_chars} 字符")
    else:
        print(f"  {C.GRAY}记忆{C.RESET}    无（即时/单条模式）")

    # 用量：从 provider 返回的 usage 字段累计的真实 token 消耗（非字符估算）。
    # 尚无任何 LLM 请求时 calls==0，不显示（避免一行空头 0）。
    from .llm import usage_stats
    u = usage_stats()
    if u["calls"]:
        line = (f"  {C.GRAY}用量{C.RESET}    本次会话 {u['calls']} 次调用，累计 "
                f"{u['total_tokens']} tokens")
        win = _CONTEXT_WINDOWS.get(getattr(cfg, "model", None))
        if u["last_prompt_tokens"] and win:
            pct = u["last_prompt_tokens"] / win * 100
            line += (f"；上次请求 prompt {u['last_prompt_tokens']}/{win} tokens"
                     f"（{pct:.1f}%）")
        elif u["last_prompt_tokens"]:
            line += f"；上次请求 prompt {u['last_prompt_tokens']} tokens"
        print(line)


def _cmd_config(args: list, cfg: BackendConfig) -> BackendConfig:
    """`/config` 子命令：list / use <名> / add / del <名> / model [模型]。

    args 是 /config 之后的参数（已 split）。返回（可能重绑的）当前 cfg。
    无参 → 保持现状：交互式重选后端（choose_backend）。
    """
    from . import config as cfg_mod
    from .backend_ui import choose_backend, _interactive_add
    from .executor import _ask

    # 无参：交互式重选（现状）
    if not args:
        new = choose_backend(force=True)
        return new or cfg

    sub, rest = args[0], args[1:]

    if sub == "list":
        backends = cfg_mod.list_backends()
        cur = cfg_mod.current_key()
        if not backends:
            print(f"{C.YELLOW}尚无已存配置。/config add 添加一个。{C.RESET}")
            return cfg
        print(f"{C.BOLD}已存配置：{C.RESET}")
        for key, b in backends.items():
            mark = f"{C.GREEN}*{C.RESET}" if key == cur else " "
            print(f" {mark} {C.BOLD}{key}{C.RESET}  {b.display()}"
                  + (f"  {C.GRAY}{b.base_url}{C.RESET}" if b.base_url else ""))
        return cfg

    if sub == "use":
        if not rest:
            print(f"{C.YELLOW}用法：/config use <名字>{C.RESET}")
            return cfg
        key = rest[0]
        if cfg_mod.set_current(key):
            new = cfg_mod.load_saved()
            print(f"{C.GREEN}✓ 已切换到 {C.BOLD}{key}{C.RESET}{C.GREEN}：{new.display()}{C.RESET}")
            return new or cfg
        print(f"{C.RED}没有名为 {C.BOLD}{key}{C.RESET}{C.RED} 的配置。/config list 查看。{C.RESET}")
        return cfg

    if sub == "add":
        new = _interactive_add()
        if not new:
            print(f"{C.GRAY}已取消。{C.RESET}")
            return cfg
        key = _ask("给这个配置起个名字（用于 /config use）: ")
        if not key:
            print(f"{C.GRAY}未命名，已取消保存。{C.RESET}")
            return cfg
        # 手动录入的 key 落盘（0600），切换零重输
        cfg_mod.save_backend(key, new, persist_key=bool(new.api_key), make_current=True)
        print(f"{C.GREEN}✓ 已保存并启用 {C.BOLD}{key}{C.RESET}{C.GREEN}：{new.display()}{C.RESET}")
        return new

    if sub == "del":
        if not rest:
            print(f"{C.YELLOW}用法：/config del <名字>{C.RESET}")
            return cfg
        key = rest[0]
        was_current = cfg_mod.current_key() == key
        if cfg_mod.delete_backend(key):
            print(f"{C.GREEN}✓ 已删除 {C.BOLD}{key}{C.RESET}")
            if was_current:
                print(f"{C.YELLOW}删除的是当前配置。请 /config use <名> 切换，或下次启动重选。{C.RESET}")
        else:
            print(f"{C.RED}没有名为 {C.BOLD}{key}{C.RESET}{C.RED} 的配置。{C.RESET}")
        return cfg

    if sub == "model":
        cur = cfg_mod.current_key()
        if not rest:
            # 无参：显示当前 model
            if cfg.provider == "none":
                print(f"{C.GRAY}仅命令模式，无模型。{C.RESET}")
            else:
                print(f"{C.GRAY}当前模型：{C.RESET}{cfg.model or '(默认)'}")
            return cfg
        model = rest[0]
        if cur and cfg_mod.update_model(cur, model):
            cfg.model = model
            print(f"{C.GREEN}✓ 当前配置模型已改为 {C.BOLD}{model}{C.RESET}")
        else:
            print(f"{C.RED}无当前配置可改。/config add 先添加。{C.RESET}")
        return cfg

    print(f"{C.YELLOW}未知子命令 {C.BOLD}{sub}{C.RESET}{C.YELLOW}。{C.RESET}"
          f"{C.GRAY}可用：list / use / add / del / model{C.RESET}")
    return cfg
