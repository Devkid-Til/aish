"""aish 命令行入口：探测后端 → 用户选择 → 使用。

用法：
  aish                     进入交互模式（REPL）
  aish 查看磁盘占用          单条自然语言
  aish ls -la             单条命令
  aish --config           重新探测并选择/配置后端
"""

from __future__ import annotations

import getpass
import os
import sys
from typing import Optional

from .router import classify, Route
from .config import BackendConfig, load_saved, save_selected, load_readonly_whitelist
from .discovery import discover
from .llm import interpret, translate_to_command, LLMError, Interpretation, _EPHEMERAL_CONTEXT
from .memory import Memory, Turn
from .executor import (
    assess_risk, run_command, run_captured, confirm, Risk,
    missing_command, detect_pkg_manager, install_command, is_installable,
    _ask,
)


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


# 模块导入时即尝试启用 GNU readline：让 REPL 的 input() 与 executor 的 _ask()
# 都能正确编辑中文/宽字符（libedit 按字节算宽度，中文退格删不干净）。
_enable_gnu_readline()


class C:
    BLUE = "\033[94m"; GREEN = "\033[92m"; YELLOW = "\033[93m"
    RED = "\033[91m"; GRAY = "\033[90m"; BOLD = "\033[1m"; RESET = "\033[0m"


# agentic loop：AI 自主「看一眼」(LOOK) 的最大轮数。到顶则强制带已有信息收尾。
MAX_LOOK_ROUNDS = 5
# 自主动作总上限（LOOK+CMD 合计）：防 AI 失控一直返回 SAFE 命令（confirm 对 SAFE
# 直接放行、无用户干预）而无干预空转烧 API。到顶强制收尾，留「继续」活口。
MAX_TOTAL_ACTIONS = 10


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------- 后端选择 / 配置 ----------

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
    choice = input("选择类型 [1-4]: ").strip()

    if choice == "1":
        key = getpass.getpass("DeepSeek API Key (sk-...): ").strip()
        if not key:
            return None
        return BackendConfig("DeepSeek", "openai_compat", key,
                             "https://api.deepseek.com", "deepseek-chat", "manual")
    if choice == "2":
        base = input("base_url (如 https://api.openai.com): ").strip()
        model = input("model (如 gpt-4o-mini): ").strip()
        key = getpass.getpass("API Key: ").strip()
        if not (base and key):
            return None
        return BackendConfig(f"OpenAI 兼容 ({base})", "openai_compat", key,
                             base, model or "gpt-4o-mini", "manual")
    if choice == "3":
        key = getpass.getpass("Anthropic API Key (sk-ant-...): ").strip()
        if not key:
            return None
        return BackendConfig("Anthropic", "anthropic", key,
                             "https://api.anthropic.com", "claude-haiku-4-5-20251001", "manual")
    if choice == "4":
        base = input("Ollama 地址 [http://localhost:11434]: ").strip() or "http://localhost:11434"
        model = input("模型名 [qwen2.5:3b]: ").strip() or "qwen2.5:3b"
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

    options = list(usable)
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
        print(f"{C.GREEN}✓ 验证通过{ C.RESET}")
        # 验证通过后转为正式后端来源
        chosen.source = "local_proxy"

    # 持久化：手动录入的 Key 询问是否保存；env/ollama/代理 直接存引用
    if chosen.source == "manual" and chosen.api_key:
        keep = _ask("保存该配置到 ~/.config/aish/config.json 以便下次使用？[Y/n] ")
        persist = keep is not None and keep.lower() in ("", "y", "yes")
        path = save_selected(chosen, persist_key=persist)
        if not persist:
            print(f"{C.YELLOW}未保存 Key，仅本次会话有效。{C.RESET}")
        else:
            print(f"{C.GRAY}已保存到 {path}{C.RESET}")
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


# ---------- 元命令（/xxx，aish 自身控制指令，不是 shell 命令）----------

