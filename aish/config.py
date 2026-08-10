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
FACTS_FILE = CONFIG_DIR / "facts.json"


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


def _write_store(store: dict) -> Path:
    """把整个多配置 store 落盘（0600）。store 形如 {current, backends:{...}}。"""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(
        json.dumps(store, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except OSError:
        pass
    return CONFIG_FILE


def _read_store() -> Optional[dict]:
    """读原始 store；损坏返回 None。旧格式（只有 selected）返回 {"_legacy": cfg_dict} 标记。"""
    if not CONFIG_FILE.exists():
        return None
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    if "backends" in data:
        return data
    if "selected" in data and data["selected"]:
        return {"_legacy": data["selected"]}   # 旧格式标记，由调用方迁移
    return None


def _cfg_to_store_dict(cfg: BackendConfig, persist_key: bool) -> dict:
    """序列化一个配置；persist_key=False 时 api_key 落盘为空（env 来源语义）。"""
    d = asdict(cfg)
    if not persist_key:
        d["api_key"] = ""
    return d


def _refill_from_env(cfg: BackendConfig) -> BackendConfig:
    """env 引用的敏感/可变字段从环境变量实时回填（cc-switch 切换 base_url/端口后能跟上）。"""
    if cfg.source == "env":
        if cfg.provider == "anthropic":
            cfg.api_key = os.environ.get("ANTHROPIC_API_KEY", cfg.api_key)
            cfg.base_url = os.environ.get("ANTHROPIC_BASE_URL", cfg.base_url)
        elif cfg.provider == "openai_compat" and not cfg.api_key:
            cfg.api_key = os.environ.get("OPENAI_API_KEY", cfg.api_key)
    return cfg


def load_saved() -> Optional[BackendConfig]:
    """读取当前（current）后端配置。旧格式自动迁移为多配置；损坏返回 None。"""
    store = _read_store()
    if not store:
        return None
    if "_legacy" in store:
        # 旧格式迁移：selected → backends["default"] + current="default"
        cfg_dict = store["_legacy"]
        new_store = {"current": "default", "backends": {"default": cfg_dict}}
        try:
            _write_store(new_store)
        except OSError:
            pass
        try:
            return _refill_from_env(BackendConfig(**cfg_dict))
        except TypeError:
            return None
    current = store.get("current")
    cfg_dict = store.get("backends", {}).get(current)
    if not cfg_dict:
        return None
    try:
        return _refill_from_env(BackendConfig(**cfg_dict))
    except TypeError:
        return None


def list_backends() -> dict:
    """返回 {名字: BackendConfig}（不含 current 指针；旧格式自动迁移）。"""
    store = _read_store()
    if not store:
        return {}
    if "_legacy" in store:
        load_saved()  # 触发迁移
        store = _read_store() or {}
    out = {}
    for key, d in store.get("backends", {}).items():
        try:
            out[key] = BackendConfig(**d)
        except TypeError:
            continue
    return out


def current_key() -> Optional[str]:
    """当前配置的名字（current 指针）。无则 None。"""
    store = _read_store()
    if not store or "_legacy" in store:
        return None
    return store.get("current")


def save_backend(key: str, cfg: BackendConfig, persist_key: bool, make_current: bool = True) -> Path:
    """新增/覆盖一个命名配置。make_current=True 时同时设为当前。key 0600 落盘。"""
    store = _read_store()
    if not store or "_legacy" in store:
        store = {"current": None, "backends": {}}
    store.setdefault("backends", {})[key] = _cfg_to_store_dict(cfg, persist_key)
    if make_current:
        store["current"] = key
    elif store.get("current") is None:
        store["current"] = key
    return _write_store(store)


def set_current(key: str) -> bool:
    """把某个已存配置设为当前。名字不存在返回 False。"""
    store = _read_store()
    if not store or "_legacy" in store or key not in store.get("backends", {}):
        return False
    store["current"] = key
    _write_store(store)
    return True


def delete_backend(key: str) -> bool:
    """删除一个命名配置。不存在返回 False。删的是当前项时 current 置空（下次启动重选）。"""
    store = _read_store()
    if not store or "_legacy" in store or key not in store.get("backends", {}):
        return False
    del store["backends"][key]
    if store.get("current") == key:
        store["current"] = None
    _write_store(store)
    return True


def update_model(key: str, model: str) -> bool:
    """修改某个配置的 model 字段并落盘。不存在返回 False。"""
    store = _read_store()
    if not store or "_legacy" in store or key not in store.get("backends", {}):
        return False
    store["backends"][key]["model"] = model
    _write_store(store)
    return True


# ---- 兼容旧 API：choose_backend 等仍调 save_selected ----

def save_selected(cfg: BackendConfig, persist_key: bool) -> Path:
    """保存选中后端（兼容旧调用）。以名字 key 存入多配置并设为当前。"""
    key = _slugify_key(cfg)
    return save_backend(key, cfg, persist_key, make_current=True)


def _slugify_key(cfg: BackendConfig) -> str:
    """为旧 save_selected 调用生成一个配置名：provider 名，重名加序号。"""
    base = cfg.provider or "backend"
    existing = list_backends()
    if base not in existing:
        return base
    i = 2
    while f"{base}-{i}" in existing:
        i += 1
    return f"{base}-{i}"


def clear_saved() -> None:
    if CONFIG_FILE.exists():
        CONFIG_FILE.unlink()


# ---- 只读命令白名单（agentic loop 的「眼睛」可自主执行的命令前缀）----

# 内置默认名单。注意支持带空格的复合前缀（"git status"），因为裸 "git" 不是只读
# （git push/clean 是写），而 "git status" 是。匹配按前缀：命令以某条目开头即命中。
_DEFAULT_READONLY: List[str] = [
    "ls", "cat", "grep", "find", "pwd", "which", "echo", "head", "tail",
    "less", "more", "df", "du", "free", "ps", "top", "stat", "file", "tree",
    "wc", "sort", "uniq", "printenv", "date", "uname", "whoami", "id",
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


# ---- 长期事实记忆（轻量持久，跨会话）----
# 设计红线：只存「用户偏好 / 项目事实」这类少量纯文本（如「习惯用 python3 而非
# python」「本项目用 pytest 跑测试」），**绝不持久化命令流水/输出**——那会把
# 命令历史持续上传云端，隐私+成本双重风险。条数与长度都封顶，注入 LLM 的是
# 一段简短背景，而非历史堆叠。
_MAX_FACTS = 50
_MAX_FACT_LEN = 200


def load_facts() -> List[str]:
    """加载持久事实列表。文件缺失/损坏 → 空列表（不崩，主流程不受记忆影响）。"""
    if not FACTS_FILE.exists():
        return []
    try:
        data = json.loads(FACTS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("facts 必须是字符串数组")
        return [str(x).strip() for x in data if str(x).strip()]
    except (json.JSONDecodeError, ValueError, OSError):
        return []


def _save_facts(facts: List[str]) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        FACTS_FILE.write_text(
            json.dumps(facts[-_MAX_FACTS:], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def add_fact(fact: str) -> bool:
    """追加一条事实（去重、截断、封顶）。返回是否真的新增。"""
    fact = fact.strip()[:_MAX_FACT_LEN]
    if not fact:
        return False
    facts = load_facts()
    if fact in facts:
        return False
    facts.append(fact)
    _save_facts(facts)
    return True


def clear_facts() -> int:
    """清空持久事实，返回清掉的条数。"""
    n = len(load_facts())
    try:
        if FACTS_FILE.exists():
            FACTS_FILE.unlink()
    except OSError:
        pass
    return n
