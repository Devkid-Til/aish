"""核心处理：命令执行 + 失败引导 + agentic loop（AI 自主探查/操作）。

handle_input 是 REPL 与单条模式的统一入口。流程：
  元命令分发（meta._dispatch_meta）→ 路由（router.classify）→
  命令直通 / 未安装引导 / agentic loop（LOOK/CMD/ANSWER）。

测试可 patch 本模块的全局名（interpret / run_captured / confirm / classify /
_execute_checked / _offer_install 等）来替换外部交互，无需联网、不真跑命令。
"""

from __future__ import annotations

from typing import List, Optional

from .config import BackendConfig, load_readonly_whitelist
from .executor import (
    assess_risk, run_command, run_captured, confirm, Risk,
    missing_command, detect_pkg_manager, install_command,
    _ask,
)
from .llm import interpret, LLMError, Interpretation, _EPHEMERAL_CONTEXT
from .memory import Memory
from .meta import _dispatch_meta
from .render import render_markdown, render_output, record_last
from .router import classify, Route
from .ui import C


# agentic loop：AI 自主「看一眼」(LOOK) 的最大轮数。到顶则强制带已有信息收尾。
MAX_LOOK_ROUNDS = 5
# 自主动作总上限（LOOK+CMD 合计）：防 AI 失控一直返回 SAFE 命令（confirm 对 SAFE
# 直接放行、无用户干预）而无干预空转烧 API。到顶强制收尾，留「继续」活口。
MAX_TOTAL_ACTIONS = 10


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------- 核心处理 ----------

def _explain_installed_pkg(cmd_name: str, cfg: BackendConfig,
                           memory: Memory | None = None) -> None:
    """包已装但「包名≠命令名」（miniconda→conda）的出口：不安装，如实告知真实命令名。

    触发时机：一个词查遍常驻 shell（无此命令）与可安装性（已装 → 不可再装），路由落到
    NOT_INSTALLED 或 UNDEFINED，但 is_pkg_installed 命中——它其实是个**装过了的包**，
    只是用户敲的包名不是能跑的命令。这里转 LLM（或仅命令模式下直接告知），绝不重装。
    """
    from .executor import is_pkg_installed, package_provided_command
    real = package_provided_command(cmd_name)
    pm = detect_pkg_manager()
    pm_name = pm["name"] if pm else "包管理器"
    if cfg.provider == "none":
        # 仅命令模式：没 AI 也能如实告知真实命令名（不编，有就有、没有就引导自查）。
        print(f"{C.GREEN}✓ `{C.BOLD}{cmd_name}{C.RESET}{C.GREEN}` 已通过 {pm_name} 安装。{C.RESET}")
        if real and real != cmd_name:
            print(f"{C.GRAY}`{cmd_name}` 不是命令名——它提供的命令是 {C.BOLD}{real}{C.RESET}{C.GRAY}，直接用 `{real}` 即可。{C.RESET}")
        else:
            # 「看包提供哪些命令」的查询按当前管理器选，不硬编码 brew。
            list_cmd = {
                "brew": f"brew list {cmd_name}",
                "apt": f"dpkg -L {cmd_name}",
                "dnf": f"rpm -ql {cmd_name}",
                "yum": f"rpm -ql {cmd_name}",
                "zypper": f"rpm -ql {cmd_name}",
                "pacman": f"pacman -Ql {cmd_name}",
                "apk": f"apk info -L {cmd_name}",
            }.get(pm_name, f"brew list {cmd_name}")
            print(f"{C.GRAY}`{cmd_name}` 本身不是命令名；用 `{list_cmd}` 看它提供的命令。{C.RESET}")
        if memory is not None:
            _rec.record_answer(memory, cmd_name,
                f"`{cmd_name}` 已安装（包名≠命令名），真实命令是 `{real or '未知'}`。已如实告知，未重复安装。")
        return
    print(f"{C.GRAY}🤖 已安装，说明用法…{C.RESET}")
    try:
        from .llm import explain_installed_package
        note = explain_installed_package(cmd_name, real, pm_name, cfg)
    except LLMError as e:
        print(f"{C.RED}❌ {e}{C.RESET}")
        return
    except KeyboardInterrupt:
        print(f"\n{C.GRAY}已取消。{C.RESET}")
        return
    if note:
        render_markdown(note)
    if memory is not None:
        _rec.record_answer(memory, cmd_name,
            note or f"`{cmd_name}` 已安装（包名≠命令名），真实命令 `{real or '未知'}`。")