# 已知元命令名。/config、/clear、/status 在 repl() 里分发（依赖会话态）；
# 未知 /xxx 在 repl 与 handle_input 两层拦截，绝不直通 shell（否则 brew install /foo 之荒谬）。
_META_COMMANDS = ("/config", "/clear", "/status", "/help")


def _is_meta_command(text: str) -> bool:
    """首词是否以 / 开头（aish 元命令形状）。已知/未知都算——用于拦截不直通 shell。"""
    first = text.strip().split()[0] if text.strip() else ""
    return first.startswith("/")


def _print_meta_help() -> None:
    print(f"{C.BOLD}可用命令：{C.RESET}")
    print(f"  {C.GREEN}/config{C.RESET}  管理 AI 后端：list / use <名> / add / del <名> / model [模型]")
    print(f"  {C.GREEN}/clear{C.RESET}   清空当前对话记忆")
    print(f"  {C.GREEN}/status{C.RESET}  查看 aish 当前状态（后端 / 记忆 / shell 集成）")
    print(f"  {C.GREEN}/help{C.RESET}    显示本帮助")
    print(f"  {C.GRAY}exit / quit  退出（或 Ctrl+D）{C.RESET}")


def _handle_unknown_meta(text: str) -> None:
    """未知 /xxx：提示，不执行。绝不落到 shell（避免被当路径/命令跑）。"""
    first = text.strip().split()[0]
    print(f"{C.YELLOW}未知命令 {C.BOLD}{first}{C.RESET}{C.YELLOW}。{C.RESET}", end="")
    print(f"{C.GRAY}输入 /help 查看可用命令；若你想执行的是 shell 命令，请不要以 / 开头。{C.RESET}")


# ---------- 核心处理 ----------

def _offer_install(cmd_name: str, rerun: str) -> str:
    """检测到命令未安装时，给出安装建议，确认后安装并重跑原命令。

    返回一段简述本次引导结果的文本（供调用方并入记忆）：未安装提示、安装建议、
    用户是否取消/安装成败。这段交互本是「这个/刚才那个」指代的语义核心，
    不进记忆会让模型在后续追问里丢失上下文。
    """
    install_cmd = install_command(cmd_name)
    if not install_cmd:
        print(f"{C.YELLOW}⚠️  命令 {C.BOLD}{cmd_name}{C.RESET}{C.YELLOW} 未安装，且未找到可用包管理器。{C.RESET}")
        return f"命令 `{cmd_name}` 未安装，且系统无可用包管理器，未予安装。"
    pm = detect_pkg_manager()
    print(f"{C.YELLOW}⚠️  命令 {C.BOLD}{cmd_name}{C.RESET}{C.YELLOW} 未安装。{C.RESET}")
    print(f"{C.BLUE}💡 可用 {pm['name']} 安装：{C.RESET} {C.BOLD}{install_cmd}{C.RESET}")
    ans = _ask("现在安装吗？[Y/n] ")
    if ans is None or ans.lower() not in ("", "y", "yes"):
        print(f"{C.GRAY}已取消安装。{C.RESET}")
        return f"命令 `{cmd_name}` 未安装；建议用 `{install_cmd}` 安装，但用户取消了安装。"
    code = run_command(install_cmd)
    if code == 0:
        print(f"{C.GREEN}✓ 安装完成，重新执行原命令…{C.RESET}")
        run_command(rerun)
        return f"命令 `{cmd_name}` 原未安装；已用 `{install_cmd}` 安装成功，并重跑了原命令。"
    print(f"{C.RED}安装失败（退出码 {code}），未重跑原命令。{C.RESET}")
    return f"命令 `{cmd_name}` 未安装；尝试 `{install_cmd}` 安装但失败（退出码 {code}）。"


