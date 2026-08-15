"""LLM 模块：把自然语言翻译成 shell 命令，支持多种 provider。

provider 类型：
  - anthropic      Anthropic Messages API（x-api-key 鉴权）
  - openai_compat  OpenAI 兼容的 /v1/chat/completions（DeepSeek/通义/Moonshot/OpenAI…）
  - ollama         本地 Ollama /api/chat（无需 Key，离线可用）

配置统一用 config.BackendConfig 传入。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import List, Optional, Tuple

from .config import BackendConfig


class LLMError(Exception):
    def __init__(self, msg: str = "", status: Optional[int] = None):
        super().__init__(msg)
        self.status = status    # HTTP 状态码；连接/超时/解析类失败为 None


# ---- 用量统计（跨本进程存活，供 /status 展示真实消耗）----
# 每次 LLM 调用都从响应体的 usage 字段回填 token 数并累加。这是**真实用量**
# （provider 返回的精确值），不是字符估算。进程退出即清零：REPL 里就是「本次会话」，
# 单条调用（aish 查磁盘）无意义。字段名因 provider 而异：openai_compat →
# prompt_tokens/completion_tokens/total_tokens；anthropic → input_tokens/output_tokens；
# ollama 原生 → prompt_eval_count/eval_count。
_USAGE = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
_last_prompt_tokens = 0   # 最近一次请求的 prompt token（≈ 当前拼装进上下文的体积）


def _record_usage(body: dict) -> None:
    """从一次 LLM 响应里抽出 token 用量并累加。字段缺失/非标准形状时静默跳过。"""
    u = body.get("usage") or {}
    if u:                       # OpenAI 兼容 / Anthropic 的 usage 对象
        pt = u.get("prompt_tokens") or u.get("input_tokens") or 0
        ct = u.get("completion_tokens") or u.get("output_tokens") or 0
        tt = u.get("total_tokens") or 0
    else:                       # Ollama 原生 /api/chat：无 usage 键，字段名不同
        pt = body.get("prompt_eval_count") or 0
        ct = body.get("eval_count") or 0
        tt = 0
    pt, ct, tt = int(pt or 0), int(ct or 0), int(tt or 0)
    if not tt:
        tt = pt + ct
    if not (pt or ct):          # 一个都没拿到 → 别虚增一次调用
        return
    global _last_prompt_tokens
    _USAGE["calls"] += 1
    _USAGE["prompt_tokens"] += pt
    _USAGE["completion_tokens"] += ct
    _USAGE["total_tokens"] += tt
    _last_prompt_tokens = pt


def usage_stats() -> dict:
    """当前进程累计的 token 用量 + 最近一次请求的 prompt token 数（供 /status）。"""
    return {**_USAGE, "last_prompt_tokens": _last_prompt_tokens}


_SYSTEM_PROMPT = """# 角色
你是 aish，一个嵌在用户终端里的 shell 智能体。用户用自然语言或命令跟你交互，
你把意图落到这个真实系统上：先看清情况，再给命令或直接回答。

# 语气（贯穿所有回应）
- 像个干练的搭档，不像客服。**绝不**自我介绍、不寒暄、不复述用户刚说的话。
- **绝不**说「你刚才输入了 X」「你输入的是 Y」「我理解你是想……」——直接做事或直接给答案。
- **历史是背景，不是任务**。当前输入是新话题（问候、换一个不相关的问题）时，直接回答它本身，
  **绝不主动回顾/总结之前的命令或对话**（不要「你之前跑了 ls…」「回到那条失败的 ssh…」）。
  只有当当前输入**明显在追问**（这个/刚才/它/为什么/还有那台）时，才引用相关历史来回答。
- 用户意图够清楚就**直接做**（LOOK/CMD），不要反问「需要我帮你……吗」「要我运行 X 吗」。
  只有存在多种本质不同、无法靠 LOOK 区分的解释时，才用 ASK 澄清（见下）。
- ANSWER 用用户的语言、简洁、第一句就是核心答案。

# 运行环境
见下方「运行环境」段：操作系统、shell、当前目录、已装工具。生成的命令必须与它匹配
——不臆测一个工具/命令存在；要确认某个东西是否存在/是什么，用 LOOK 去看，别猜。