def _offer_install(cmd_name: str, rerun: str, *,
                   cfg: BackendConfig | None = None,
                   memory: Memory | None = None) -> str:
    """检测到命令未安装时，给出安装建议，确认后安装并处理重跑。

    递进语义（修复「装完无脑重跑原始词」的断裂）：
      装完先在常驻 shell `rehash`（新命令本会话即可用）+ 重新 `resolve_in_shell(原词)`：
        - 原词现在能解析（命令/别名/函数）→ 走 `_execute_checked` 在常驻 shell 重跑，
          全程登记「上一条命令」，失败还能按 ? 诊断。
        - 原词仍解析不到（包名≠命令名，如装 miniconda 得 conda）→ 不瞎跑，如实告诉
          用户真实命令名（`package_provided_command` 推断），并登记这次闭环。
    返回一段简述本次引导结果的文本（供调用方并入记忆）：未安装提示、安装建议、
    用户是否取消/安装成败/重跑结果。这段交互本是「这个/刚才那个」指代的语义核心，
    不进记忆会让模型在后续追问里丢失上下文。
    """
    from .executor import package_provided_command
    from .shell_backend import rehash_shell, resolve_in_shell
    from .render import record_last_command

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

    # 安装本体：仍在用户终端直接跑（brew 输出要实时可见），但登记为「上一条命令」，
    # 让 ? 与记忆能看到「刚刚装过一次包」这段闭环。
    code = run_command(install_cmd)
    record_last_command(install_cmd, code, "")
    if code != 0:
        print(f"{C.RED}安装失败（退出码 {code}），未重跑原命令。{C.RESET}")
        return f"命令 `{cmd_name}` 未安装；尝试 `{install_cmd}` 安装但失败（退出码 {code}）。"

    # 装完：常驻 shell rehash（新命令本会话即可用），再看「原始词」现在能不能跑。
    rehash_shell()
    kind = resolve_in_shell(cmd_name)
    if kind != "none":
        # 原词能解析（可能装完正好同名，或用户本就有这个别名/函数）→ 常驻 shell 重跑，
        # 走 _execute_checked（登记上一条命令 + 失败可按 ? 诊断 + 进记忆）。
        print(f"{C.GREEN}✓ 安装完成，重新执行原命令…{C.RESET}")
        rcode, _ = _execute_checked(rerun, cfg, memory=memory)
        if rcode == 0:
            return f"命令 `{cmd_name}` 原未安装；已用 `{install_cmd}` 安装成功，并重跑了原命令（成功）。"
        return (f"命令 `{cmd_name}` 原未安装；已用 `{install_cmd}` 安装成功，"
                f"但重跑 `{rerun}` 失败（退出码 {rcode}）。")

    # 原词仍跑不了：包名≠命令名（装 miniconda → 命令是 conda）。不瞎跑，如实告知真实命令名。
    real = package_provided_command(cmd_name)
    record_last_command(install_cmd, 0, "")
    if real and real != cmd_name:
        print(f"{C.GREEN}✓ 安装完成。{C.RESET}{C.GRAY}注意：`{cmd_name}` 不是命令名——它提供的命令是 {C.BOLD}{real}{C.RESET}{C.GRAY}。直接用 `{real}` 即可。{C.RESET}")
        return (f"命令 `{cmd_name}` 未安装；已用 `{install_cmd}` 安装成功。"
                f"但 `{cmd_name}` 不是可执行命令——该包提供的命令是 `{real}`（已告知用户）。")
    print(f"{C.GREEN}✓ 安装完成。{C.RESET}{C.GRAY}但 `{cmd_name}` 本身不是可执行命令，未重跑。{C.RESET}")
    return (f"命令 `{cmd_name}` 未安装；已用 `{install_cmd}` 安装成功，"
            f"但 `{cmd_name}` 本身不是可执行命令（包名≠命令名），未重跑。")


