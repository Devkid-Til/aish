"""探测模块：扫描系统里可复用的 LLM 后端。

三路探测：
  ① 环境变量（OpenAI 兼容 / Anthropic / DeepSeek / 通义 / Moonshot…）
  ② 本地服务（Ollama / LM Studio）
  ③ 已知工具的配置痕迹（Claude Code / Codex / OpenCode / OpenClaw）
     —— 这类多为订阅凭证，不能复用调模型，仅作为「检测到但不可用」提示。

产出两类：
  usable:    List[BackendConfig]   可直接选用
  detected:  List[str]             检测到但不可复用的提示文案
"""

from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path
from typing import List, Tuple

from .config import BackendConfig

# OpenAI 兼容端点的默认模型（探到时给个合理默认，用户可改）
_OPENAI_COMPAT_DEFAULTS = {
    "deepseek": ("https://api.deepseek.com", "deepseek-chat"),
    "openai": ("https://api.openai.com", "gpt-4o-mini"),
    "moonshot": ("https://api.moonshot.cn", "moonshot-v1-8k"),
    "dashscope": ("https://dashscope.aliyuncs.com/compatible-mode", "qwen-plus"),
    "openrouter": ("https://openrouter.ai/api", "openai/gpt-4o-mini"),
}


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _scan_env() -> List[BackendConfig]:
    out: List[BackendConfig] = []

    # Anthropic（独立协议，不是 OpenAI 兼容）
    # 连同 ANTHROPIC_BASE_URL 原样列出，不做任何「可不可用」的预判：
    # URL 是本地代理 / 自建网关 / 国产 Claude 兼容端点，都可能是有效配置，
    # 也可能（如 cc-switch）是占位 token——无法从 URL 形状判断，交给用户选择。
    if _env("ANTHROPIC_API_KEY"):
        base = _env("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
        out.append(BackendConfig(
            name=f"Anthropic (环境变量, {base})",
            provider="anthropic",
            api_key=_env("ANTHROPIC_API_KEY"),
            base_url=base,
            model=_env("AISH_MODEL") or "claude-haiku-4-5-20251001",
            source="env",
        ))

    # 通用 OpenAI 兼容（OPENAI_API_KEY + 可选 OPENAI_BASE_URL）
    if _env("OPENAI_API_KEY"):
        base = _env("OPENAI_BASE_URL") or "https://api.openai.com"
        out.append(BackendConfig(
            name=f"OpenAI 兼容 (环境变量, {base})",
            provider="openai_compat",
            api_key=_env("OPENAI_API_KEY"),
            base_url=base,
            model=_env("AISH_MODEL") or "gpt-4o-mini",
            source="env",
        ))

    # 各家专用 Key
    for env_key, label in [
        ("DEEPSEEK_API_KEY", "DeepSeek"),
        ("MOONSHOT_API_KEY", "Moonshot Kimi"),
        ("DASHSCOPE_API_KEY", "通义千问 DashScope"),
        ("OPENROUTER_API_KEY", "OpenRouter"),
    ]:
        if _env(env_key):
            slug = env_key.replace("_API_KEY", "").lower()
            base, model = _OPENAI_COMPAT_DEFAULTS.get(slug, ("", ""))
            out.append(BackendConfig(
                name=f"{label} (环境变量 {env_key})",
                provider="openai_compat",
                api_key=_env(env_key),
                base_url=base,
                model=_env("AISH_MODEL") or model,
                source="env",
            ))
    return out


def _probe_http(url: str, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout):
            return True
    except Exception:
        return False


def _scan_local_services() -> List[BackendConfig]:
    out: List[BackendConfig] = []

    # Ollama
    if _probe_http("http://localhost:11434/api/tags"):
        model = ""
        try:
            with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=2) as r:
                data = json.loads(r.read().decode("utf-8"))
                models = [m.get("name", "") for m in data.get("models", [])]
                model = models[0] if models else ""
        except Exception:
            pass
        out.append(BackendConfig(
            name="Ollama 本地 (localhost:11434)",
            provider="ollama",
            api_key="",
            base_url="http://localhost:11434",
            model=model or "qwen2.5:3b",
            source="ollama",
        ))

    # LM Studio（OpenAI 兼容）
    if _probe_http("http://localhost:1234/v1/models"):
        out.append(BackendConfig(
            name="LM Studio 本地 (localhost:1234)",
            provider="openai_compat",
            api_key="lm-studio",
            base_url="http://localhost:1234",
            model="local-model",
            source="ollama",
        ))
    return out