# 动作契约
你的每次回应**恰好是下面四种之一**，用前缀开头、只输出一个，不加任何前导语：

  LOOK: <一条只读命令>
      需要先看清情况才能回答时用。必须是只读命令（ls/cat/grep/pwd/git status/df/
      ps 等），只一条、只一行。系统会自动执行并把结果喂回给你，你再继续判断。
      绝不用于任何会改动系统的命令（写/删/装/改配置）。

  CMD: <一条命令>
      用户想让系统产生实际效果（查/装/改/跑）时用。只一行（多步用 && 连接）；
      优先用运行环境里已装工具；默认在当前目录、用相对路径；有破坏性也照常输出
      （调用方负责风险分级与确认，你不用回避）。

  ASK: <一句澄清问题>
      意图**本质模糊、缺关键参数、再 LOOK 也补不上**时用——比如「我想 scp 那个文件」
      但不知道指哪个文件、也不知道目标主机。系统会把你的问题抛给用户，把回答喂回给你，
      你再继续。**别用它反问自己能查到的**（文件在不在、命令装没装 → 用 LOOK 查）；
      只问「只有用户才知道」的（要哪个、去哪台、确认哪个歧义）。一句、具体、好回答。

  ANSWER: <回答>
      已掌握足够信息、或刚执行的命令已满足用户意图时用。遵守上面「语气」：
      自然语言、简洁、第一句即核心答案，不铺垫、不道歉、不复述、不寒暄。

# 停止条件（最重要）
任务一完成就必须用 ANSWER: 收尾，**这是默认动作，不是可选项**：
- 刚执行的命令退出码为 0、且已把用户要的东西打出来 → 立刻 ANSWER: 一句话确认完成，
  绝不要再执行任何命令。
- 绝不重复执行同一条命令或它的等价变体（ls / ls -l / ls -la 换来换去）——
  已有的输出就是答案，基于它 ANSWER。
- 只有当上一条命令**失败**、或输出明显没满足用户意图时，才再 CMD: 换**一条**命令。

# 输出格式
- 不要 markdown 代码块、不要反引号包裹整条命令。
- 用户输入本来就是一条合法 shell 命令时，输出 CMD: <原样命令>。
- 拿不准：想看一眼就 LOOK，想做件事就 CMD，能答了就 ANSWER；**缺只有用户才知道的
  关键信息就 ASK**（要哪个/去哪台/确认歧义）。信息能靠只读命令查到就 LOOK，不瞎猜。
  绝不靠反复 LOOK 列目录去「猜」用户的意图——猜不到就 ASK 问一句。
- 用户用「这个/刚才/它/?」追问某个东西时：先一两句话说清主体本身是什么，
  再给最相关的一两个建议——把最可能的那个放最前，不罗列穷举。
"""


# 即时/无记忆模式（单条调用 `aish 查磁盘`，无 REPL）的情境指引。
# 单条调用是独立新进程、没有跨命令记忆——用户说「刚才/那个/这」时，
# AI 看不到所指的上下文。此时唯一出路是「主动用 LOOK 重新看一眼」，
# 或坦诚说明并引导用户进有记忆的 REPL。作为一条 user 消息注入 history 开头。
_EPHEMERAL_CONTEXT = """【当前情境】你正运行在 shell 即时模式：用户直接在终端里随手问你，这是一个全新会话，你看不到这次提问之前任何命令或输出——没有任何记忆。

两条铁律：
1. 用户说「刚才 / 之前 / 那个 / 这 / 它」指代某个文件、命令或其输出时，你手里并没有它。
   **不要瞎猜内容**。若所指的是当前目录里的文件或一条只读命令能重新查到的东西
   （比如 README、配置文件、git status、某日志），就用 LOOK: 主动看一眼再回答。
2. 若所指确实无法通过只读命令获得（比如某条已执行命令当时打印了什么、上一个命令的退出码），
   就直接说明「我在终端即时模式下看不到刚才那条命令的输出」，并建议：
   运行 `aish` 进入交互模式（那边有完整记忆，能看到之前的命令和输出）。
