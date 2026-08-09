"""配置持久化：读写 ~/.config/aish/config.json。

只存「选中了哪个后端 + 该后端的连接信息」。API Key 属敏感信息，
若来自环境变量则不落盘（只记引用），交互式录入的才会询问是否保存。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

CONFIG_DIR = Path(os.environ.get("AISH_CONFIG_DIR", Path.home() / ".config" / "aish"))
CONFIG_FILE = CONFIG_DIR / "config.json"


@dataclass
class BackendConfig:
    """一个可用的 LLM 后端连接配置。"""
    name: str            # 展示名，如 "Anthropic (env)" / "DeepSeek"
    provider: str        # anthropic | openai_compat | ollama
    api_key: str = ""    # ollama 可为空
    base_url: str = ""
    model: str = ""
    source: str = ""     # 来源标记：env / config / manual / ollama

    def display(self) -> str:
        model = self.model or "(默认模型)"
        return f"{self.name}  ·  {model}"


def load_saved() -> Optional[BackendConfig]:
    """读取用户上次保存的选中后端。没有或损坏则返回 None。"""
    if not CONFIG_FILE.exists():
        return None
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        sel = data.get("selected")
        if not sel:
            return None
        cfg = BackendConfig(**sel)
        # env 引用的敏感/可变字段不落盘，加载时从环境变量实时回填，
        # 保证 cc-switch 等代理切换 base_url / 端口后仍能跟上。
        if cfg.source == "env":
            if cfg.provider == "anthropic":
                cfg.api_key = os.environ.get("ANTHROPIC_API_KEY", cfg.api_key)
                cfg.base_url = os.environ.get("ANTHROPIC_BASE_URL", cfg.base_url)
            elif cfg.provider == "openai_compat" and not cfg.api_key:
                cfg.api_key = os.environ.get("OPENAI_API_KEY", cfg.api_key)
        return cfg
    except (json.JSONDecodeError, TypeError, OSError):
        return None


def save_selected(cfg: BackendConfig, persist_key: bool) -> Path:
    """保存选中的后端。

    persist_key=False 时（如 key 来自环境变量），不写 api_key 字段，
    避免把敏感信息落盘；加载时再按 provider 从环境变量回填。
    """
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    to_store = asdict(cfg)
    if not persist_key:
        to_store["api_key"] = ""
    CONFIG_FILE.write_text(
        json.dumps({"selected": to_store}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    # 尽量收紧权限
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except OSError:
        pass
    return CONFIG_FILE


def clear_saved() -> None:
    if CONFIG_FILE.exists():
        CONFIG_FILE.unlink()