def _scan_tool_traces() -> List[str]:
    """检测已知工具的配置痕迹——这些多为订阅凭证，不可复用调模型。"""
    home = Path.home()
    hints = []
    if (home / ".claude").exists() or (home / ".claude.json").exists():
        hints.append("Claude Code（~/.claude）：订阅凭证，无法被复用调用模型")
    if (home / ".codex").exists():
        hints.append("OpenAI Codex（~/.codex）：订阅凭证，无法被复用调用模型")
    if (home / ".config" / "opencode").exists() or (home / ".opencode.json").exists():
        hints.append("OpenCode：若其配置内含 OpenAI 兼容端点，可改用环境变量复用")
    if (home / ".openclaw").exists() or (home / ".config" / "openclaw").exists():
        hints.append("OpenClaw：订阅/私有凭证，无法直接复用")
    return hints


# 本地 AI 代理/网关的「候选」配置：检测到工具痕迹就提示，但不主动发网络探测。
# 网络探测脆弱（端口/IPv4v6/代理是否响应裸请求都不确定），所以只列出建议地址，
# 由用户选择后再验证一次连通性——简单、可靠、每加一个工具只需加一行。
_LOCAL_PROXY_CANDIDATES = [
    # (痕迹判断函数, 工具名, 建议的 base_url, 说明)
    (lambda h: (h / ".cc-switch").exists(),
     "cc-switch", "http://127.0.0.1:15721", "本地代理"),
    (lambda h: (h / ".claude-code-router").exists(),
     "claude-code-router", "http://127.0.0.1:3456", "本地代理"),
]


def _scan_local_proxies() -> List[BackendConfig]:
    """根据工具痕迹列出本地代理「候选」（不验证连通性）。

    返回的候选用 source="local_proxy_candidate" 标记；CLI 应在用户选择后
    调 verify_backend() 验证一次再使用，而不是默认它可用。
    """
    home = Path.home()
    out: List[BackendConfig] = []
    for trace_fn, tool_name, base, desc in _LOCAL_PROXY_CANDIDATES:
        try:
            if not trace_fn(home):
                continue
        except OSError:
            continue
        out.append(BackendConfig(
            name=f"{tool_name} {desc}（{base}）",
            provider="anthropic",
            api_key=_env("ANTHROPIC_API_KEY") or "proxy",  # 代理通常自鉴权，占位即可
            base_url=base,
            model=_env("AISH_MODEL") or "claude-haiku-4-5-20251001",
            source="local_proxy_candidate",
        ))
    return out


def verify_backend(cfg: BackendConfig, timeout: int = 8) -> Tuple[bool, str]:
    """用户选定后端后验证连通性。返回 (是否可用, 说明)。

    对本地代理等候选后端，选定后调一次最小翻译请求确认可用。
    """
    from .llm import translate_to_command, LLMError
    try:
        probe = translate_to_command("list files", cfg)
        if probe:
            return True, "连接成功"
        return False, "代理无响应内容"
    except LLMError as e:
        return False, str(e)
    except Exception as e:  # 连接拒绝/超时等
        return False, f"无法连接：{e}"


def discover() -> Tuple[List[BackendConfig], List[str]]:
    """返回 (可选用后端列表, 检测到但不可复用的提示列表)。

    探测来源（可扩展——新增来源只加一个 _scan_* 并拼进来）：
      _scan_env             环境变量
      _scan_local_services  本地服务（Ollama / LM Studio）
      _scan_local_proxies   本地 AI 代理（cc-switch 等，按痕迹触发）
      _scan_tool_traces     已知工具痕迹（仅提示，不可用）
    """
    usable = (
        _scan_env()
        + _scan_local_services()
        + _scan_local_proxies()
    )
    detected = _scan_tool_traces()
    return usable, detected