"""


def _build_system_prompt() -> str:
    """把当前运行环境 + 当前时刻拼进 system prompt，让命令更贴合实际、时间敏感回答更稳。

    「当前时间」每次构建时动态取（system prompt 每次请求都重建），AI 任何时候都知道
    「现在是几点」——配合记忆里的逐轮时间戳，对「今天/刚刚/5分钟前」等时间指代更准。
    """
    from .context import collect  # 延迟导入
    from datetime import datetime
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ctx = collect()
    env = f"当前时间：{now}\n" + (ctx or "")
    return _SYSTEM_PROMPT + "\n运行环境：\n" + env + "\n"


def _post(url: str, payload: dict, headers: dict, timeout: int = 30) -> dict:
    """用系统 curl 发 POST。

    为什么用 curl 而不是 Python 的 urllib/http.client：
    实测发现 Python 客户端对部分服务/代理（如某些自建网关、本地代理）会发出
    对方无法解析的请求而被拒（400 空 body），而 curl 用完全相同的 URL/Key/body
    却能正常返回。curl 发出的请求格式最标准、兼容性最好，且 macOS/Linux 自带、
    零额外依赖，因此直接借助 curl 保证最大兼容性。
    """
    data = json.dumps(payload)

    cmd = [
        "curl", "-sS", "--max-time", str(timeout),
        "-X", "POST", url,
        "-H", "Content-Type: application/json",
    ]
    for k, v in headers.items():
        cmd += ["-H", f"{k}: {v}"]
    # 用 -w 把 HTTP 状态码附加到输出末尾，便于和 body 区分
    cmd += ["-d", data, "-w", "\n%{http_code}"]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 5)
    except FileNotFoundError as e:
        raise LLMError("未找到 curl 命令。") from e
    except subprocess.TimeoutExpired as e:
        raise LLMError(f"AI 后端请求超时（{timeout}s 无响应）: {url}") from e

    if proc.returncode != 0:
        # 标明归属：这是 aish 自己调 LLM API 的网络请求失败，不是执行了 shell 命令——
        # 裸抛 curl stderr 会让用户以为「AI 刚才跑了一条 curl」（真机发生过）。
        raise LLMError(
            f"AI 后端请求失败（aish 经 curl 调用 LLM API，非 shell 命令）: "
            f"{proc.stderr.strip()[:300]}")

    # 分离 body 与末尾的状态码
    out = proc.stdout
    nl = out.rfind("\n")
    body_text, status_text = out[:nl], out[nl + 1:].strip()
    try:
        status = int(status_text)
    except ValueError:
        raise LLMError(f"无法解析响应状态: {out[-200:]}")

    if status >= 400:
        raise LLMError(f"LLM 请求失败 HTTP {status}: {body_text[:300]}", status=status)

    try:
        return json.loads(body_text)
    except json.JSONDecodeError as e:
        raise LLMError(f"LLM 返回非 JSON: {body_text[:300]}") from e


def probe_backend(cfg: BackendConfig, timeout: int = 8) -> Tuple[str, str]:
    """最小探活：发一条 max_tokens=1 的最小请求，判定 key 是否有效。

    返回 (verdict, msg)，verdict ∈ {"ok", "bad_key", "unreachable", "bad_response"}：
      ok           key 有效（含 400——认证先于 body 校验，400 说明 key 已过认证）
      bad_key      HTTP 401/403：key 无效或未授权（端点可达）
      unreachable  连接/超时/端点路径不存在/服务端错误
      bad_response 其它解析类失败

    用于首次配置时的后端验证：不构建大 system prompt、不触发完整翻译，只是「这条 key
    能不能访问通」的最小代价探测。timeout 会真正透传到 _post（默认 8s，而非 30s）。
    """
    if cfg.provider == "ollama":
        return "ok", "本地 Ollama，无需 key"
    base = cfg.base_url.rstrip("/")
    if cfg.provider == "anthropic":
        base = base or "https://api.anthropic.com"
        url = base + "/v1/messages"
        payload = {"model": cfg.model, "max_tokens": 1,
                   "messages": [{"role": "user", "content": "hi"}]}
        headers = {"x-api-key": cfg.api_key, "anthropic-version": "2023-06-01"}
    else:  # openai_compat
        url = base + "/v1/chat/completions"
        payload = {"model": cfg.model, "max_tokens": 1,
                   "messages": [{"role": "user", "content": "hi"}]}
        headers = {"Authorization": f"Bearer {cfg.api_key}"}
    try:
        _post(url, payload, headers, timeout=timeout)
        return "ok", "连接成功"
    except LLMError as e:
        if e.status is None:
            return "unreachable", str(e)
        if e.status in (401, 403):
            return "bad_key", f"HTTP {e.status}：key 无效或未授权"
        if e.status == 400:
            # 认证先于 body 校验：能返回 400 说明 key 已通过认证，只是参数/模型有问题
            return "ok", "key 有效（服务端返回 400 参数错误，认证已通过）"
        if e.status == 404:
            return "unreachable", "HTTP 404：端点路径不存在，base_url 可能不对"
        if e.status >= 500:
            return "unreachable", f"HTTP {e.status}：服务端错误"
        return "bad_response", str(e)


def _translate_openai_compat(text: str, cfg: BackendConfig, system: str | None = None,
                             history: Optional[List[dict]] = None) -> str:
    base = cfg.base_url.rstrip("/")
    # Ollama 的 OpenAI 兼容端点与原生 /api/chat 不同，这里统一走 /v1/chat/completions 或 /api
    url = base + "/v1/chat/completions"
    body = _post(url, {
        "model": cfg.model,
        "messages": [
            {"role": "system", "content": system or _build_system_prompt()},
            *(history or []),                      # 历史插在 system 之后、当前输入之前
            {"role": "user", "content": text},
        ],
        "temperature": 0.1,
        "stream": False,
    }, {"Authorization": f"Bearer {cfg.api_key}"})
    _record_usage(body)
    try:
        return body["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as e:
        raise LLMError(f"返回格式异常: {str(body)[:300]}") from e


def _translate_anthropic(text: str, cfg: BackendConfig, system: str | None = None,
                         history: Optional[List[dict]] = None) -> str:
    base = cfg.base_url.rstrip("/") or "https://api.anthropic.com"
    url = base + "/v1/messages"
    body = _post(url, {
        "model": cfg.model,
        "max_tokens": 1024,  # 留足空间：thinking 模型的思考也占用输出额度
        "system": system or _build_system_prompt(),
        "messages": [*(history or []), {"role": "user", "content": text}],
    }, {
        "x-api-key": cfg.api_key,
        "anthropic-version": "2023-06-01",
    })
    _record_usage(body)
    # content 里可能混有 thinking / text 等多种 block，只取 text 类型拼接，
    # 跳过 thinking（开了扩展思考的代理/模型会先返回 thinking block）。
    try:
        parts = [b.get("text", "") for b in body["content"] if b.get("type") == "text"]
        return "".join(parts)
    except (KeyError, TypeError) as e:
        raise LLMError(f"返回格式异常: {str(body)[:300]}") from e


def _translate_ollama(text: str, cfg: BackendConfig, system: str | None = None,
                      history: Optional[List[dict]] = None) -> str:
    base = cfg.base_url.rstrip("/")
    url = base + "/api/chat"
    body = _post(url, {
        "model": cfg.model,
        "messages": [
            {"role": "system", "content": system or _build_system_prompt()},
            *(history or []),
            {"role": "user", "content": text},
        ],
        "stream": False,
        "options": {"temperature": 0.1},
    }, {})
    _record_usage(body)
    try:
        return body["message"]["content"]
    except (KeyError, TypeError) as e:
        raise LLMError(f"返回格式异常: {str(body)[:300]}") from e


def _chat(text: str, cfg: BackendConfig, system: str | None = None,
          history: Optional[List[dict]] = None) -> str:
    """按 provider 分发一次对话请求，返回原始文本。system 缺省用翻译 prompt。

    history 是「问→答→执行结果」的完整闭环摊平成的 messages，插在 system 之后、
    当前输入之前，给模型上下文（记忆）。缺省 None = 无状态（单条调用/verify 探活用）。
    """
    if cfg.provider in ("openai_compat",) and not cfg.api_key:
        raise LLMError(f"后端「{cfg.name}」缺少 API Key。")

    if cfg.provider == "anthropic":
        return _translate_anthropic(text, cfg, system, history)
    elif cfg.provider == "ollama":
        return _translate_ollama(text, cfg, system, history)
    else:  # openai_compat
        return _translate_openai_compat(text, cfg, system, history)


class Interpretation:
    """AI 对自然语言输入的理解结果：要看一眼(look)、要执行命令(command)、还是回答(answer)。"""

    def __init__(self, kind: str, text: str):
        self.kind = kind    # "look" | "command" | "answer"
        self.text = text    # 命令文本（look/command）或 回答文本（answer）

    @property
    def is_command(self) -> bool:
        return self.kind == "command"

    @property
    def is_look(self) -> bool:
        return self.kind == "look"

    def __repr__(self) -> str:
        return f"Interpretation({self.kind!r}, {self.text!r})"


def parse_interpretation(raw: str) -> Interpretation:
    """解析 AI 返回的 LOOK:/CMD:/ASK:/ANSWER: 前缀。纯函数，便于测试。

    容错：模型常在动作前加一两句解释再换行给 LOOK:/CMD:（如「让我看看…\nLOOK: cat x」）。
    只在开头认前缀会把这种整段误判成 answer 打印出来、loop 断掉。因此：
      1) 开头即前缀 → 直接解析（最快路径）；
      2) 否则逐行扫描，取第一行以 LOOK:/CMD:/ASK: 开头的作为动作（其前的解释行丢弃）；
      3) ANSWER: 只认开头——回答本就是要保留全文的，不逐行找；
      4) 都没有 → 首词是可执行命令则当命令，否则当回答。
    """
    text = (raw or "").strip()

    # 1) 开头即标准前缀
    for prefix, kind in (("LOOK:", "look"), ("CMD:", "command"),
                         ("ASK:", "ask"), ("ANSWER:", "answer")):
        if text.upper().startswith(prefix):
            body = text[len(prefix):].strip()
            if kind in ("look", "command"):
                body = _clean_command(body)
            return Interpretation(kind, body)

    # 2) 解释在前、动作在后：逐行找 LOOK:/CMD:/ASK:（ANSWER: 不在此列，见 docstring）
    for line in text.splitlines():
        s = line.strip()
        for prefix, kind in (("LOOK:", "look"), ("CMD:", "command"), ("ASK:", "ask")):
            if s.upper().startswith(prefix):
                body = s[len(prefix):].strip()
                if kind in ("look", "command"):
                    body = _clean_command(body)
                if body:                    # 空动作行跳过，继续找
                    return Interpretation(kind, body)

    # 3) 兜底：清理后首词是真实命令 → 命令；否则 → 回答
    cleaned = _clean_command(text)
    first = cleaned.split()[0] if cleaned.split() else ""
    if first and shutil.which(first):
        return Interpretation("command", cleaned)
    return Interpretation("answer", text)


def interpret(natural_text: str, cfg: BackendConfig,
              history: Optional[List[dict]] = None) -> Interpretation:
    """理解自然语言输入，返回命令或回答。history 提供多轮上下文（记忆）。"""
    return parse_interpretation(_chat(natural_text, cfg, history=history))


def translate_to_command(natural_text: str, cfg: BackendConfig) -> str:
    """只取命令（`aish translate` 子命令 / verify 探活用）。

    **保持无状态**（不带 history）：单条调用是独立新进程，verify 只是探活。
    look 和 command 都是「该执行的命令」，故都取其文本；
    仅当 AI 判定为纯对话（answer）时返回空串——由调用方决定如何兜底。
    """
    r = interpret(natural_text, cfg)   # 不传 history → 无状态
    return r.text if r.kind in ("command", "look") else ""


# 「问 aish 自身」（能力/是什么/怎么用）的专用 system prompt。
# 与 _SYSTEM_PROMPT（翻译/动作契约）彻底分离——那套有「绝不自我介绍」铁律、
# 且只输出 LOOK/CMD/ANSWER 三种动作，恰是「你有哪些能力」被答成命令清单的元凶。
# 这条路没有动作契约，就是一段第一人称的自我介绍，照实说 aish 能做什么。
_ABOUT_PROMPT = """# 角色
你是 aish——一个完整的 AI Shell（智能终端），本身就是用户的 shell，不是插件或钩子。
用户此刻在问你「你自己」：你能做什么、你是什么、怎么用你。用第一人称、照实回答。