def _command_not_found_fact(command: str, output: str) -> str:
    """「command not found」场景下，查出该词的权威身份，给诊断当事实依据。

    返回一段可并入诊断输入的中文事实串；非 not-found / 查不出 → 返回空串（不附加）。
    这是三层递进第一层在诊断链路的复用：先查清，再让 AI 说——杜绝「ll 被编成
    brew install lla」那类无视事实的瞎编。
    """
    from .executor import is_installable, detect_pkg_manager
    from .shell_backend import resolve_in_shell
    # 宽松判：输出含 "not found" 即按命令未找到处理，词取首词（诊断时 command 首词
    # 即那个跑不了的词）。
    if "not found" not in (output or ""):
        return ""
    word = (command.split() or [""])[0]
    if not word:
        return ""
    kind = resolve_in_shell(word)
    if kind != "none":
        return f"已查证：`{word}` 在当前 shell 里是 {kind}（不是未安装，也无需安装）。"
    pm = detect_pkg_manager()
    if pm and is_installable(word):
        return (f"已查证：`{word}` 不是当前 shell 的命令/别名/函数，但可在 {pm['name']} 安装"
                f"（{pm['install'].format(pkg=word)}）。")
    pm_name = pm["name"] if pm else "包管理器"
    return (f"已查证：`{word}` 在当前 shell 里无定义（不是命令/别名/函数），"
            f"{pm_name} 里也查不到这个包——它根本不存在，别再建议安装它或它的变体。")


def _diagnose(command: str, output: str, cfg: BackendConfig,
              memory: Memory | None = None) -> None:
    """命令失败后按 ? 触发：AI 分析原因并给修复建议。

    memory：可选对话记忆——传给诊断让 AI 看到「我们刚才聊过什么」，避免与已有上下文
    矛盾地瞎猜（否则用户刚被告知答案，诊断又给出重复/错误的「修复」，自相矛盾）。
    """
    print(f"{C.GRAY}🤖 AI 分析中…{C.RESET}")
    try:
        from .llm import diagnose_failure
        history = memory.to_messages() if memory is not None else None
        # 三层递进的权威结论喂给诊断：若是「command not found」，先查清这个词在本 shell
        # 到底是什么（别名/函数/命令/无），让 AI 据此说实话——而不是无视它瞎编一条
        # 「brew install lla」式的修复（ll 惨案的修复：诊断要带已查证的事实）。
        fact = _command_not_found_fact(command, output)
        result = diagnose_failure(command, output, cfg, history=history, extra_fact=fact)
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
            _execute_checked(fix, cfg, memory=memory)
        else:
            print(f"{C.GRAY}已取消。{C.RESET}")


