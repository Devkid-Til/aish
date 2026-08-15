"""后端选择 / 录入的用户交互。

探测到的后端列出 → 用户选 → （候选需验证）→ 持久化。
一个后端都没有时提供「仅命令模式」：命令直通/风险分级/未安装检测照常，
自然语言功能暂不可用——不把用户挡在门外。
"""

from __future__ import annotations

import getpass
from typing import Optional

from .config import BackendConfig, load_saved, save_selected
from .discovery import discover, verify_claude_candidates
from .executor import _ask
from .ui import C


def _interactive_add() -> Optional[BackendConfig]:
    """交互式录入一个新后端（当系统里一个可用后端都没有时）。Ctrl+C 中止返回 None。"""
    try:
        return _interactive_add_inner()
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def _interactive_add_inner() -> Optional[BackendConfig]:
    print(f"\n{C.BOLD}交互式配置新后端{C.RESET}")
    print("  1) DeepSeek        （中文好、便宜，推荐）")
    print("  2) OpenAI 兼容     （自定义 base_url）")
    print("  3) Anthropic")
    print("  4) Ollama 本地     （离线、无需 Key）")
    choice = _ask("选择类型 [1-4]: ") or ""

    if choice == "1":
        key = getpass.getpass("DeepSeek API Key (sk-...): ").strip()
        if not key:
            return None
        return BackendConfig("DeepSeek", "openai_compat", key,
                             "https://api.deepseek.com", "deepseek-chat", "manual")
    if choice == "2":
        base = _ask("base_url (如 https://api.openai.com): ") or ""
        model = _ask("model (如 gpt-4o-mini): ") or ""
        key = getpass.getpass("API Key: ").strip()
        if not (base and key):
            return None
        return BackendConfig(f"OpenAI 兼容 ({base})", "openai_compat", key,
                             base, model or "gpt-4o-mini", "manual")
    if choice == "3":
        base = _ask("base_url (默认 https://api.anthropic.com，路由到 DeepSeek 可填 https://api.deepseek.com/anthropic): ") or "https://api.anthropic.com"
        model = _ask("model (如 claude-haiku-4-5-20251001 / deepseek-v4-pro[1m]): ") or "claude-haiku-4-5-20251001"
        key = getpass.getpass("API Key (sk-...): ").strip()
        if not key:
            return None
        return BackendConfig("Anthropic", "anthropic", key, base, model, "manual")
    if choice == "4":
        base = _ask("Ollama 地址 [http://localhost:11434]: ") or "http://localhost:11434"
        model = _ask("模型名 [qwen2.5:3b]: ") or "qwen2.5:3b"
        return BackendConfig("Ollama 本地", "ollama", "", base, model, "manual")

    print(f"{C.RED}无效选择。{C.RESET}")
    return None