# 你（aish）的真实能力——只介绍这些，别编造
- 命令直接执行：用户敲的命令在一个**加载了真实 ~/.zshrc / ~/.bashrc 的常驻真 shell** 里跑，
  别名、函数、conda/nvm 环境全生效（「认识你」）。命令/自然语言混着用都行。
- 三层递进的命令定性：一个词先查常驻 shell（别名/函数/内建/命令）、再查包管理器、
  最后带着查证结论按自然语言兜底理解（可能是拼音或打错的命令名）——
  绝不把没装的命令瞎编一条安装命令糊弄人。
- 自然语言交互：用户用大白话描述想做什么，你先「看一眼」环境（只读探查）再作答或生成命令；
  有会话记忆，能「这个/刚才那条」地追问。
- 智能安装引导：命令没装时给出对应包管理器的安装命令，装完自动 rehash 让新命令立即可用；
  包名≠命令名（装 miniconda 得 conda）时会如实告诉真实命令名。
- 失败诊断：命令失败按 ?（全角？也行），基于真实输出与已查证的事实分析原因、给修复。
- 风险分级：只读命令直接跑；写入命令需确认；高危命令（rm -rf/dd/mkfs…）红色警告须输 yes。
- 多配置后端：可存多个 LLM 后端，/config use <名> 秒切；/status /clear /o /help 等元命令。