def _diagnose(command: str, output: str, cfg: BackendConfig) -> None:
    """命令失败后按 ? 触发：AI 分析原因并给修复建议。"""
    print(f"{C.GRAY}🤖 AI 分析中…{C.RESET}")
    try:
        from .llm import diagnose_failure
        result = diagnose_failure(command, output, cfg)
    except LLMError as e:
        print(f"{C.RED}❌ {e}{C.RESET}")
        return
    except KeyboardInterrupt:
        print(f"\n{C.GRAY}已取消。{C.RESET}")
        return
    if not result:
        print(f"{C.RED}❌ AI 没能给出分析。{C.RESET}")
        return

    # 拆分「原因：」与「修复：」
    from .llm import parse_diagnosis
    reason, fix = parse_diagnosis(result)
    print(f"{C.YELLOW}{reason}{C.RESET}")

    if fix:
        risk = assess_risk(fix)
        print(f"{C.BLUE}💡 修复命令{C.RESET} {C.BOLD}{fix}{C.RESET}")
        if confirm(fix, risk):
            _execute_checked(fix, cfg)
        else:
            print(f"{C.GRAY}已取消。{C.RESET}")


def _execute_checked(command: str, cfg: BackendConfig | None = None) -> tuple[int, str]:
    """执行命令并处理失败：未安装 → 安装引导；其它失败 → 可按 ? 诊断。

    返回 (退出码, 输出)，供调用方登记进记忆（闭环的最后一步）。
    """
    code, out = run_captured(command)
    if code == 0:
        return code, out
    if code == 130:
        # 用户 Ctrl+C 主动中断了命令：不是失败，安静返回，不触发诊断
        return code, out
    miss = missing_command(code, out)
    if miss is None and code == 127:
        # 退出码 127 但解析不出名字 → 用首词兜底
        miss = command.split()[0] if command.split() else None
    if miss:
        # 安装引导的交互（建议/取消/成败）并入输出——否则模型在后续「这个/刚才」
        # 追问里看不到「用户想装又取消」这段闭环，指代会丢。
        note = _offer_install(miss, rerun=command)
        if note:
            out = (out or "") + f"\n[安装引导] {note}"
        return code, out

    # 非 127 的失败：提示可按 ? 诊断
    print(f"{C.GRAY}(退出码 {code}){C.RESET}")
    if cfg is not None:
        ans = _ask(f"{C.GRAY}按 ? 让 AI 分析原因，其它键跳过：{C.RESET}")
        # 兼容全角问号：中文输入法下 ? 常打成 ？，不兼容会被当成「其它键」静默跳过
        if ans in ("?", "？"):
            _diagnose(command, out, cfg)
    return code, out


def _is_safe_look(command: str) -> bool:
    """判断一条 LOOK 命令是否「真只读」，可自动执行（AI 的眼睛，不打扰用户）。

    双重把关，都过才放行：
      闸1 前缀命中只读白名单（可配置，支持 "git status" 复合前缀）——
          按「命令以某条目开头且词边界对齐」匹配，防 "lsat" 误中 "ls"。
      闸2 风险分级必须是 SAFE——防白名单首词被构造出危险形态：
          "find . -delete"、"cat x > y"、"ls `rm -rf ~`" 等会因含
          重定向/命令替换/删除标志而被判非 SAFE，从而降级为需用户确认。
    任何一闸不过 → 不当 LOOK 自动跑，回到「用户确认」的老路（安全兜底）。
    """
    cmd = command.strip()
    if not cmd:
        return False
    whitelist = load_readonly_whitelist()
    hit = any(
        cmd == entry or cmd.startswith(entry + " ") or cmd.startswith(entry + "\t")
        for entry in whitelist
    )
    if not hit:
        return False
    return assess_risk(cmd) == Risk.SAFE


def _finalize_command_turn(memory: Memory, user_text: str, command: str,
                           code: int, out: str) -> None:
    """把一次「命令执行」闭环记进记忆（供 agentic loop 的 LOOK/CMD 共用）。"""
    t = Turn(user_text=user_text, ai_response=f"CMD: {command}", kind="command")
    memory.record_execution(t, command, code, out)
    memory.add(t)