def choose_backend(force: bool = False) -> Optional[BackendConfig]:
    """探测 → 列出 → 用户选 → （候选需验证）→ 持久化。返回选中的后端。

    一个后端都没有时，提供「仅命令模式」：命令直通/风险分级/未安装检测照常，
    自然语言功能暂不可用——不把用户挡在门外。
    """
    # 已有保存的选择且非强制重配：直接用
    if not force:
        saved = load_saved()
        # 无需 api_key 即可用的来源：ollama（本地）、local_proxy（代理自鉴权）
        keyless_sources = ("ollama", "local_proxy")
        if saved and (saved.api_key or saved.source in keyless_sources):
            print(f"{C.GRAY}使用已保存后端：{saved.display()}（--config 可更换）{C.RESET}")
            return saved

    usable, detected = discover()

    if detected:
        print(f"{C.GRAY}检测到以下工具，但其凭证无法被复用调用模型：{C.RESET}")
        for h in detected:
            print(f"  {C.GRAY}· {h}{C.RESET}")
        print()

    # Claude Code 来源（claude.json 候选 → settings env）逐个真实探活：
    # 通过的排最前，失败（hash/无效 key/连不上）丢弃并提示。其余来源（env/本地服务/代理）
    # 保持原样。顺序即用户要求：先复用 Claude Code 已验证的，再其它，最后手动兜底。
    claude = [c for c in usable if c.source in ("claude_json", "claude_code")]
    rest = [c for c in usable if c.source not in ("claude_json", "claude_code")]
    verified, dropped = verify_claude_candidates(claude)
    for h in dropped:
        print(f"{C.GRAY}· {h}{C.RESET}")
    if dropped:
        print()

    options = verified + rest
    # 末尾追加两个固定选项：手动配置 / 仅命令模式
    idx_manual = len(options) + 1
    idx_cmdonly = len(options) + 2

    if options:
        print(f"{C.BOLD}检测到 {len(options)} 个可用后端：{C.RESET}")
        for i, b in enumerate(options, 1):
            print(f"  {C.GREEN}{i}){C.RESET} {b.display()}")
    else:
        print(f"{C.YELLOW}未检测到可直接使用的后端。{C.RESET}")

    print(f"  {C.GREEN}{idx_manual}){C.RESET} 手动配置新后端")
    print(f"  {C.GREEN}{idx_cmdonly}){C.RESET} 仅用命令模式（不配置，自然语言暂不可用）")

    sel = _ask(f"选择 [1-{idx_cmdonly}]: ")
    if sel is None:
        print(f"{C.GRAY}已取消。{C.RESET}")
        return None
    try:
        idx = int(sel)
    except ValueError:
        idx = -1

    if 1 <= idx <= len(options):
        chosen = options[idx - 1]
    elif idx == idx_manual:
        chosen = _interactive_add()
    elif idx == idx_cmdonly:
        return _command_only_backend()
    else:
        print(f"{C.RED}无效选择。{C.RESET}")
        return None

    if not chosen:
        print(f"{C.RED}未完成配置。{C.RESET}")
        return None

    # 本地代理候选：选定后先验证连通性，失败则让用户重选
    if chosen.source == "local_proxy_candidate":
        print(f"{C.GRAY}正在验证 {chosen.base_url} …{C.RESET}")
        from .discovery import verify_backend
        ok, msg = verify_backend(chosen)
        if not ok:
            print(f"{C.RED}❌ 无法使用该代理：{msg}{C.RESET}")
            print(f"{C.YELLOW}代理可能未启动。请启动后重试，或选择其它方式。{C.RESET}")
            return None
        print(f"{C.GREEN}✓ 验证通过{C.RESET}")
        # 验证通过后转为正式后端来源
        chosen.source = "local_proxy"

    # 持久化：手动录入的 Key 询问是否保存；claude.json 已验证的 key 直接落盘（本就来自用户
    # 自己的 claude.json，0600 同权限，无需再问）；env/ollama/claude_code/代理 存引用。
    if chosen.source == "manual" and chosen.api_key:
        keep = _ask("保存该配置到 ~/.config/aish/config.json 以便下次使用？[Y/n] ")
        persist = keep is not None and keep.lower() in ("", "y", "yes")
        path = save_selected(chosen, persist_key=persist)
        if not persist:
            print(f"{C.YELLOW}未保存 Key，仅本次会话有效。{C.RESET}")
        else:
            print(f"{C.GRAY}已保存到 {path}{C.RESET}")
    elif chosen.source == "claude_json" and chosen.api_key:
        path = save_selected(chosen, persist_key=True)
        print(f"{C.GRAY}已保存（含已验证 key）到 {path}{C.RESET}")
    else:
        path = save_selected(chosen, persist_key=False)
        print(f"{C.GRAY}已保存选择到 {path}{C.RESET}")

    print(f"{C.GREEN}✓ 已选用：{chosen.display()}{C.RESET}\n")
    return chosen


def _command_only_backend() -> BackendConfig:
    """「仅命令模式」哨兵后端：provider=none，不调用任何 LLM。

    命令直通 / 风险分级 / 命令未安装检测仍可用；自然语言功能给出友好提示。
    不持久化（用户下次启动可再选）。
    """
    print(f"{C.YELLOW}已进入仅命令模式：自然语言功能暂不可用，命令照常。{C.RESET}")
    print(f"{C.GRAY}随时运行 aish --config 配置 AI 后端。{C.RESET}\n")
    return BackendConfig(
        name="仅命令模式", provider="none",
        api_key="", base_url="", model="", source="none",
    )
