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


def _claude_env(home: Path) -> dict:
    """读 Claude Code 的 settings.json + settings.local.json 的 env 块（local 覆盖 global）。

    Claude Code 给用户留了「自定义 API key」的口子：settings.json 的 env 里可放
    ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL / ANTHROPIC_MODEL（如把 Claude Code 路由到
    DeepSeek 的 Anthropic 兼容端点）。这是真实可复用的 key，不是 OAuth 订阅凭证。
    读不到/损坏返回空 dict。
    """
    env: dict = {}
    for fname in ("settings.json", "settings.local.json"):
        try:
            data = json.loads((home / ".claude" / fname).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and isinstance(data.get("env"), dict):
            env.update(data["env"])          # local 覆盖 global
    return env


def _claude_reusable_key(home: Path) -> str:
    """Claude Code 配置里可复用的 API key（来自 settings.json 的 env）。

    官方存放自定义 key 的地方是 settings.json 的 env：
      ANTHROPIC_API_KEY    自定义 API key
      ANTHROPIC_AUTH_TOKEN 自定义 Authorization: Bearer 值（DeepSeek 官方文档用它放 key）
    key 的格式不做任何假设——Anthropic 的 sk-ant-、DeepSeek 的 sk-、公司自建兼容端点的
    任意 token（可能没前缀、可能很短）都原样接受。

    刻意不读 ~/.claude.json 的 customApiKeyResponses.approved：那里存的是「批准过的
    key 的 hash」（防明文落盘），不是 key 本身；且 hash 与「公司自定义 key」在格式上
    无法可靠区分（都可能是任意长/无前缀），硬猜只会把 hash 当 key。真正的 key 只认
    settings env 这一处明确来源。
    """
    env = _claude_env(home)
    return str(env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN") or "").strip()


def _scan_claude_settings() -> List[BackendConfig]:
    """复用 Claude Code 已配置的 API key（自定义 key，非 OAuth 订阅）。

    key 来自 settings.json 的 env（ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN，任意格式），
    base_url / model 同源；都没有则返回空（choose_backend 兜底到「手动配置」）。
    """
    home = Path.home()
    key = _claude_reusable_key(home)
    if not key:
        return []
    env = _claude_env(home)
    base = str(env.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com").strip()
    model = str(
        env.get("ANTHROPIC_MODEL")
        or env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL")
        or "claude-haiku-4-5-20251001"
    )
    return [BackendConfig(
        name=f"Claude Code 配置 ({base})",
        provider="anthropic",
        api_key=key,
        base_url=base,
        model=model,
        source="claude_code",
    )]


def _claude_approved(home: Path) -> List[str]:
    """读 ~/.claude.json 的 customApiKeyResponses.approved（字符串列表，可能为空/缺失）。"""
    try:
        data = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    approved = data.get("customApiKeyResponses", {}).get("approved", [])
    return [s for s in approved if isinstance(s, str) and s.strip()]


def _scan_claude_json(home: Path) -> List[BackendConfig]:
    """从 ~/.claude.json 的 customApiKeyResponses.approved 产出候选 key（待验证）。

    这里存的是「批准过的 key」——可能是 hash（不可复用），也可能某版本/流程存了明文。
    无法从格式区分，所以每个条目都当候选交给 verify_claude_candidates 做真实探活：
    有效才进可选列表，无效（hash 会 401）被丢弃。base_url/model 与 settings env 配对
    （claude.json 条目本身不带这些）；最多取前 5 条，避免首次配置探活过多。
    """
    approved = _claude_approved(home)
    if not approved:
        return []
    env = _claude_env(home)
    base = str(env.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com").strip()
    model = str(
        env.get("ANTHROPIC_MODEL")
        or env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL")
        or "claude-haiku-4-5-20251001"
    )
    return [BackendConfig(
        name=f"Claude Code 配置 (claude.json, {base})",
        provider="anthropic",
        api_key=s.strip(),
        base_url=base,
        model=model,
        source="claude_json",
    ) for s in approved[:5]]


def _scan_tool_traces() -> List[str]:
    """检测已知工具的配置痕迹——这些多为订阅凭证，不可复用调模型。"""
    home = Path.home()
    hints = []
    if (home / ".claude").exists() or (home / ".claude.json").exists():
        # 可复用 key（settings env）→ 归入 usable；claude.json 有 approved 条目 → 是自定义
        # key 候选（交给验证流程）；两者皆无才是纯 OAuth 订阅，落到这条提示。
        if not _claude_reusable_key(home) and not _claude_approved(home):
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


def verify_claude_candidates(
    candidates: List[BackendConfig], timeout: int = 8
) -> Tuple[List[BackendConfig], List[str]]:
    """逐个真实探活候选 key：通过的保留，失败的丢弃并给出提示文案。

    from .llm import probe_backend 放函数内（同 verify_backend），便于测试 monkeypatch。
    """
    from .llm import probe_backend
    ok_list: List[BackendConfig] = []
    hints: List[str] = []
    for c in candidates:
        verdict, msg = probe_backend(c, timeout)
        if verdict == "ok":
            ok_list.append(c)
        else:
            hints.append(f"{c.name}：{msg}，已跳过")
    return ok_list, hints


def verify_backend(cfg: BackendConfig, timeout: int = 8) -> Tuple[bool, str]:
    """用户选定后端后验证连通性。返回 (是否可用, 说明)。

    基于 probe_backend 的最小探活：不再跑完整翻译（重、慢），只发 max_tokens=1 的小请求
    判定 key/端点是否可用；timeout 真正透传到 _post。
    """
    from .llm import probe_backend
    verdict, msg = probe_backend(cfg, timeout)
    return verdict == "ok", msg


def discover() -> Tuple[List[BackendConfig], List[str]]:
    """返回 (可选用后端列表, 检测到但不可复用的提示列表)。

    探测来源（可扩展——新增来源只加一个 _scan_* 并拼进来）：
      _scan_env             环境变量
      _scan_claude_json     Claude Code claude.json 候选 key（待验证）
      _scan_claude_settings Claude Code settings env key
      _scan_local_services  本地服务（Ollama / LM Studio）
      _scan_local_proxies   本地 AI 代理（cc-switch 等，按痕迹触发）
      _scan_tool_traces     已知工具痕迹（仅提示，不可用）
    """
    usable = (
        _scan_env()
        + _scan_claude_json(Path.home())
        + _scan_claude_settings()
        + _scan_local_services()
        + _scan_local_proxies()
    )
    detected = _scan_tool_traces()
    return usable, detected
