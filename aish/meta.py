"""元命令体系：/xxx（aish 自身控制指令，不是 shell 命令）。

包含元命令的识别、分发与各个 /xxx handler（/config、/status、/clear、/help）。
统一入口是 _dispatch_meta：repl 与 handle_input 共用同一套分发，行为一致。
keymap 等将来的「输入改写」应挂在 _dispatch_meta 之前的查表替换，一处接入、两处生效。
"""

from __future__ import annotations

import os

from .config import BackendConfig
from .memory import Memory
from .ui import C


def _is_meta_command(text: str) -> bool:
    """首词是否以 / 开头（aish 元命令形状）。已知/未知都算——用于拦截不直通 shell。"""
    first = text.strip().split()[0] if text.strip() else ""
    return first.startswith("/")


def _print_meta_help() -> None:
    print(f"{C.BOLD}可用命令：{C.RESET}")
    print(f"  {C.GREEN}/config{C.RESET}  管理 AI 后端：list / use <名> / add / del <名> / model [模型]")
    print(f"  {C.GREEN}/clear{C.RESET}   清空当前对话记忆")
    print(f"  {C.GREEN}/status{C.RESET}  查看 aish 当前状态（后端 / 记忆 / shell 集成）")
    print(f"  {C.GREEN}/o{C.RESET}      回看最近一次命令的完整输出（进分页器，q 退出）")
    print(f"  {C.GREEN}/remember <事实>{C.RESET}  记一条跨会话偏好/事实（注入 AI 背景）")
    print(f"  {C.GREEN}/facts{C.RESET}   查看持久事实（/facts clear 清空）")
    print(f"  {C.GREEN}/help{C.RESET}    显示本帮助")
    print(f"  {C.GRAY}exit / quit  退出（或 Ctrl+D）{C.RESET}")


def _handle_unknown_meta(text: str) -> None:
    """未知 /xxx：提示，不执行。绝不落到 shell（避免被当路径/命令跑）。"""
    first = text.strip().split()[0]
    print(f"{C.YELLOW}未知命令 {C.BOLD}{first}{C.RESET}{C.YELLOW}。{C.RESET}", end="")
    print(f"{C.GRAY}输入 /help 查看可用命令；若你想执行的是 shell 命令，请不要以 / 开头。{C.RESET}")


def _dispatch_meta(text: str, cfg: BackendConfig,
                   memory: Memory | None = None) -> tuple[bool, BackendConfig]:
    """统一的元命令分发器（repl 与 handle_input 共用，行为一致）。

    返回 (是否已处理, 处理后的 cfg)：
      - 不是元命令 / 是真实绝对路径 → (False, cfg)，调用方继续走正常流程。
      - 已知元命令（/config /status /clear /help）→ 处理后 (True, 可能重绑的 cfg)。
      - 未知 /xxx → 提示后 (True, cfg)，绝不直通 shell。
    keymap 等将来的「输入改写」应挂在本函数之前的查表替换，一处接入、两处生效。
    """
    s = text.strip()
    first = s.split()[0] if s else ""
    if not _is_meta_command(s) or os.path.exists(first):
        return False, cfg                      # 非元命令 / 真实路径：放行
    if first == "/config" or s.startswith("/config "):
        return True, _cmd_config(s.split()[1:], cfg)
    if first == "/status":
        _cmd_status(cfg, memory)
    elif first in ("/o", "/output"):
        from .render import show_last_output
        show_last_output()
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
    else:
        _handle_unknown_meta(s)
    return True, cfg


def _cmd_status(cfg: BackendConfig, memory: Memory | None = None) -> None:
    """`/status`：展示 aish 当前运行状态。纯本地字段，不联网、不探活（探活会阻塞+烧 token）。"""
    from . import __version__
    from .shell import is_installed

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

    # shell 集成
    if is_installed():
        print(f"  {C.GRAY}shell{C.RESET}   {C.GREEN}✓{C.RESET} zsh 集成已安装")
    else:
        print(f"  {C.GRAY}shell{C.RESET}   {C.RED}✗{C.RESET} zsh 集成未安装（aish shell-install 可安装）")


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
