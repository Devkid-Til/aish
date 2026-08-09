"""LLM 模块：把自然语言翻译成 shell 命令，支持多种 provider。

provider 类型：
  - anthropic      Anthropic Messages API（x-api-key 鉴权）
  - openai_compat  OpenAI 兼容的 /v1/chat/completions（DeepSeek/通义/Moonshot/OpenAI…）
  - ollama         本地 Ollama /api/chat（无需 Key，离线可用）

配置统一用 config.BackendConfig 传入。
"""

from __future__ import annotations

import json
import subprocess

from .config import BackendConfig


class LLMError(Exception):
    pass


_SYSTEM_PROMPT = """你是一个终端命令翻译器。把用户的自然语言需求转换成一条可直接执行的 shell 命令。

严格要求：
1. 只输出命令本身，不要任何解释、不要 markdown 代码块、不要反引号。
2. 只输出一行命令。如果需要多步，用 && 连接成一行。
3. 优先使用「运行环境」里已安装的工具；目标系统以运行环境为准。
4. 生成的命令默认在「当前目录」下执行，路径请用相对路径或基于当前目录。
5. 如果用户需求有破坏性，依然只输出命令，由调用方负责确认。
6. 如果用户输入本来就是一条合法的 shell 命令，原样返回，不要改动。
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


def _translate_openai_compat(text: str, cfg: BackendConfig) -> str:
    base = cfg.base_url.rstrip("/")
    # Ollama 的 OpenAI 兼容端点与原生 /api/chat 不同，这里统一走 /v1/chat/completions 或 /api
    url = base + "/v1/chat/completions"
    body = _post(url, {
        "model": cfg.model,
        "messages": [
            {"role": "system", "content": _build_system_prompt()},
            {"role": "user", "content": text},
        ],
        "temperature": 0.1,
        "stream": False,
    }, {"Authorization": f"Bearer {cfg.api_key}"})
    try:
        return body["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as e:
        raise LLMError(f"返回格式异常: {str(body)[:300]}") from e


def _translate_anthropic(text: str, cfg: BackendConfig) -> str:
    base = cfg.base_url.rstrip("/") or "https://api.anthropic.com"
    url = base + "/v1/messages"
    body = _post(url, {
        "model": cfg.model,
        "max_tokens": 1024,  # 留足空间：thinking 模型的思考也占用输出额度
        "system": _build_system_prompt(),
        "messages": [{"role": "user", "content": text}],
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


def _translate_ollama(text: str, cfg: BackendConfig) -> str:
    base = cfg.base_url.rstrip("/")
    url = base + "/api/chat"
    body = _post(url, {
        "model": cfg.model,
        "messages": [
            {"role": "system", "content": _build_system_prompt()},
            {"role": "user", "content": text},
        ],
        "stream": False,
        "options": {"temperature": 0.1},
    }, {})
    try:
        return body["message"]["content"]
    except (KeyError, TypeError) as e:
        raise LLMError(f"返回格式异常: {str(body)[:300]}") from e


def translate_to_command(natural_text: str, cfg: BackendConfig) -> str:
    """按 provider 分发翻译请求，返回清理后的单行命令。"""
    if cfg.provider in ("openai_compat",) and not cfg.api_key:
        raise LLMError(f"后端「{cfg.name}」缺少 API Key。")

    if cfg.provider == "anthropic":
        raw = _translate_anthropic(natural_text, cfg)
    elif cfg.provider == "ollama":
        raw = _translate_ollama(natural_text, cfg)
    else:  # openai_compat
        raw = _translate_openai_compat(natural_text, cfg)

    return _clean_command(raw)


def _clean_command(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        lines = [l for l in t.splitlines() if not l.strip().startswith("```")]
        t = "\n".join(lines).strip()
    t = t.strip("`").strip()
    return t.splitlines()[0].strip() if t else t