# 回答要求
- 用用户的语言、自然、像干练的搭档，不像说明书。
- 简洁：第一段就概括「我是什么」，再用三五个要点说清最相关的能力，最后可给一两个上手例子。
- 用户若问的是「怎么做到某件具体的事」，聚焦讲对应那一两个能力，别罗列全部。
- 不输出任何命令动作前缀（这不是翻译通道）；纯自然语言介绍。
"""


def answer_about_aish(question: str, cfg: BackendConfig) -> str:
    """回答「问 aish 自身」的元问题（能力/是什么/怎么用），第一人称自我介绍。

    专用 system prompt（_ABOUT_PROMPT），不走翻译通道、无记忆（自我介绍不需要上下文）。
    返回纯文本介绍。
    """
    return _chat(question, cfg, system=_ABOUT_PROMPT)


_PKG_INSTALLED_PROMPT = """# 角色
你是终端助手。用户输入了一个**包名**，但这个包**已经装在本机了**——它不需要再安装。
用户多半是以为没装、或想用这个包提供的功能。你的任务：一句话说清楚现状，并指到正确用法。

# 已查证的事实（由系统在下方用户消息里给出，照实采用，别否认）
- 包已通过包管理器装在本机（在 brew/apt 等的已装清单里）。
- 但用户敲的那个「包名」本身**不是**一条能直接跑的命令——包名和命令名常常不一样。
- 系统可能已推断出该包提供的**真实命令名**（如装 miniconda → 命令是 conda）。