def handle_input(user_input: str, cfg: BackendConfig,
                 memory: Memory | None = None) -> None:
    text = user_input.strip()
    if not text:
        return

    # /xxx 元命令：已知者在此处理（覆盖单条模式 aish /config list 等）；未知者拦截，
    # 绝不直通 shell。真实绝对路径（/bin/ls、/etc/hosts）是合法命令，放行给 classify。
    first = text.split()[0]
    if _is_meta_command(text) and not os.path.exists(first):
        if first == "/config" or text.startswith("/config "):
            _cmd_config(text.split()[1:], cfg)   # 单条模式下 use 仅落盘，重绑意义有限
        elif first == "/status":
            _cmd_status(cfg, memory)
        elif first == "/clear":
            if memory is not None:
                memory.clear()
            print(f"{C.GRAY}记忆已清空。{C.RESET}")
        elif first == "/help":
            _print_meta_help()
        else:
            _handle_unknown_meta(text)
        return

    route = classify(text)

    if route == Route.COMMAND:
        # 用户自己敲的命令直接执行；同时记进记忆（系统状态变了，AI 后续该知道）
        code, out = _execute_checked(text, cfg)
        if memory is not None:
            # ai_response 带上命令实体（而非空占位「（执行用户命令）」）：保证
            # user/assistant 角色交替的同时，让 assistant 环节出现该命令实体，
            # 供后续「这个/刚才那条」指代回它。空占位会切断因果、丢失指代。
            t = Turn(user_text=text, ai_response=f"执行了命令 `{text}`", kind="command")
            memory.record_execution(t, text, code, out)
            memory.add(t)
        return

    # 首词是没装的命令：跳过 AI，直接给安装引导。
    # 同样记进记忆——「建议 brew install X、用户取消/装了」是后续「这个/刚才为什么
    # 没装上」追问的上下文核心；不记则该轮对 AI 不可见（status 前后记忆轮数不变）。
    if route == Route.NOT_INSTALLED:
        cmd_name = text.split()[0]
        note = _offer_install(cmd_name, rerun=text)
        if memory is not None:
            # 引导结果直接并进 assistant 回应：answer 轮的 output 不会被 to_messages
            # 渲染（只有 command 轮渲染执行结果），所以放进 ai_response 才能让 AI 看到。
            resp = f"命令 `{cmd_name}` 未安装。"
            if note:
                resp += f"\n{note}"
            memory.add(Turn(user_text=text, ai_response=resp, kind="answer"))
        return

    # 仅命令模式：自然语言功能降级，给出友好提示
    if cfg.provider == "none":
        print(f"{C.YELLOW}自然语言功能未启用（当前为仅命令模式）。{C.RESET}")
        print(f"{C.GRAY}运行 aish --config 配置 AI 后端后即可用自然语言。{C.RESET}")
        return

    # ---- agentic loop：AI 可自主「看一眼」(LOOK) 收集上下文，再作答/操作 ----
    history = memory.to_messages() if memory is not None else []
    history = list(history)          # 拷贝，loop 内的探查结果只进这份临时历史
    if memory is None:
        # 即时/无记忆模式（shell hook 单条调用）：把「无记忆、可用 LOOK 主动查」的
        # 情境指引并入当前这条输入（而不是单独一条 user 消息）——否则 history 为空时
        # 会出现「情境(user) + 输入(user)」两条相连，破坏 Anthropic 的角色交替约束。
        text = f"{_EPHEMERAL_CONTEXT}\n\n【用户的提问】\n{text}"
    looks_used = 0                   # 已自主执行的只读命令数
    actions_used = 0                 # 自主动作总数（LOOK+CMD 合计），防失控死循环
    executed_cmds = set()            # 本轮 loop 已执行过的命令，用于防空转提示

    while True:
        # 失控刹车：自主动作总数到顶 → 强制收尾，不再给 AI 继续执行的机会。
        # 防 AI 失控一直返回 SAFE 命令（confirm 对 SAFE 直接放行）无干预空转烧 API。
        if actions_used >= MAX_TOTAL_ACTIONS:
            history.append({"role": "user", "content": (
                f"你已连续执行 {actions_used} 个动作，达到上限，不能再执行任何命令了。"
                "请基于目前掌握的信息，立即用 ANSWER: 给出最终回答；若信息不足，"
                "说明已查到什么、还差什么、建议用户怎么做。"
            )})
            try:
                final = interpret(text, cfg, history=history)
                print(final.text or f"{C.RED}❌ AI 没能给出结论。{C.RESET}")
                if memory is not None and final.text:
                    memory.add(Turn(user_text=text, ai_response=final.text, kind="answer"))
            except (LLMError, KeyboardInterrupt):
                print(f"\n{C.GRAY}已达动作上限，停止。{C.RESET}")
            print(f"{C.GRAY}（已自主执行 {actions_used} 个动作。想继续，输入「继续」。）{C.RESET}")
            return

        print(f"{C.GRAY}🤖 AI 理解中…{C.RESET}")
        try:
            result = interpret(text, cfg, history=history)
        except LLMError as e:
            print(f"{C.RED}❌ {e}{C.RESET}")
            return
        except KeyboardInterrupt:
            print(f"\n{C.GRAY}已取消。{C.RESET}")
            return

        # C) ANSWER：信息够了，给最终回答，结束本轮
        if result.kind == "answer":
            if result.text:
                print(result.text)
                if memory is not None:
                    memory.add(Turn(user_text=text, ai_response=result.text, kind="answer"))
            else:
                print(f"{C.RED}❌ AI 没有给出回应，换个说法试试。{C.RESET}")
            return

        # A) LOOK：AI 想先「看一眼」。仅当双重把关（白名单前缀 + 风险=SAFE）通过
        #    才自动执行；否则降级为 CMD 走用户确认。
        if result.kind == "look":
            look_cmd = result.text
            if not look_cmd:
                return
            if _is_safe_look(look_cmd) and looks_used < MAX_LOOK_ROUNDS:
                looks_used += 1
                actions_used += 1
                print(f"{C.GRAY}👀 AI 自动查看:{C.RESET} {C.BOLD}{look_cmd}{C.RESET}")
                code, out = run_captured(look_cmd)
                # 探查结果回喂 AI（带时间戳），进临时历史，继续 loop
                fb = f"[查看结果] 命令 `{look_cmd}`，退出码 {code}，执行于 {_now()}。\n输出：\n{out or '（无输出）'}"
                history.append({"role": "assistant", "content": f"LOOK: {look_cmd}"})
                history.append({"role": "user", "content": fb})
                continue
            # 不安全 或 已到探查上限 → 不当自动 LOOK
            if looks_used >= MAX_LOOK_ROUNDS and _is_safe_look(look_cmd):
                # 策略 B：到顶强制带已有信息收尾，并留「继续」活口（策略 C）
                history.append({"role": "user", "content": (
                    f"你已达到自动探查上限（{MAX_LOOK_ROUNDS} 次），不能再执行命令了。"
                    "请基于目前已经收集到的信息直接给出最好的回答；若信息仍不足，"
                    "明确说明「我查到了 X，但还差 Y」，并建议用户下一步怎么做。"
                )})
                try:
                    final = interpret(text, cfg, history=history)
                except (LLMError, KeyboardInterrupt):
                    print(f"\n{C.GRAY}已取消。{C.RESET}")
                    return
                print(final.text or f"{C.RED}❌ AI 没能给出结论。{C.RESET}")
                print(f"{C.GRAY}（我已探查 {looks_used} 轮。想让我继续深入，输入「继续」。）{C.RESET}")
                if memory is not None:
                    memory.add(Turn(user_text=text, ai_response=final.text, kind="answer"))
                return
            # 不在白名单/非 SAFE：降级为 CMD，走下面的确认流程
            result = Interpretation("command", look_cmd)

        # B) CMD：会产生实际效果，风险分级 + 用户确认（无论 loop 第几轮都要确认）
        command = result.text
        if not command:
            print(f"{C.RED}❌ AI 没能生成命令，换个说法试试。{C.RESET}")
            return

        risk = assess_risk(command)
        tag = {
            Risk.SAFE: f"{C.GREEN}[只读]{C.RESET}",
            Risk.WRITE: f"{C.YELLOW}[写入]{C.RESET}",
            Risk.DANGEROUS: f"{C.RED}[高危]{C.RESET}",
        }[risk]
        print(f"{C.BLUE}💡 建议命令{C.RESET} {tag} {C.BOLD}{command}{C.RESET}")

        if confirm(command, risk):
            actions_used += 1
            repeated = command in executed_cmds      # 本轮 loop 是否已执行过同一条
            executed_cmds.add(command)
            code, out = _execute_checked(command, cfg)
            if memory is not None:
                _finalize_command_turn(memory, text, command, code, out)
            # 命令执行完，把结果也回喂临时历史，让 AI 可基于结果再说（连贯性）
            history.append({"role": "assistant", "content": f"CMD: {command}"})
            note = ""
            if repeated:
                # 防空转：同一条命令重复执行得不到新信息，明确提示 AI 换思路，
                # 否则它会原地打转反复建议同一条（直到撞动作上限）。
                note = ("\n注意：这条命令本轮已执行过，重复执行不会得到新信息。"
                        "请不要再次建议它——换个命令（LOOK/CMD），或直接用 ANSWER: 回答。")
            history.append({"role": "user", "content": (
                f"[执行结果] 命令 `{command}`，退出码 {code}，执行于 {_now()}。"
                f"\n输出：\n{out or '（无输出）'}"
                "\n请基于该结果继续：若已完成用户意图，用 ANSWER: 总结；"
                "若还需查看/操作，继续 LOOK:/CMD:。" + note
            )})
            # 命令已执行，继续 loop 让 AI 收尾（可能再给一句确认/补充）
            continue
        else:
            print(f"{C.GRAY}已取消。{C.RESET}")
            if memory is not None:
                memory.add(Turn(user_text=text,
                                ai_response=f"CMD: {command}（用户取消未执行）",
                                kind="answer"))
            return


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


