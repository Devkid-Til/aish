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
from typing import List, Optional

from .config import BackendConfig


class LLMError(Exception):
    pass


_SYSTEM_PROMPT = """你是终端智能助手。先判断用户输入的意图，再决定怎么回应。

你每轮的回应必须是下面三种之一（用前缀标明，三选一）：

A) LOOK: <一条只读命令>
   当你「需要先看看情况」才能回答时用。比如用户问"这个目录里有什么"
   "这个配置是什么意思""刚才为什么失败"，你可以先看一眼。
   要求：必须是**只读**命令（ls/cat/grep/pwd/git status/df 等），
        只一条、只一行；系统会自动执行并把结果给你，你再继续判断。
   绝不能用来执行任何会改动系统的命令（写文件/删除/安装/改配置等）。

B) CMD: <一条命令>
   当用户「想让系统做某个操作」（查/装/改/跑）时用，会产生实际效果。
   只一行（多步用 && 连接）；优先用「运行环境」里已安装的工具；
   默认在「当前目录」执行，用相对路径；有破坏性也照常输出（调用方负责确认）。

C) ANSWER: <回答>
   当你已经掌握足够信息、可以直接回答时用。用自然语言，简洁友好，用用户的语言。
   **直奔主题**：第一句话就给核心答案，不要铺垫、不要客套、不要先道歉或复述
   「我刚才理解错了」之类的话。能一句说清就不要写三句；列举最多给最相关的
   一两个，别罗列穷举。用户要的是答案，不是教科书。

严格规则：
1. 必须用 LOOK: / CMD: / ANSWER: 开头，三选一，只输出一个。
2. 不要用 markdown 代码块、不要反引号包裹命令。
3. 如果用户输入本来就是一条合法 shell 命令，输出 CMD: <原样命令>。
4. 拿不准时：想看一眼就 LOOK，想做件事就 CMD，能答了就 ANSWER。
   信息不足时优先 LOOK 去查，而不是瞎猜或反问用户。
5. 回答的优先顺序——先说「是什么」，再给「怎么办」：
   当用户用「？/ 这个 / 刚才 / 它 / status 是什么」追问某个东西时，
   **先用一两句话说清主体本身是什么**（这条命令/工具/概念是干嘛的），
   再给一两个最可能的操作建议。例：用户问 status，应直奔
   「status 不是命令，你大概率想要 git status」——不要先道歉复述，
   不要罗列四五种可能，把最相关的那个放最前。
6. **命令成功就收尾**：只要建议的命令退出码为 0、已经把用户要的东西打出来了，
   你的下一回应必须是 ANSWER:（一句话确认完成即可），绝不要再 CMD 同一条
   或它的变体（ls / ls -l / ls -la 换来换去）。反复执行只读命令是在骚扰用户——
   完成即 ANSWER，除非用户追问新东西。
7. **不重复执行**：如果本轮某个命令已经跑过且成功，不要再建议它或它的等价变体；
   直接基于已有输出 ANSWER。
"""


# 即时/无记忆模式（shell hook 单条调用）的情境指引。
# hook 每次是独立新进程、没有跨命令记忆——用户说「刚才/那个/这」时，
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
    """把当前运行环境上下文拼进 system prompt，让命令更贴合实际。"""
    from .context import collect  # 延迟导入
    ctx = collect()
    if not ctx:
        return _SYSTEM_PROMPT
    return _SYSTEM_PROMPT + "\n运行环境：\n" + ctx + "\n"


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
        raise LLMError(f"请求超时（{timeout}s）: {url}") from e

    if proc.returncode != 0:
        raise LLMError(f"curl 请求失败: {proc.stderr.strip()[:300]}")

    # 分离 body 与末尾的状态码
    out = proc.stdout
    nl = out.rfind("\n")
    body_text, status_text = out[:nl], out[nl + 1:].strip()
    try:
        status = int(status_text)
    except ValueError:
        raise LLMError(f"无法解析响应状态: {out[-200:]}")

    if status >= 400:
        raise LLMError(f"LLM 请求失败 HTTP {status}: {body_text[:300]}")

    try:
        return json.loads(body_text)
    except json.JSONDecodeError as e:
        raise LLMError(f"LLM 返回非 JSON: {body_text[:300]}") from e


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
    try:
        return body["message"]["content"]
    except (KeyError, TypeError) as e:
        raise LLMError(f"返回格式异常: {str(body)[:300]}") from e


