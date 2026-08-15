"""核心处理：命令执行 + 失败引导 + agentic loop（AI 自主探查/操作）。

handle_input 是 REPL 与单条模式的统一入口。流程：
  元命令分发（meta._dispatch_meta）→ 路由（router.classify）→
  命令直通 / 未安装引导 / agentic loop（LOOK/CMD/ANSWER）。

测试可 patch 本模块的全局名（interpret / run_captured / confirm / classify /
_execute_checked / _offer_install 等）来替换外部交互，无需联网、不真跑命令。
"""

from __future__ import annotations

import re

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
# 注意：这两个是**默认值**，运行时可被 ~/.config/aish/settings.json 覆盖
# （load_settings，见 config.py）；保留模块级常量是为兼容旧引用（cli.py 再导出、测试）。
MAX_LOOK_ROUNDS = 5
# 自主动作总上限（LOOK+CMD 合计）：防 AI 失控一直返回 SAFE 命令（confirm 对 SAFE
# 直接放行、无用户干预）而无干预空转烧 API。到顶强制收尾，留「继续」活口。
MAX_TOTAL_ACTIONS = 10


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _cmd_fingerprint(command: str) -> tuple:
    """命令的「意图指纹」：可执行名 + 位置参数集合（忽略旗标）。

    `ls` / `ls -l` / `ls -la` 指纹相同——「换着旗标重复探查同一目标」的空转
    （ls→ls -l→ls -la 惨案的变体）靠它识别：精确字符串匹配会被旗标绕过。
    旗标被忽略是因为它们通常是「看法的细化」而非「目标的改变」；
    管道/重定向的符号与后续词经 shlex 保留为普通 token，自然并入指纹，
    `a | grep x` 与 `a | grep y` 不会撞。解析失败退回原串（保守，不误判）。

    位置参数里再滤掉 `KEY=VALUE` 形 token：它们几乎总是旗标的值或环境赋值
    （`-o StrictHostKeyChecking=no`、`FOO=bar`），不是「目标」。不滤的话，
    `ssh-copy-id host` 与 `ssh-copy-id -o A=b host` 会被判成不同意图，
    「失败后叠加旗标重试」就能绕过重复刹车（ssh-copy-id 连环失败案的逃法）。
    """
    import shlex
    try:
        parts = shlex.split(command)
    except ValueError:
        return (command,)
    if not parts:
        return (command,)
    head, args = parts[0], parts[1:]
    positional = frozenset(
        a for a in args if not a.startswith("-") and "=" not in a
    )
    return (head, positional)