def repl(cfg: BackendConfig) -> None:
    print(f"{C.BOLD}aish{C.RESET} {C.GRAY}— 命令直接执行，自然语言交给 AI。exit 退出，/help 查看命令。{C.RESET}")
    memory = Memory()   # REPL 常驻进程 → 内存态记忆；exit/Ctrl+D 进程退出即销毁
    while True:
        try:
            line = input(f"{C.GREEN}aish>{C.RESET} ")
        except KeyboardInterrupt:
            # Ctrl+C：清掉当前行，回到新提示符（像 shell 一样），不退出 REPL
            print()
            continue
        except EOFError:
            # Ctrl+D：退出
            print(f"\n{C.GRAY}再见 👋{C.RESET}")
            break
        s = line.strip()
        if s in ("exit", "quit"):
            print(f"{C.GRAY}再见 👋{C.RESET}")
            break
        # 元命令（/xxx）：aish 自身控制指令，在此分发，绝不进 handle_input/classify。
        # 但真实绝对路径（/bin/ls、/etc/hosts）是合法命令，放行到 handle_input 正常执行。
        if _is_meta_command(s) and not os.path.exists(s.split()[0]):
            if s == "/config" or s.startswith("/config "):
                cfg = _cmd_config(s.split()[1:], cfg)
            elif s == "/clear":
                memory.clear()
                print(f"{C.GRAY}记忆已清空。{C.RESET}")
            elif s == "/status":
                _cmd_status(cfg, memory)
            elif s == "/help":
                _print_meta_help()
            else:
                _handle_unknown_meta(s)   # 未知 /xxx：提示，不直通 shell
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