def _explain_last_command(cfg: BackendConfig, memory: Memory | None = None) -> bool:
    """裸 ?（含全角）的中间态处理。返回 True=已在此处理，False=交回给 agentic loop。

    语义（用户选定「中间态」）：
      - 会话里**刚执行过命令** → ? 优先解读那条（用真实命令/退出码/输出，指代最准）。
      - **没有最近命令**（纯聊天/概念讨论）→ 返回 False，? 交给 AI 看完整上下文自由
        发挥（此时的 ? 更像「嗯？/展开/继续」），由重构后的干净 prompt + 修复后的
        记忆保证指代不跑偏。
    """
    from .render import last_command, render_markdown
    last = last_command()
    cmd = last["command"]
    if not cmd:
        return False                          # 没有上一条命令 → 交 AI 自由发挥
    if cfg is None or cfg.provider == "none":
        print(f"{C.YELLOW}仅命令模式下无法解读（需配置 AI 后端）。{C.RESET}")
        print(f"{C.GRAY}上一条命令：{cmd}（退出码 {last['code']}）{C.RESET}")
        return True
    print(f"{C.GRAY}🤖 解读 `{cmd}` …{C.RESET}")
    try:
        from .llm import explain_command
        result = explain_command(cmd, int(last["code"] or 0), str(last["output"] or ""), cfg)
    except LLMError as e:
        print(f"{C.RED}❌ {e}{C.RESET}")
        return True
    except KeyboardInterrupt:
        print(f"\n{C.GRAY}已取消。{C.RESET}")
        return True
    if not result:
        print(f"{C.RED}❌ AI 没能给出解读。{C.RESET}")
        return True
    render_markdown(result)
    # 落记忆：这轮的问与答（用户问 ?、AI 解读上一条），供后续「它/刚才」指代。
    if memory is not None:
        _rec.record_answer(memory, f"?（解读 {cmd}）", result)
    return True


def _execute_checked(command: str, cfg: BackendConfig | None = None,
                     display=None, memory: Memory | None = None) -> tuple[int, str]:
    """执行命令并处理失败：未安装 → 安装引导；其它失败 → 可按 ? 诊断。

    display：可选输出展示回调（透传 run_captured）。AI 生成的命令传入折叠展示，
    用户自己敲的命令默认 None 全量回显。返回 (退出码, 输出) 供登记进记忆。
    memory：可选对话记忆，透传给 ? 触发的诊断（让诊断看到对话上下文，不自相矛盾）。
    """
    code, out = run_captured(command, display=display)
    # 登记「上一条被执行的命令」供裸 ? 解读/诊断（无论成功失败、无论直通还是 AI 生成）。
    # 排除用户主动 Ctrl+C（130）——那不算一次「执行了的上一条」。
    if code != 130:
        from .render import record_last_command
        record_last_command(command, code, out)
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
        note = _offer_install(miss, rerun=command, cfg=cfg, memory=memory)
        if note:
            out = (out or "") + f"\n[安装引导] {note}"
        return code, out

    # 非 127 的失败：提示可按 ? 诊断
    print(f"{C.GRAY}(退出码 {code}){C.RESET}")
    if cfg is not None:
        ans = _ask(f"{C.GRAY}按 ? 让 AI 分析原因，其它键跳过：{C.RESET}")
        # 兼容全角问号：中文输入法下 ? 常打成 ？，不兼容会被当成「其它键」静默跳过
        if ans in ("?", "？"):
            _diagnose(command, out, cfg, memory=memory)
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


# ---- 记忆落点：统一走 recorder（语义化动词），细节（Turn/looks/offload）封装在那 ----
# 兼容旧路径：aish.agent._record_turn / _finalize_command_turn / _LOOK_SUMMARY_MAX
# 仍可用（测试与外部脚本可能按旧名引用），只是转发到 recorder。
from . import recorder as _rec


def _record_turn(memory: Optional[Memory], user_text: str, ai_response: str,
                 kind: str, looked: List[tuple]) -> None:
    """统一的一轮落记忆入口（兼容包装）。kind 仅 answer 用；command 请走 _finalize。"""
    _rec.record_answer(memory, user_text, ai_response, looked)


def _finalize_command_turn(memory: Memory, user_text: str, command: str,
                           code: int, out: str, looked: Optional[List[tuple]] = None) -> None:
    """把一次「命令执行」闭环记进记忆（兼容包装，转发 recorder.record_command）。"""
    _rec.record_command(memory, user_text, command, code, out, looked)