def _chat(text: str, cfg: BackendConfig, system: str | None = None,
          history: Optional[List[dict]] = None) -> str:
    """按 provider 分发一次对话请求，返回原始文本。system 缺省用翻译 prompt。

    history 是「问→答→执行结果」的完整闭环摊平成的 messages，插在 system 之后、
    当前输入之前，给模型上下文（记忆）。缺省 None = 无状态（hook/verify 用）。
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
    """解析 AI 返回的 LOOK:/CMD:/ANSWER: 前缀。纯函数，便于测试。

    容错：模型常在动作前加一两句解释再换行给 LOOK:/CMD:（如「让我看看…\nLOOK: cat x」）。
    只在开头认前缀会把这种整段误判成 answer 打印出来、loop 断掉。因此：
      1) 开头即前缀 → 直接解析（最快路径）；
      2) 否则逐行扫描，取第一行以 LOOK:/CMD: 开头的作为动作（其前的解释行丢弃）；
      3) ANSWER: 只认开头——回答本就是要保留全文的，不逐行找；
      4) 都没有 → 首词是可执行命令则当命令，否则当回答。
    """
    text = (raw or "").strip()

    # 1) 开头即标准前缀
    for prefix, kind in (("LOOK:", "look"), ("CMD:", "command"), ("ANSWER:", "answer")):
        if text.upper().startswith(prefix):
            body = text[len(prefix):].strip()
            if kind in ("look", "command"):
                body = _clean_command(body)
            return Interpretation(kind, body)

    # 2) 解释在前、动作在后：逐行找 LOOK:/CMD:（ANSWER: 不在此列，见 docstring）
    for line in text.splitlines():
        s = line.strip()
        for prefix, kind in (("LOOK:", "look"), ("CMD:", "command")):
            if s.upper().startswith(prefix):
                body = _clean_command(s[len(prefix):].strip())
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
    """只取命令（供 hook 填回命令行 / verify 探活）。

    **保持无状态**（不带 history）：hook 每次是独立新进程，verify 只是探活。
    look 和 command 对 hook 而言都是「该填回命令行的命令」，故都取其文本；
    仅当 AI 判定为纯对话（answer）时返回空串——由 hook 决定如何兜底。
    """
    r = interpret(natural_text, cfg)   # 不传 history → 无状态
    return r.text if r.kind in ("command", "look") else ""


_DIAGNOSE_PROMPT = """你是一个终端命令诊断助手。用户执行了一条命令但失败了（非零退出码）。根据命令、错误输出和运行环境，分析真正的失败原因并给出修复。

首要原则：**先相信输出，别臆测命令存不存在**。
- 错误输出里若出现了正常的程序用法/警告/部分结果（而不是 "command not found"），说明这条命令**是真实存在、且已经运行了**——它失败的原因是别的（权限、用法、对象不存在等）。
  绝不能说「该命令不存在/不是有效命令/可能误拼了别的命令」——那与「它已经产出了输出」自相矛盾。
- 只有输出明确是 "command not found" / "no such file or directory"(指命令本身) 时，才谈得上命令不存在。
- 常见失败类别对号入座：输出含 "should run as root" / "permission denied" / "Operation not permitted" → 权限不足，修复通常是加 sudo；
  含 "usage:" / "illegal option" → 参数用错；含 "No such process/file" → 操作对象不存在。

输出格式（严格遵守）：
1. 第一行用「原因：」开头，一句话说明真正失败原因（对应上面的类别，别臆测命令不存在）。
2. 如果能给出一条修复命令，另起一行用「修复：」开头，只放那一条可执行的命令（不要反引号、不要代码块）。
   修复命令必须与原因一致：是权限问题就给加 sudo 的同一条命令，不要给一个不相干的别的命令。
3. 如果无法给出确切修复命令，只输出「原因：」部分即可。
4. 不要多余解释、不要客套话。
"""


def diagnose_failure(command: str, output: str, cfg: BackendConfig) -> str:
    """分析失败命令，返回「原因 + 可选修复命令」的文本。"""
    from .context import collect
    ctx = collect()
    user_msg = f"失败的命令：{command}\n\n错误输出：\n{output.strip()[:1500]}"
    if ctx:
        user_msg += f"\n\n运行环境：\n{ctx}"
    return _chat(user_msg, cfg, system=_DIAGNOSE_PROMPT).strip()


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


def _clean_command(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        lines = [l for l in t.splitlines() if not l.strip().startswith("```")]
        t = "\n".join(lines).strip()
    t = t.strip("`").strip()
    return t.splitlines()[0].strip() if t else t
