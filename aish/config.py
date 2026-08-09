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
READONLY_FILE = CONFIG_DIR / "readonly_commands.json"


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


# ---- 只读命令白名单（agentic loop 的「眼睛」可自主执行的命令前缀）----

# 内置默认名单。注意支持带空格的复合前缀（"git status"），因为裸 "git" 不是只读
# （git push/clean 是写），而 "git status" 是。匹配按前缀：命令以某条目开头即命中。
_DEFAULT_READONLY: List[str] = [
    "ls", "cat", "grep", "find", "pwd", "which", "echo", "head", "tail",
    "less", "more", "df", "du", "free", "ps", "top", "stat", "file", "tree",
    "wc", "sort", "uniq", "env", "printenv", "date", "uname", "whoami", "id",
    "hostname", "uptime", "history",
    "git status", "git log", "git diff", "git show", "git branch",
    "git remote", "git ls-files", "git rev-parse", "git blame",
    "kubectl get", "kubectl describe", "kubectl logs",
    "docker ps", "docker images", "docker logs", "docker inspect",
    "brew list", "brew info", "pip list", "pip show", "npm list",
]


def load_readonly_whitelist() -> List[str]:
    """加载只读命令白名单。

    三态：
      文件不存在 → 用内置默认，并把默认写入文件（自举，方便用户在此基础增删）
      文件合法   → 用用户的名单（用户可自由增删；空数组=全部禁用自主只读）
      文件损坏   → 回退内置默认 + 打印警告（绝不因配置坏而崩，也绝不退化成全放行）

    安全提示：本白名单只是 agentic loop 自动执行的第一道闸，第二道风险分级
    （assess_risk==SAFE）永远会跑——即使把危险命令加进白名单，含重定向/管道/
    命令替换/删除标志时仍会被判非 SAFE 而要求用户确认。
    """
    if not READONLY_FILE.exists():
        _write_default_readonly()
        return list(_DEFAULT_READONLY)
    try:
        data = json.loads(READONLY_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            raise ValueError("白名单必须是字符串数组")
        return [x.strip() for x in data if x.strip()]
    except (json.JSONDecodeError, ValueError, OSError) as e:
        print(f"⚠️  只读白名单 {READONLY_FILE} 损坏（{e}），已回退内置默认。")
        return list(_DEFAULT_READONLY)


def _write_default_readonly() -> None:
    """把内置默认名单写入文件（自举），失败静默（不阻断主流程）。"""
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        READONLY_FILE.write_text(
            json.dumps(_DEFAULT_READONLY, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