_LOOK_SUMMARY_MAX = _rec.LOOK_SUMMARY_MAX


def handle_input(user_input: str, cfg: BackendConfig,
                 memory: Memory | None = None) -> None:
    text = user_input.strip()
    if not text:
        return

    # 元命令统一分发（与 repl 同一套）：已处理则收尾，否则继续走正常路由。
    handled, _ = _dispatch_meta(text, cfg, memory)
    if handled:
        return

    # 裸 ?（含全角 ？）的中间态：刚执行过命令 → 解读那条（指代最准）；没有最近命令
    # → 返回 False，? 落到 agentic loop 交 AI 看完整上下文自由发挥（当「嗯？/继续」用）。
    if text in ("?", "？"):
        if _explain_last_command(cfg, memory):
            return
        # 无上一条命令：不 return，继续往下走正常路由（? 会进 agentic loop 自由指代）

    route = classify(text)

    # cd / history 等内建命令不再主进程拦截——常驻真 shell 后端天然持久处理
    # （cd 改 shell 自己的工作目录经 OSC 7 读回同步提示符；history 是 shell 真实历史）。
    # 直接走 COMMAND 直通进常驻 shell 即可。

    if route == Route.COMMAND:
        # 用户自己敲的命令直接执行；同时记进记忆（系统状态变了，AI 后续该知道）
        # 传 memory：失败按 ? 诊断时，诊断能看到对话上下文（不与已聊过的结论矛盾）。
        code, out = _execute_checked(text, cfg, memory=memory)
        # fullscreen 标记：全屏(vim/top)与行式交互(ssh/telnet)都 capture=False、无可折叠
        # 捕获文本——记忆据此说「交互执行」而非误导性的「无输出」。
        from .executor import is_fullscreen_command, is_line_interactive_command
        _rec.record_user_command(
            memory, text, code, out,
            fullscreen=is_fullscreen_command(text) or is_line_interactive_command(text))
        return

    # 首词是没装的命令：跳过 AI，直接给安装引导。
    # 同样记进记忆——「建议 brew install X、用户取消/装了」是后续「这个/刚才为什么
    # 没装上」追问的上下文核心；不记则该轮对 AI 不可见（status 前后记忆轮数不变）。
    if route == Route.NOT_INSTALLED:
        cmd_name = text.split()[0]
        # 前置拦截：包**已装**但「包名≠命令名」（miniconda→conda）——which 查不到命令、
        # L1 resolve 也查无，路由会误判成 NOT_INSTALLED。但 is_installable 的闸2
        # （is_pkg_installed）本该拦住它；这里再兜底一次，直接转 LLM 如实解释真实命令名，
        # 绝不重复走安装（「已装还提示装」第三形态的终端出口）。
        from .executor import is_pkg_installed
        if is_pkg_installed(cmd_name):
            _explain_installed_pkg(cmd_name, cfg, memory)
            return
        note = _offer_install(cmd_name, rerun=text, cfg=cfg, memory=memory)
        _rec.record_not_installed(memory, text, cmd_name, note)
        return

    # 首词是「命令形状」但常驻 shell 查无、也不可再装。两种截然不同的情况要分开：
    #   (a) 包**已装**但包名≠命令名（miniconda→conda）——它有命令，只是不叫这个名。
    #       转 LLM 如实告知真实命令名（用户多半想用它的功能，不是真要装）。
    #   (b) 真的哪都没有——如实告知「未定义」，给建设性建议，绝不静默丢给 AI 瞎编一条命令
    #       （这就是「ll 被编成 brew install lla」的修复：先查清，再说话）。
    if route == Route.UNDEFINED:
        cmd_name = text.split()[0]
        from .executor import is_pkg_installed
        if is_pkg_installed(cmd_name):
            _explain_installed_pkg(cmd_name, cfg, memory)
            return
        print(f"{C.YELLOW}⚠️  `{C.BOLD}{cmd_name}{C.RESET}{C.YELLOW}` 未定义：不是命令、别名或函数，包管理器里也查不到。{C.RESET}")
        pm = detect_pkg_manager()
        hint = f"（已查当前 shell 与 {pm['name']}）" if pm else "（已查当前 shell）"
        print(f"{C.GRAY}{hint} 若你本意是条命令，可能名字记错了；若想定义快捷方式，如：alias {cmd_name}='…'；或直接用自然语言描述想做什么。{C.RESET}")
        if memory is not None:
            _rec.record_answer(
                memory, text,
                f"`{cmd_name}` 未定义：不是命令/别名/函数，包管理器也查不到。已如实告知用户并建议（定义别名或用自然语言描述需求）。")
        return

    # 「问 aish 自身」（能力/是什么/怎么用）→ 走专用自我介绍通路。
    # 必须拦在翻译/agentic loop 之前：那套 system prompt 有「绝不自我介绍」铁律、
    # 只输出 LOOK/CMD/ANSWER 动作——「你有哪些能力」会被强行答成命令清单（答非所问）。
    if route == Route.ABOUT:
        if cfg.provider == "none":
            print(f"{C.YELLOW}自我介绍需要 AI 后端（当前为仅命令模式）。{C.RESET}")
            print(f"{C.GRAY}我是 aish：一个完整的 AI Shell。/help 看可用命令；"
                  f"aish --config 配上后端后可自然语言交互。{C.RESET}")
            return
        print(f"{C.GRAY}🤖 aish 自我介绍…{C.RESET}")
        try:
            from .llm import answer_about_aish
            intro = answer_about_aish(text, cfg)
        except LLMError as e:
            print(f"{C.RED}❌ {e}{C.RESET}")
            return
        except KeyboardInterrupt:
            print(f"\n{C.GRAY}已取消。{C.RESET}")
            return
        if not intro:
            print(f"{C.RED}❌ 没能生成介绍。{C.RESET}")
            return
        render_markdown(intro)
        if memory is not None:
            _rec.record_answer(memory, text, intro)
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
        # 即时/无记忆模式（单条调用）：把「无记忆、可用 LOOK 主动查」的
        # 情境指引并入当前这条输入（而不是单独一条 user 消息）——否则 history 为空时
        # 会出现「情境(user) + 输入(user)」两条相连，破坏 Anthropic 的角色交替约束。
        text = f"{_EPHEMERAL_CONTEXT}\n\n【用户的提问】\n{text}"
    looks_used = 0                   # 已自主执行的只读命令数
    actions_used = 0                 # 自主动作总数（LOOK+CMD 合计），防失控死循环
    executed_cmds = set()            # 本轮 loop 已执行过的命令，用于防空转提示
    code_success_seen = False        # 本轮是否已有命令成功执行（退出码 0）——成功后模型
                                     # 再重复同一条即触发硬刹车收尾
    looked: List[tuple] = []         # 本轮 AI 自主探查结果 [(cmd, out), ...]，落记忆用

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
                if final.text:
                    render_markdown(final.text)
                else:
                    print(f"{C.RED}❌ AI 没能给出结论。{C.RESET}")
                if memory is not None and final.text:
                    _record_turn(memory, text, final.text, "answer", looked)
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
                render_markdown(result.text)
                if memory is not None:
                    _record_turn(memory, text, result.text, "answer", looked)
            else:
                print(f"{C.RED}❌ AI 没有给出回应，换个说法试试。{C.RESET}")
            return

        # A0) ASK：意图模糊、缺只有用户才知道的关键参数（要哪个文件/去哪台/确认歧义），
        #    AI 主动澄清。把问题抛给用户、回答喂回 loop 继续——不再靠反复 LOOK 猜。
        #    ASK 不计入空转（它是有效推进），但仍受 MAX_TOTAL_ACTIONS 总闸兜底。
        if result.kind == "ask":
            question = result.text
            if not question:
                return
            ans = _ask(f"{C.BLUE}🤖 {question}{C.RESET} ")
            if ans is None:
                # 用户中断（Ctrl+C/Ctrl+D）→ 取消本轮，不强行继续
                print(f"{C.GRAY}已取消。{C.RESET}")
                return
            # 把「AI 问了什么 + 用户答了什么」都喂回历史，AI 据此继续（该给 CMD 了）。
            history.append({"role": "assistant", "content": f"ASK: {question}"})
            history.append({"role": "user", "content": f"[我的回答] {ans}"})
            actions_used += 1
            continue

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
                # 静默摘要 + 完整版进暂存（/o 回看）：AI 看过的几百行不刷屏。
                # 完整输出仍进 looked/history 回喂 AI——展示与数据分离。
                code, out = run_captured(
                    look_cmd,
                    display=lambda t: render_output(t, look_cmd, 0))
                record_last(look_cmd, out)
                looked.append((look_cmd, out))   # 收集进本轮记忆（跨轮可见的关键）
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
                if final.text:
                    render_markdown(final.text)
                else:
                    print(f"{C.RED}❌ AI 没能给出结论。{C.RESET}")
                print(f"{C.GRAY}（我已探查 {looks_used} 轮。想让我继续深入，输入「继续」。）{C.RESET}")
                if memory is not None:
                    _record_turn(memory, text, final.text, "answer", looked)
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
            repeated = command in executed_cmds      # 本轮 loop 是否已执行过同一条
            if repeated and code_success_seen:
                # 硬刹车（兜底，防模型不理 prompt 规则 6/7）：已成功执行过且模型又要
                # 重复同一条 → 不再问用户、直接代它收尾。这是「ls→ls -l→ls -la 空转」
                # 的熔断器：模型没收尾欲时，代码强制收尾。
                print(f"{C.GRAY}（已完成，不再重复执行 `{command}`。）{C.RESET}")
                if memory is not None:
                    _record_turn(memory, text, f"CMD: {command}（已完成，自动收尾）",
                                 "answer", looked)
                return
            actions_used += 1
            executed_cmds.add(command)
            code, out = _execute_checked(
                command, cfg,
                display=lambda t: render_output(t, command, 0),
                memory=memory)
            record_last(command, out)
            if code == 0:
                code_success_seen = True             # 已有成功执行：再重复同一条将触发硬刹车
            if memory is not None:
                _finalize_command_turn(memory, text, command, code, out, looked)
            # 命令执行完，把结果回喂临时历史。**默认让它收尾**：成功即要求 ANSWER，
            # 不再发「继续 LOOK/CMD」的开放式邀请——那是模型原地空转的诱因。
            history.append({"role": "assistant", "content": f"CMD: {command}"})
            if code == 0:
                followup = (
                    f"[执行结果] 命令 `{command}`，退出码 0（成功），执行于 {_now()}。"
                    f"\n输出：\n{out or '（无输出）'}"
                    "\n命令已成功、用户要的东西已显示。**直接 ANSWER: 一句话确认完成即可**——"
                    "不要再执行任何命令，也不要换成它的变体（除非上面输出明显没满足用户）。"
                )
            else:
                followup = (
                    f"[执行结果] 命令 `{command}`，退出码 {code}（失败），执行于 {_now()}。"
                    f"\n输出：\n{out or '（无输出）'}"
                    "\n命令失败了。分析原因：若能换一条命令解决则 CMD:（只换一条），"
                    "否则 ANSWER: 说明失败原因与建议。"
                )
            history.append({"role": "user", "content": followup})
            continue
        else:
            print(f"{C.GRAY}已取消。{C.RESET}")
            if memory is not None:
                _record_turn(memory, text, f"CMD: {command}（用户取消未执行）",
                             "answer", looked)
            return
