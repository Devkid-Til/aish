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


def _execute_checked(command: str, cfg: BackendConfig | None = None,
                     display=None) -> tuple[int, str]:
    """执行命令并处理失败：未安装 → 安装引导；其它失败 → 可按 ? 诊断。

    display：可选输出展示回调（透传 run_captured）。AI 生成的命令传入折叠展示，
    用户自己敲的命令默认 None 全量回显。返回 (退出码, 输出) 供登记进记忆。
    """
    code, out = run_captured(command, display=display)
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


def _is_cd(text: str) -> bool:
    """是否为 cd 命令（首词是 cd）。只处理「纯 cd」——cd 与别的命令用 &&/; 串联
    时不拦截（那是子进程内的一次性 cd，不影响主进程，照常子进程跑）。"""
    parts = text.strip().split()
    return bool(parts) and parts[0] == "cd" and not any(
        op in text for op in ("&&", ";", "|", "||"))


def _do_cd(text: str, memory: Memory | None) -> None:
    """在主进程执行 cd：os.chdir 改自身工作目录，让 cd 跨命令持续。

    支持：cd（无参→家目录）、cd ~、cd -（回上次目录）、相对/绝对路径。
    目标不存在或不是目录时像 shell 一样报错（不退 REPL）。结果记进记忆。
    """
    import os
    parts = text.strip().split(None, 1)
    arg = parts[1].strip() if len(parts) > 1 else ""

    prev = os.getcwd()
    if not arg or arg == "~":
        target = os.path.expanduser("~")
    elif arg == "-":
        target = os.environ.get("OLDPWD") or prev
    else:
        target = os.path.expanduser(arg)
        if not os.path.isabs(target):
            target = os.path.normpath(os.path.join(prev, target))

    if os.path.isdir(target):
        os.environ["OLDPWD"] = prev
        os.chdir(target)
        code, out = 0, os.getcwd() + "\n"
        print(f"{C.GRAY}{os.getcwd()}{C.RESET}")
    else:
        code, out = 1, f"cd: 没有那个目录：{arg}\n"
        print(f"{C.RED}cd: 没有那个目录：{C.BOLD}{arg}{C.RESET}")
    _rec.record_user_command(memory, text, code, out)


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

    route = classify(text)

    # cd 是 shell 内建命令，改的是 shell 自己的工作目录。若交给子进程跑，目录
    # 改动随子进程退出即失效（aish 主进程目录不变，下条 pwd 还在原地）。故在
    # 主进程拦截：os.chdir 改自己的目录，子进程继承，cd 才能持续、提示符跟着变。
    if route == Route.COMMAND and _is_cd(text):
        _do_cd(text, memory)
        return

    if route == Route.COMMAND:
        # 用户自己敲的命令直接执行；同时记进记忆（系统状态变了，AI 后续该知道）
        code, out = _execute_checked(text, cfg)
        from .executor import is_fullscreen_command
        _rec.record_user_command(memory, text, code, out,
                                 fullscreen=is_fullscreen_command(text))
        return

    # 首词是没装的命令：跳过 AI，直接给安装引导。
    # 同样记进记忆——「建议 brew install X、用户取消/装了」是后续「这个/刚才为什么
    # 没装上」追问的上下文核心；不记则该轮对 AI 不可见（status 前后记忆轮数不变）。
    if route == Route.NOT_INSTALLED:
        cmd_name = text.split()[0]
        note = _offer_install(cmd_name, rerun=text)
        _rec.record_not_installed(memory, text, cmd_name, note)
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
            actions_used += 1
            repeated = command in executed_cmds      # 本轮 loop 是否已执行过同一条
            executed_cmds.add(command)
            code, out = _execute_checked(
                command, cfg,
                display=lambda t: render_output(t, command, 0))
            record_last(command, out)
            if memory is not None:
                _finalize_command_turn(memory, text, command, code, out, looked)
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
                _record_turn(memory, text, f"CMD: {command}（用户取消未执行）",
                             "answer", looked)
            return