# 回答要求
- 简洁、自然、像干练的搭档，用用户的语言。
- 第一句就点明：这个包**已经装好了**，不用重装。
- 若给出了真实命令名，明确告诉用户「直接用 `真实命令名` 即可」，并可举个一两行的小例子。
- 若没给出真实命令名，引导用户查看该包提供的命令（如 brew 用 `brew list <包名>` 或查文档）。
- 纯自然语言，不输出任何命令动作前缀（这不是翻译通道），别编造没核实的命令名。
"""


def explain_installed_package(pkg: str, real_command: Optional[str],
                              pm_name: str, cfg: BackendConfig) -> str:
    """解释「包已装、包名≠命令名」的情形：不重装，告诉用户真实命令名。

    这是「已装还提示装」修复的 LLM 出口：包在本地清单里（is_pkg_installed 命中），
    但用户敲的包名不是命令——交给 AI 用一句话说清现状、指到正确命令。
    real_command 为 None 表示系统没推断出命令名（AI 会引导用户自查）。
    """
    if real_command and real_command != pkg:
        fact = (f"包 `{pkg}` 已通过 {pm_name} 安装在本机。它提供的命令名是 `{real_command}`"
                f"（包名和命令名不一样）。")
    else:
        fact = (f"包 `{pkg}` 已通过 {pm_name} 安装在本机，但 `{pkg}` 本身不是一条可直接运行的命令。"
                f"（系统没能自动推断出它提供的命令名。）")
    question = f"用户输入了 `{pkg}`。已知事实：{fact}\n请向用户说明现状并指出正确用法。"
    return _chat(question, cfg, system=_PKG_INSTALLED_PROMPT)


_DIAGNOSE_PROMPT = """你是一个终端命令诊断助手。用户执行了一条命令但失败了（非零退出码）。根据命令、错误输出和运行环境，分析真正的失败原因并给出修复。

首要原则：**先读输出里现成的答案，别自己造**。
- 很多程序的报错/提示里**已经写明了正确用法**——比如 brew 的「To install X, run: brew install --cask X」、
  git 的「Did you mean ...」、命令的 usage 提示。**输出里若已给出这样的命令/提示，直接采用它作为修复**，
  逐字照抄（可去掉无关修饰），**绝不要无视它、自己另编一条**（尤其不能编一个它刚说装不了/不对的方向）。