def _log_brake(kind: str, detail: str) -> None:
    """刹车命中写 JSONL 日志（best-effort，绝不阻断主流程）。

    为什么记：撞闸频率是调阈值的唯一依据——行业经验是「逐条记录截断，
    >5% 的撞闸率说明阈值太紧或模型收尾欲太差」。不记则阈值永远是猜的。
    查法：`cat ~/.config/aish/brakes.jsonl`（或 /status 之外手动统计 kind 分布）。
    """
    try:
        import json as _json
        from .config import CONFIG_DIR, BRAKES_LOG
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with open(BRAKES_LOG, "a", encoding="utf-8") as f:
            f.write(_json.dumps(
                {"ts": _now(), "kind": kind, "detail": detail[:200]},
                ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---- LLM 提案命令的形状校验（static-first，CARE 原则：静态规则先拦明显不是命令的）----
# 占位符模板：user@host / <…> / path/to/… / YOUR_TOKEN 这类「示意值」——
# 执行模板注定失败（真机：修复命令 `ssh user@host` 被照跑，host 当然解析不了）。
_PLACEHOLDER_RE = re.compile(
    r"<[^>]+>|\buser@host\b|\bpath/to/|\byour[-_][a-zA-Z]+|\bYOUR_[A-Z_]+\b"
    r"|\bexample\.(?:com|org|net)\b")

# 全角标点：真实命令的参数里几乎不会出现（中文文件名也很少带），
# 出现即强烈暗示这是自然语言句子而非命令（「SSH 基本用法：」之死）。
_FULLWIDTH_PUNCT = "：，。、；！？（）【】「」『』—…"

# 中文口语短句标记：命令的**参数可以是中文名**（`mkdir 备份`），但几乎不会是
# 第一人称/对话式的口语短句（「我看看」「试试」「你可以」）。出现即说明命令尾巴
# 混进了解释性口水话（真机：`ssh-copy-id jiaqi@host 我看看 config` 被照跑，
# 「我看看」成了多余主机名参数）。只列对话动词短语，不收 应该/如果 这类可能
# 作检索词的词（`grep 应该 file` 是合法的），把误伤压到最低。
_COLLOQUIAL_RE = re.compile(
    r"我看看|我看下|我来看看|让我|我们|试试|试一下|试试看|来看下|来看一下"
    r"|你可以|你先|你需要|需要的话|记得|别忘了")


def _command_shape_issue(command: str) -> str:
    """LLM 提案的命令若「不像能跑的」，返回原因；像则返回空串。

    只拦明显不是命令的（过不代表安全——风险分级与 confirm 照常）：
      多行 / 全角标点 / 命令头含非 ASCII / 占位符模板 / 尾巴混中文口语短句。
    注意放行合法形态：`mkdir 备份`（中文参数）、`./run.sh`、`~/bin/x` 都该过——
    所以只查**命令头**（首 token）的 ASCII，参数里的中文名词不管（只拦口语短句）。
    """
    cmd = (command or "").strip()
    if not cmd:
        return "空命令"
    if "\n" in cmd:
        return "包含多行——命令应只有一行"
    head = cmd.split()[0]
    if any(ord(ch) > 127 for ch in head):
        return "命令头含非 ASCII 字符——像自然语言而非命令"
    if any(p in cmd for p in _FULLWIDTH_PUNCT):
        return "含全角标点——像自然语言而非命令"
    if _COLLOQUIAL_RE.search(cmd):
        return "尾巴混入了中文口语短句（如「我看看」「试试」）——是解释不是命令"
    if _PLACEHOLDER_RE.search(cmd):
        return "含占位符模板（如 user@host、<…>）——是示意值，不是真实目标"
    return ""


def _output_or_uncaptured_note(command: str, output: str) -> str:
    """诊断/解读用的输出文本：交互命令真的没捕获到时，空输出 ≠ 没有输出。

    双轨捕获上线后，行式交互（ssh/telnet）正常都有尾部+日志指针，这里只剩
    两个盲区：真·全屏命令（vim/top，alt-screen 涂鸦无文本价值）与后端异常
    回落。此时把空输出换成显式标注喂给 AI——防它把「没数据」脑补成
    「没有错误输出」（真机幻觉：ssh 报错历历在目，AI 却说「没有产生任何错误输出」）。
    """
    if (output or "").strip():
        return output
    from .executor import is_fullscreen_command, is_line_interactive_command
    if is_fullscreen_command(command) or is_line_interactive_command(command):
        return ("（该命令以交互方式执行，输出未被捕获——用户在终端上可能看到了错误，"
                "但你看不到。不要断言「没有错误输出」；如实说明这一点，"
                "并请用户把终端上的错误信息贴出来。）")
    return output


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


def _ssh_auth_fact(command: str, output: str) -> str:
    """「Permission denied (publickey)」场景下，查清本机的 SSH 凭据现状，给诊断当事实依据。

    返回可并入诊断输入的中文事实串；非该场景 / 本机无任何凭据线索 → 返回空串（不附加）。

    为什么需要：裸 `ssh user@ip` 失败后，诊断若只看到「服务器只收公钥」这行字，容易
    往最坏的「死锁、只能走带外」上猜——但本机 ~/.ssh/config 里可能早就配好了对应
    Host 与专用密钥（cc-jiaqi 惨案：正确答案是用 `ssh cc-jiaqi`，不是去控制台粘公钥）。
    先把本机凭据查清楚再让 AI 说，它才会给「换把已配好的 key」而非空谈死锁。
    纯本地静态读取（列 .pub 文件名 + 解析 config 的 Host/HostName/IdentityFile），
    不读私钥内容、不联网。读取失败即返回空串，绝不影响诊断主流程。
    """
    if "publickey" not in (output or ""):
        return ""
    from pathlib import Path
    ssh_dir = Path.home() / ".ssh"
    try:
        pubs = sorted(p.stem for p in ssh_dir.glob("*.pub"))   # 公钥名（不含 .pub）
    except OSError:
        pubs = []

    # 解析 config：Host 块 → {host, hostname, identityfile}。宽松逐行解析，
    # Host * 通配块跳过（不含具体主机映射）；注释/空行忽略。
    hosts = []
    try:
        cfg_text = (ssh_dir / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        cfg_text = ""
    cur = None
    for raw in cfg_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        key, val = parts[0].lower(), parts[1].strip()
        if key == "host":
            if cur and cur.get("host"):
                hosts.append(cur)
            cur = {"host": val} if "*" not in val else None
        elif cur is not None:
            if key == "hostname":
                cur["hostname"] = val
            elif key == "identityfile":
                cur["identity"] = val
            elif key == "user":
                cur["user"] = val
    if cur and cur.get("host"):
        hosts.append(cur)

    if not pubs and not hosts:
        return ""

    facts = ["已查证本机 SSH 凭据现状（诊断/修复必须据此，不得无视）："]
    if pubs:
        facts.append("  可用公钥：" + "、".join(f"`{k}`" for k in pubs))
    else:
        facts.append("  本机 ~/.ssh 下没有任何公钥（.pub）。")
    if hosts:
        facts.append("  ~/.ssh/config 里已配置的 Host：")
        for h in hosts:
            desc = f"    `{h['host']}`"
            detail = []
            if h.get("user") or h.get("hostname"):
                detail.append(f"{h.get('user','')}@{h.get('hostname','')}".strip("@"))
            if h.get("identity"):
                detail.append(f"密钥 {h['identity']}")
            if detail:
                desc += "（" + "，".join(detail) + "）"
            facts.append(desc)
        facts.append("  → 若目标主机在上面的 config 里，优先建议 `ssh <Host别名>` 或"
                     " `ssh -i <对应密钥> user@host`，而不是断言死锁/走带外。")
    else:
        facts.append("  ~/.ssh/config 不存在或无具体 Host 配置。")
    return "\n".join(facts)


def _recent_chain_fact(current_command: str) -> str:
    """把最近几条被执行的命令（不含当前这条）整理成一段事实，喂给 ? 诊断。

    级联失败的根因常埋在前面几条（cd 错目录 → 后续全炸；先 set -e 失败 → 环境已坏），
    只看最后一条会误诊。每条给「命令 + 退出码 + 首行输出摘要」，紧凑但够定位。
    没有更早的命令 → 返回空串（不附加）。
    """
    from .render import recent_commands
    chain = [r for r in recent_commands() if r["command"] != current_command]
    if not chain:
        return ""
    lines = ["【最近执行过的命令链】（旧→新，供判断是否为级联失败）"]
    for r in chain:
        gist = ""
        out = (r.get("output") or "").strip()
        if out:
            gist = " → " + out.splitlines()[0].strip()[:60]
        lines.append(f"  `{r['command']}`（退出码 {r['code']}）{gist}")
    return "\n".join(lines)


def _fix_already_failed(fix: str):
    """fix 是否属于「已经失败过、不该再原样重试」的方案。命中返回那条记录，否则 None。

    与主循环空转刹车共用同一指纹原语（_cmd_fingerprint），但读的是**跨轮**状态
    _RECENT_CMDS——诊断重复发生在多次按 ? 之间（跨轮），主循环单轮的 fp_counts
    看不到。语义也相反：主循环刹「成功后换皮再来」，这里刹「失败后原样重试」。

    指纹对旗标是盲的，这既是特性也是陷阱：
      - ssh-copy-id 叠 `-o` 旗标蒙混 → 旗标是幌子，该刹；
      - `fc -；`（打错）→ `fc -l`（正解）→ 旗标**就是修复点**，不该刹。
    二者指纹相同分不开，故采用与主循环同一尺度——**允许一次变体尝试，同一意图
    已失败 ≥2 次才刹**；只有「逐字同串」的失败重试才第一次就刹（一模一样再跑
    大概率还是同样的错）。
    """
    from .render import recent_commands
    fp = _cmd_fingerprint(fix)
    fails = [r for r in recent_commands()
             if r["code"] not in (0, None)
             and _cmd_fingerprint(str(r["command"])) == fp]
    if not fails:
        return None
    for r in fails:                                  # 逐字同串 → 直接刹
        if str(r["command"]).strip() == fix.strip():
            return r
    return fails[-1] if len(fails) >= 2 else None    # 变体：失败 ≥2 次才刹


# 降安全旗标：「为让报错消失而牺牲安全」的选项。命中不一律禁（一次性 VM、自动化
# 首连确有需要），但要把「被关掉的安全保证」摆到台面上显式确认，而非混在普通
# Y/n 确认里一键放过。值是「被牺牲的东西」，直接念给用户听。
_SECURITY_LOWERING = [
    ("stricthostkeychecking=no", "SSH 主机身份核验（失去它，冒充服务器的中间人你不会察觉）"),
    ("stricthostkeychecking=off", "SSH 主机身份核验"),
    ("--insecure", "TLS 证书校验（传输可被窃听/篡改）"),
    ("sslverify=false", "HTTPS 证书校验"),
    ("--check-certificate=false", "TLS 证书校验"),
    ("--trust-server-cert", "TLS 证书校验"),
    ("node_tls_reject_unauthorized=0", "Node 的 TLS 证书校验"),
    ("--allow-unauthenticated", "软件包签名核验（可能装到被篡改的包）"),
    ("--no-gpg-check", "软件包签名核验"),
    ("--nogpgcheck", "软件包签名核验"),
    ("--no-verify", "签名校验"),
]


def _security_lowering_note(command: str) -> str:
    """检测命令里「为消除报错而牺牲安全」的旗标，返回一句「被关掉的是什么」；没有返回空串。"""
    import shlex
    low = command.lower()
    for pat, what in _SECURITY_LOWERING:
        if pat in low:
            return what
    # 短旗标按 token 精确匹配，防误伤（-k 不能被 --check 之类的长串撞上）
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    if any(t == "-k" for t in tokens):
        return "TLS 证书校验（curl -k/--insecure）"
    if tokens and tokens[0] == "chmod" and any("777" in t for t in tokens):
        return "文件权限最小化（chmod 777 = 任何人可读写执行）"
    return ""


def _rediagnose_for_different(command: str, output: str, cfg: BackendConfig,
                              history, base_fact: str,
                              failed_fix: str, prev) -> str:
    """修复方案与已失败方案撞指纹时，让 AI 反思换思路，返回新的修复命令（无则空串）。

    反思要点（MARCO 式把拒绝原因喂回去）：明确告知上个方案已实际失败、禁止只叠加
    旗标（尤其降安全旗标）蒙混，要根本性不同的思路；若原理性走不通（需先登录才能
    配置登录的死锁），要它明说死锁并指出带外途径，而不是再给一条会失败的命令。
    """
    from .llm import diagnose_failure, parse_diagnosis
    nudge = (f"【重要】你刚才建议的修复 `{failed_fix}` 已经实际执行过并失败"
             f"（退出码 {prev['code']}）。不要重复它，也不要只给它叠加旗标"
             f"（尤其是 -o StrictHostKeyChecking=no 这类关闭安全校验的）来蒙混。"
             f"请分析它为什么治标不治本，给一条根本性不同的修复；如果这个问题在当前"
             f"通道下原理性无法解决（例如要先能登录才能配置登录），请只输出「原因：」"
             f"说明这是死锁并指出可用的带外途径，不要再给「修复：」命令。")
    fact = (base_fact + "\n\n" if base_fact else "") + nudge
    try:
        result = diagnose_failure(command, output, cfg, history=history, extra_fact=fact)
    except LLMError:
        return ""
    if not result:
        return ""
    reason, fix = parse_diagnosis(result)
    if reason:
        render_markdown(reason)        # 反思后的新结论也展示（死锁说明走这条路呈现）
    return fix


def _diagnose(command: str, output: str, cfg: BackendConfig,
              memory: Memory | None = None) -> None:
    """命令失败后按 ? 触发：AI 分析原因并给修复建议。

    memory：可选对话记忆——传给诊断让 AI 看到「我们刚才聊过什么」，避免与已有上下文
    矛盾地瞎猜（否则用户刚被告知答案，诊断又给出重复/错误的「修复」，自相矛盾）。
    """
    print(f"{C.GRAY}🤖 AI 分析中…{C.RESET}")
    # 交互命令（ssh/telnet/vim…）capture=False，空输出≠没有错误——换成显式标注再喂 AI，
    # 防「没数据」被脑补成「无错误输出」（真机幻觉的另一半根因）。
    output = _output_or_uncaptured_note(command, output)
    history = memory.to_messages() if memory is not None else None
    # 三层递进的权威结论喂给诊断：若是「command not found」，先查清这个词在本 shell
    # 到底是什么（别名/函数/命令/无），让 AI 据此说实话——而不是无视它瞎编一条
    # 「brew install lla」式的修复（ll 惨案的修复：诊断要带已查证的事实）。
    fact = _command_not_found_fact(command, output)
    # SSH 公钥拒绝：附上本机 key/config 现状——防「没查本机凭据就宣判死锁」。
    ssh_fact = _ssh_auth_fact(command, output)
    if ssh_fact:
        fact = (fact + "\n" if fact else "") + ssh_fact
    # 级联失败可见性：附上最近几条命令链（不含当前这条），失败常是前面埋的雷
    # （cd 错目录→后续全炸）。只看最后一条会误诊。
    chain = _recent_chain_fact(command)
    if chain:
        fact = (fact + "\n" if fact else "") + chain
    try:
        from .llm import diagnose_failure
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
    render_markdown(reason)            # 原因按 markdown 渲染进框（与 AI 回答同呈现）

    if fix:
        # 形状校验：修复建议是解释性文字/占位符模板时，降级为纯文本展示，绝不执行
        # （真机惨案：整句中文「无法给出确切修复命令——需要先看到实际错误（如
        # `Permission denied`…）」被当命令跑，反引号触发的命令替换炸出一串
        # command not found，进而诱出「brew install Permission」）。
        issue = _command_shape_issue(fix)
        if issue:
            _log_brake("fix_shape_rejected", fix)
            # 修复槽里装的其实是自然语言指引（死锁的带外方案等）→ 当解释渲染进框，
            # 直接给用户读，不加「未执行」的机器注脚（它又没被当命令跑，无需声明）。
            render_markdown(fix)
            if "占位符" in issue:
                # 看着像命令但含示意值：提醒换成真实值再用，防照抄。
                print(f"{C.GRAY}（含占位符——把 user@host 这类换成真实值再用。）{C.RESET}")
            return

        # 重复刹车（与主循环空转刹车同一指纹原语，但读跨轮状态、刹「失败后重试」）：
        # 同一方案已失败过 → 不原样执行，先让 AI 反思换思路；反思后仍是同一失败方案
        # → 判定死胡同，如实告知并停下（用户仍可手动重跑——这只是不再自动执行）。
        prev = _fix_already_failed(fix)
        if prev is not None:
            _log_brake("fix_repeat_failed", fix)
            print(f"{C.GRAY}（这个方案刚才已失败：`{prev['command']}` 退出码 "
                  f"{prev['code']}。让 AI 换个思路…）{C.RESET}")
            new_fix = _rediagnose_for_different(
                command, output, cfg, history, fact, fix, prev)
            if new_fix and not _command_shape_issue(new_fix) \
                    and _fix_already_failed(new_fix) is None:
                fix = new_fix                          # 采纳了根本性不同的新方案
            else:
                print(f"{C.YELLOW}此路似乎不通：同一思路反复失败。{C.RESET}")
                print(f"{C.GRAY}这类问题常需带外通道（控制台/面板粘公钥、让管理员处理、"
                      f"或用已授权的其他凭据），而非在命令行继续微调。若只是网络抖动等"
                      f"瞬时故障，可手动重跑原命令。{C.RESET}")
                return

        # 降安全旗标：把「用安全换通畅」的交易显式化——升级为逐字 yes 确认，
        # 并明说被关掉的是什么，不混在普通 Y/n 里放过。
        sec = _security_lowering_note(fix)
        risk = assess_risk(fix)
        print(f"{C.BLUE}💡 修复命令{C.RESET} {C.BOLD}{fix}{C.RESET}")
        if sec:
            print(f"{C.YELLOW}⚠️  此命令含降安全旗标，会关闭{sec}{C.RESET}")
            ans = _ask("确认要这样做吗？输入 yes 才会执行 [yes/N]: ")
            if ans is not None and ans.lower() == "yes":
                _execute_checked(fix, cfg, memory=memory)
            else:
                print(f"{C.GRAY}已取消。{C.RESET}")
            return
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
        # 交互命令的空输出换成「未捕获」标注（同 _diagnose，防空数据被脑补成无输出）
        out_text = _output_or_uncaptured_note(cmd, str(last["output"] or ""))
        result = explain_command(cmd, int(last["code"] or 0), out_text, cfg)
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
    # 绝对路径（miss 以 / 开头）跳过命令缺失诊断：shell 已报 no such file / is a
    # directory，够清楚了；路径不是「命令名」，再查包管理器只会得出「不是命令/别名/
    # 函数」这种答非所问的废话（真机 /usage 惨案：zsh 已说 no such file，aish 又补一句）。
    if miss and not miss.startswith("/"):
        # L2 闸（与路由路径同一道，对齐 Ubuntu command-not-found / Homebrew handler
        # 的「先查库再建议」哲学）：只有「真实存在、可安装」的包才提安装。
        # 此前没有这道闸——正则从失败输出里抓到什么词都敢建议 brew install
        # （真机惨案：反引号爆炸报出 "command not found: Permission" →
        # 竟建议 brew install Permission）。
        from .executor import is_installable, is_pkg_installed, package_provided_command
        if is_installable(miss):
            # 安装引导的交互（建议/取消/成败）并入输出——否则模型在后续「这个/刚才」
            # 追问里看不到「用户想装又取消」这段闭环，指代会丢。
            note = _offer_install(miss, rerun=command, cfg=cfg, memory=memory)
            if note:
                out = (out or "") + f"\n[安装引导] {note}"
            return code, out
        # 不可装分两种：已装但「包名≠命令名」（miniconda→conda）→ 指出真实命令名；
        # 真不存在 → 如实告知，不提安装。都并入输出（记忆可见），再落到 ? 诊断提示。
        if is_pkg_installed(miss):
            real = package_provided_command(miss)
            note = (f"`{miss}` 这个包已安装，但它不提供名为 `{miss}` 的命令"
                    + (f"——真实命令是 `{real}`。" if real else "。"))
        else:
            note = f"`{miss}` 不是命令/别名/函数，包管理器里也查不到——它不存在，不提供安装建议。"
        print(f"{C.GRAY}{note}{C.RESET}")
        out = (out or "") + f"\n[查证] {note}"

    # 失败的诊断分流：
    #   退出码 ≥2 且非「命令未找到」（miss 为 None，即 127 已在上面单独给了权威结论）→
    #     自动诊断，不等用户按 ?（auto_diagnose 可关）。grep/diff 的 1 是「没匹配/有差异」
    #     的正常语义而非错误，不自动诊断。
    #   其余失败（含 1、含 127 未找到）→ 保留「按 ? 诊断」的手动入口。
    print(f"{C.GRAY}(退出码 {code}){C.RESET}")
    if cfg is not None:
        from .config import load_settings
        auto = load_settings().get("auto_diagnose", True)
        if auto and miss is None and code >= 2:
            _diagnose(command, out, cfg, memory=memory)
            return code, out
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
        # fullscreen 标记只给真·全屏（vim/top，alt-screen 涂鸦无文本可捕获）——
        # 行式交互（ssh/telnet）已有双轨捕获（尾部+日志指针在 out 里），不再算盲区。
        from .executor import is_fullscreen_command
        _rec.record_user_command(
            memory, text, code, out,
            fullscreen=is_fullscreen_command(text))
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
    #   (b) 真的哪都没有——**带着已查证的证据**转 LLM 按自然语言兜底理解：输入可能是
    #       拼音（kanyixia＝看一下）或打错的命令名（sl→ls），硬编码死路提示对这类
    #       输入是说错话。证据喂在模型嘴边（禁止建议安装它），当年砍掉 LLM 兜底的
    #       根因（「ll 被编成 brew install lla」式的**无证据**瞎编）已不存在。
    #       仅当无 AI 后端时才退化为如实硬编码告知。
    if route == Route.UNDEFINED:
        cmd_name = text.split()[0]
        from .executor import is_pkg_installed
        if is_pkg_installed(cmd_name):
            _explain_installed_pkg(cmd_name, cfg, memory)
            return
        pm = detect_pkg_manager()
        pm_name = pm["name"] if pm else "包管理器"
        if cfg.provider == "none":
            print(f"{C.YELLOW}⚠️  `{C.BOLD}{cmd_name}{C.RESET}{C.YELLOW}` 未定义：不是命令、别名或函数，包管理器里也查不到。{C.RESET}")
            hint = f"（已查当前 shell 与 {pm_name}）" if pm else "（已查当前 shell）"
            print(f"{C.GRAY}{hint} 若你本意是条命令，可能名字记错了；若想定义快捷方式，如：alias {cmd_name}='…'；或直接用自然语言描述想做什么。{C.RESET}")
            if memory is not None:
                _rec.record_answer(
                    memory, text,
                    f"`{cmd_name}` 未定义：不是命令/别名/函数，包管理器也查不到。已如实告知用户并建议（定义别名或用自然语言描述需求）。")
            return
        # 有 AI 后端：把查证结论并进输入，落到下方 agentic loop 按自然语言处理。
        # 不 return——证据随 text 一起进 loop，模型回答与后续记忆都带着这条事实。
        text = (
            f"【路由已查证】用户输入的首词 `{cmd_name}` 不是命令/别名/函数，"
            f"{pm_name} 里也查不到这个名字的包——它在本机不存在。"
            f"因此：禁止建议安装它或它的任何变体，禁止假装它是真实命令。\n"
            f"请把用户的输入当自然语言理解并直接回应其意图：它可能是拼音"
            f"（如 kanyixia＝「看一下」），也可能是打错的命令名（如 sl＝ls）——"
            f"若是打错的命令名，指出最可能的正确命令；若是拼音/自然语言，正常回应。\n\n"
            f"【用户的输入】\n{text}")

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
    from .config import load_settings
    _limits = load_settings()        # 刹车阈值：settings.json 可配，缺键补默认
    max_looks = _limits["max_look_rounds"]
    max_actions = _limits["max_total_actions"]

    looks_used = 0                   # 已自主执行的只读命令数
    actions_used = 0                 # 自主动作总数（LOOK+CMD 合计），防失控死循环
    executed_cmds = set()            # 本轮 loop 已执行过的命令（精确串），用于防空转
    fp_counts: dict = {}             # 意图指纹 → 本轮执行次数（换旗标的变体也计入）
    fp_succeeded = set()             # 已成功过的意图指纹——成功后允许一次变体细化，
                                     # 再重复即「换皮空转」硬刹车
    code_success_seen = False        # 本轮是否已有命令成功执行（退出码 0）——成功后模型
                                     # 再重复同一条即触发硬刹车收尾
    looked: List[tuple] = []         # 本轮 AI 自主探查结果 [(cmd, out), ...]，落记忆用

    while True:
        # 失控刹车：自主动作总数到顶 → 强制收尾，不再给 AI 继续执行的机会。
        # 防 AI 失控一直返回 SAFE 命令（confirm 对 SAFE 直接放行）无干预空转烧 API。
        if actions_used >= max_actions:
            _log_brake("max_total_actions", f"actions={actions_used}, input={text[:120]}")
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
            except LLMError as e:
                # 收尾这一步本身挂了：已有探查成果（looked）与失败事实必须落记忆，
                # 否则本轮对后续对话整体不可见（模型会以为什么都没发生过）。
                print(f"{C.RED}❌ {e}{C.RESET}")
                if memory is not None:
                    _record_turn(memory, text,
                                 f"已达动作上限；收尾时 AI 后端请求失败（{e}），"
                                 f"未产生结论。", "answer", looked)
            except KeyboardInterrupt:
                print(f"\n{C.GRAY}已达动作上限，停止。{C.RESET}")
            print(f"{C.GRAY}（已自主执行 {actions_used} 个动作。想继续，输入「继续」。）{C.RESET}")
            return

        print(f"{C.GRAY}🤖 AI 理解中…{C.RESET}")
        try:
            result = interpret(text, cfg, history=history)
        except LLMError as e:
            print(f"{C.RED}❌ {e}{C.RESET}")
            # 失败也落记忆：否则模型不知道这轮后端请求挂了（记忆里既无 curl 也无
            # 失败），下一轮被追问「为什么执行 curl」时会矢口否认——真机发生过。
            # 记上后模型能如实解释「那是我自己的后端请求失败，不是 shell 命令」。
            if memory is not None:
                _rec.record_answer(
                    memory, text,
                    f"本轮处理中断：AI 后端请求失败（{e}）。这是 aish 调用 LLM API 的"
                    f"网络请求出错，不是执行了任何 shell 命令；本轮未产生任何动作或回答。")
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
        #    ASK 不计入空转（它是有效推进），但仍受总闸（max_actions）兜底。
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
            # 换皮空转检测：同一意图指纹（可执行名+位置参数，忽略旗标）已成功、
            # 且已执行过 ≥2 次——`ls`✓→`ls -l`→`ls -la` 式的原地打转。
            # 允许一次变体细化（拿到结果换个视角再看一眼是合理的），再重复即刹车。
            look_fp = _cmd_fingerprint(look_cmd)
            look_spin = look_fp in fp_succeeded and fp_counts.get(look_fp, 0) >= 2
            if _is_safe_look(look_cmd) and looks_used < max_looks and not look_spin:
                looks_used += 1
                actions_used += 1
                fp_counts[look_fp] = fp_counts.get(look_fp, 0) + 1
                print(f"{C.GRAY}👀 AI 自动查看:{C.RESET} {C.BOLD}{look_cmd}{C.RESET}")
                # 静默摘要 + 完整版进暂存（/o 回看）：AI 看过的几百行不刷屏。
                # 完整输出仍进 looked/history 回喂 AI——展示与数据分离。
                code, out = run_captured(
                    look_cmd,
                    display=lambda t: render_output(t, look_cmd, 0))
                record_last(look_cmd, out)
                if code == 0:
                    fp_succeeded.add(look_fp)
                looked.append((look_cmd, out))   # 收集进本轮记忆（跨轮可见的关键）
                # 探查结果回喂 AI（带时间戳），进临时历史，继续 loop
                fb = f"[查看结果] 命令 `{look_cmd}`，退出码 {code}，执行于 {_now()}。\n输出：\n{out or '（无输出）'}"
                history.append({"role": "assistant", "content": f"LOOK: {look_cmd}"})
                history.append({"role": "user", "content": fb})
                continue
            # 不安全 或 已到探查上限/换皮空转 → 不当自动 LOOK
            if (looks_used >= max_looks or look_spin) and _is_safe_look(look_cmd):
                # 策略 B：到顶强制带已有信息收尾，并留「继续」活口（策略 C）
                if look_spin:
                    _log_brake("look_spin", look_cmd)
                    brake_msg = (
                        f"你已多次查看同一目标（`{look_cmd}` 的变体），信息已经足够，"
                        "不能再执行命令了。")
                else:
                    _log_brake("max_look_rounds", f"looks={looks_used}, input={text[:120]}")
                    brake_msg = (
                        f"你已达到自动探查上限（{max_looks} 次），不能再执行命令了。")
                history.append({"role": "user", "content": (
                    brake_msg +
                    "请基于目前已经收集到的信息直接给出最好的回答；若信息仍不足，"
                    "明确说明「我查到了 X，但还差 Y」，并建议用户下一步怎么做。"
                )})
                try:
                    final = interpret(text, cfg, history=history)
                except LLMError as e:
                    # 收尾挂在后端：已有探查成果与失败事实落记忆（不同 503 一样丢整轮）。
                    print(f"{C.RED}❌ {e}{C.RESET}")
                    if memory is not None:
                        _record_turn(memory, text,
                                     f"探查收尾时 AI 后端请求失败（{e}），未产生结论。",
                                     "answer", looked)
                    return
                except KeyboardInterrupt:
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

        # 形状校验（static-first）：提案明显不是「一条能跑的命令」（多行/全角标点/
        # 中文命令头/占位符模板）时不展示、不确认、不执行——回喂原因让模型重来
        # （MARCO 的 reflection 模式）。真机惨案：「ssh怎么用」被翻成
        # CMD「SSH 基本用法：」，一个 Markdown 标题进了 shell。
        shape_issue = _command_shape_issue(command)
        if shape_issue:
            _log_brake("cmd_shape_rejected", command)
            print(f"{C.GRAY}（AI 提案不像可执行命令（{shape_issue}），已打回重做。）{C.RESET}")
            history.append({"role": "assistant", "content": f"CMD: {command}"})
            history.append({"role": "user", "content": (
                f"你给出的 CMD 不是一条可执行的命令（{shape_issue}），没有执行。"
                "若用户是在问用法/概念，请直接用 ANSWER: 给出解释；若确需执行命令，"
                "请重新给出一条真实、具体的命令——占位符（如 user@host）要换成真实值，"
                "换不了真实值就说明还缺信息，用 ASK: 问用户。")})
            actions_used += 1             # 计入总闸，防「打回→重犯」死循环
            continue

        # 重复/空转硬刹车**先于**展示与 confirm（兜底，防模型不理 prompt 规则 6/7）：
        # 顺序矛盾曾是真 bug——先 confirm 再刹车，WRITE/高危命令会让用户答完 yes
        # 又被告知「不再重复执行」，自相矛盾。两种刹车形态：
        #   精确重复：本轮已成功执行过这条**原样**命令，模型又要跑 → 直接收尾；
        #   换皮空转：同一意图指纹（忽略旗标）已成功且已执行 ≥2 次——
        #             `ls`✓→`ls -l`→`ls -la` 的变体绕不过去（修前精确匹配认不出）。
        fp = _cmd_fingerprint(command)
        if code_success_seen and command in executed_cmds:
            _log_brake("cmd_repeat", command)
            print(f"{C.GRAY}（已完成，不再重复执行 `{command}`。）{C.RESET}")
            if memory is not None:
                _record_turn(memory, text, f"CMD: {command}（已完成，自动收尾）",
                             "answer", looked)
            return
        if fp in fp_succeeded and fp_counts.get(fp, 0) >= 2:
            _log_brake("cmd_spin", command)
            fp_desc = " ".join([fp[0], *sorted(fp[1])]) if len(fp) > 1 else fp[0]
            print(f"{C.GRAY}（`{fp_desc}` 已执行多次，不再换参数重复；"
                  f"有新目标请直接说。）{C.RESET}")
            if memory is not None:
                _record_turn(memory, text,
                             f"CMD: {command}（同一意图已多次成功执行，换皮空转被自动收尾）",
                             "answer", looked)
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
            executed_cmds.add(command)
            fp_counts[fp] = fp_counts.get(fp, 0) + 1
            code, out = _execute_checked(
                command, cfg,
                display=lambda t: render_output(t, command, 0),
                memory=memory)
            record_last(command, out)
            if code == 0:
                code_success_seen = True             # 已有成功执行：再重复同一条将触发硬刹车
                fp_succeeded.add(fp)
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