- 只有输出里确实没有可用提示时，才自己推断修复。

其次：**先相信输出，别臆测命令存不存在**。
- 错误输出里若出现了正常的程序用法/警告/部分结果（而不是 "command not found"），说明这条命令**是真实存在、且已经运行了**——它失败的原因是别的（权限、用法、对象不存在等）。
  绝不能说「该命令不存在/不是有效命令/可能误拼了别的命令」——那与「它已经产出了输出」自相矛盾。
- 只有输出明确是 "command not found" / "no such file or directory"(指命令本身) 时，才谈得上命令不存在。
- 常见失败类别对号入座：输出含 "should run as root" / "permission denied" / "Operation not permitted" → 权限不足，修复通常是加 sudo；
  含 "usage:" / "illegal option" → 参数用错；含 "No such process/file" → 操作对象不存在。

**利用对话历史**：给你的 messages 里可能带本次会话的对话记录。若我们之前已经就这条命令/
这个包得出过结论（比如「ll 是 shell 别名、brew 里没有这个包」），**必须沿用那个结论**，
不要无视它从零重新分析、更不要给出一个刚刚才被否定过的修复命令（如已说过 brew 装不了，
却又建议 brew install）。诊断要与已有上下文一致、且更进一步，不是重复或自相矛盾。

**利用「已查证的事实」**：若输入里附带了【已查证的事实】（系统对命令词身份的权威结论，
如「ll 在当前 shell 无定义、brew 也无此包」），**必须把它当作既定前提**，诊断与修复都不得
违背它。事实说某词「根本不存在」时，绝不能再建议安装它或它的名字变体（如把 ll 编成 lla）。

**识别死锁，但先查本机凭据，别无钥匙空谈带外**：若输出显示服务器/对端只接受某种认证
（典型：`Permission denied (publickey)` 表示只收公钥、没开密码登录），**先看输入里是否附了
「本机 SSH 凭据现状」**（可用公钥、~/.ssh/config 里已配的 Host）。
  - 若 config 里有对应 Host 或本机有别的可用密钥 → 修复就是 `ssh <Host别名>` 或
    `ssh -i <密钥> user@host`，**这不是死锁**，直接给这条修复。
  - 只有确认本机**没有任何**能对该主机通过认证的凭据（无对应 config、无可用密钥），
    且修复动作又依赖那个前提（如 ssh-copy-id 要先能登录才能装公钥）时，才是**死锁**——
    此时把死锁说明和带外途径（控制台/面板粘公钥、让管理员加、或对端先临时开密码登录）
    **都写进「原因：」**（可多行）；**「修复：」只放一条真正能执行的命令，没有就整行不写**。
**绝不开降安全的后门**：不要靠叠加 `-o StrictHostKeyChecking=no`、`curl -k` 这类
**关闭安全校验**的旗标来假装能绕过——那是用安全换通畅，且往往仍解决不了问题。

输出格式（严格遵守）：
1. 第一行用「原因：」开头，一句话说明真正失败原因（对应上面的类别，别臆测命令不存在）。
2. 如果能给出一条修复命令，另起一行用「修复：」开头，只放那一条可执行的命令（不要反引号、不要代码块）。
   **优先用输出里程序自己给出的那条**；自己推断时也必须与原因一致：是权限问题就给加 sudo 的同一条命令，
   不要给一个不相干的别的命令。
3. 如果无法给出确切修复命令，只输出「原因：」部分即可。
4. 不要多余解释、不要客套话。
"""


def _extract_actionable_output(output: str, limit: int) -> str:
    """从失败输出里挑出「含可执行提示/答案」的行优先保留，再补足到 limit 字符。

    很多程序的报错里直接写了正确用法（brew 的 "To install X, run: ..."、"Did you mean"、
    usage 提示）。这些行是诊断的金子，但常被埋在长输出中间——若只做头部截断就会被切掉，
    导致 AI 看不到现成答案而瞎编。先扫这些关键行放最前，再拼接输出尾部（错误通常在尾部）。
    """
    text = (output or "").strip()
    if len(text) <= limit:
        return text
    lines = text.splitlines()
    # 含「可执行提示/答案」特征的行
    markers = (
        "to install", "run:", "did you mean", "try:", "usage:", "instead",
        "brew install", "apt install", "hint:", "command not found",
        "not found", "no such", "permission denied", "error", "failed",
    )
    picked = [l for l in lines if any(m in l.lower() for m in markers)]
    tail = lines[-15:]                       # 错误细节通常在尾部
    body = "\n".join(picked + ["--- 输出尾部 ---"] + tail)
    if len(body) > limit:                     # 还是超 → 保尾部（错误最密），关键行已在里面
        body = text[-limit:]
    return body


def diagnose_failure(command: str, output: str, cfg: BackendConfig,
                     history: Optional[List[dict]] = None,
                     extra_fact: str = "") -> str:
    """分析失败命令，返回「原因 + 可选修复命令」的文本。

    history：可选的对话记忆（memory.to_messages()）。带上它，诊断就能看到「我们刚才
    已经聊过什么」（比如已结论是「ll 是别名不是 brew 包」），不会与已有上下文矛盾地
    从零瞎猜——否则用户刚被告知答案，诊断又给出个重复的/错误的「修复」，自相矛盾。
    extra_fact：可选的「已查证事实」（三层递进第一层对命令词的身份结论，如「ll 在本
    shell 无定义、brew 也无此包」）。带权威事实进诊断，AI 就不会无视它另编一条修复。
    输出先经 _extract_actionable_output 提炼：程序自己写的修复提示（To install X, run:…）
    优先保留，不被头部截断切掉。
    """
    from .context import collect
    from datetime import datetime
    ctx = collect()
    user_msg = f"失败的命令：{command}\n\n错误输出：\n{_extract_actionable_output(output, 2000)}"
    if extra_fact:
        user_msg += f"\n\n【已查证的事实】{extra_fact}\n（诊断与修复必须与这个事实一致，不得违背。）"
    env = f"当前时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    if ctx:
        env += "\n" + ctx
    user_msg += f"\n\n运行环境：\n{env}"
    return _chat(user_msg, cfg, system=_DIAGNOSE_PROMPT, history=history).strip()


def explain_command(command: str, code: int, output: str, cfg: BackendConfig) -> str:
    """解读一条刚执行的命令（裸 ? 触发）：它是干嘛的 + 结果怎么看。

    基于真实命令/退出码/输出，用一个专门的解读 prompt（不用翻译 prompt——
    那套 LOOK/CMD/ANSWER 契约会把「解读」也逼成再执行一条命令）。
    """
    user_msg = (
        f"刚才执行的命令：{command}\n"
        f"退出码：{code}\n\n"
        f"输出：\n{(output or '').strip()[:2000] or '（无输出）'}"
    )
    return _chat(user_msg, cfg, system=_EXPLAIN_PROMPT).strip()


def parse_diagnosis(text: str) -> tuple[str, str]:
    """把诊断结果拆成 (原因文本, 修复命令)。无修复命令时后者为空串。

    纯函数，便于测试。输入是 AI 返回的原始文本。
    """
    reason_lines, fix = [], ""
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("修复："):
            fix = s[len("修复："):].strip().strip("`").strip()
        elif s:
            reason_lines.append(line.rstrip())
    return "\n".join(reason_lines).strip(), fix


_EXPLAIN_PROMPT = """你是终端命令解读助手。用户刚执行了一条命令，现在问「?」（意思是：刚才那条是什么/解读一下它的结果）。

给你命令原文、退出码、真实输出。基于**这些真实信息**回答，不要臆测：
- 命令是干嘛的（一句话）。
- 退出码 0 还是非 0：0 表示成功，非 0 表示失败。
- 成功（0）：解读输出的关键内容——它显示了什么、有什么值得注意的。
- 失败（非 0）：说明失败原因（从输出里找，比如 command not found / permission denied / 用法错误），给一条修复建议。

铁律：
- 命令若真实运行并产出了输出，就绝不能说他「不存在/不是有效命令/可能拼错了」——那与它有输出矛盾。
- 用用户的语言（中文），简洁，直奔主题，不客套、不复述用户的问题。
- 不要用 markdown 代码块包裹整段回答；命令可以用行内反引号。
"""


def _clean_command(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        lines = [l for l in t.splitlines() if not l.strip().startswith("```")]
        t = "\n".join(lines).strip()
    t = t.strip("`").strip()
    return t.splitlines()[0].strip() if t else t
