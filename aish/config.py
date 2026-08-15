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
LEGACY_READONLY_FILE = CONFIG_DIR / "readonly_commands.json"   # 旧版独立白名单（已并入 settings）
FACTS_FILE = CONFIG_DIR / "facts.json"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
BRAKES_LOG = CONFIG_DIR / "brakes.jsonl"
SESSIONS_DIR = CONFIG_DIR / "sessions"
HISTORY_DIR = CONFIG_DIR / "history"
COMMAND_HISTORY_FILE = CONFIG_DIR / "command_history"   # aish REPL 命令历史（脱敏后落盘）
CMD_INDEX_FILE = CONFIG_DIR / "cmd_index.json"          # $PATH 命令名索引缓存（指纹失效）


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
    """env / Claude Code settings 引用的敏感/可变字段实时回填。

    env：从环境变量回填（cc-switch 切换 base_url/端口后能跟上）。
    claude_code：key 存在 Claude Code 的 settings.json 里、不在 aish 配置里——每次从那边
    实时回读（用户改 Claude Code 的 key/base_url/model，aish 跟上）。
    """
    if cfg.source == "env":
        if cfg.provider == "anthropic":
            cfg.api_key = os.environ.get("ANTHROPIC_API_KEY", cfg.api_key)
            cfg.base_url = os.environ.get("ANTHROPIC_BASE_URL", cfg.base_url)
        elif cfg.provider == "openai_compat" and not cfg.api_key:
            cfg.api_key = os.environ.get("OPENAI_API_KEY", cfg.api_key)
    elif cfg.source == "claude_code":
        from . import discovery  # 延迟导入，避免 discovery→config 循环依赖
        env = discovery._claude_env(Path.home())
        cfg.api_key = discovery._claude_reusable_key(Path.home()) or cfg.api_key
        if env.get("ANTHROPIC_BASE_URL"):
            cfg.base_url = str(env["ANTHROPIC_BASE_URL"]).strip()
        if env.get("ANTHROPIC_MODEL"):
            cfg.model = str(env["ANTHROPIC_MODEL"]).strip()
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
    """为旧 save_selected 调用生成一个配置名。

    先看有没有「同一个逻辑后端」已存在——source/name/provider/base_url/model 全同即视为
    同一后端，复用它的 key（不看 api_key：claude_code/env 的 key 本就不落盘、运行时回填，
    而候选里是刚读到的真 key，两者必然不同，比了反而误判）。这样反复 `aish --config`
    选同一候选是覆盖，而不是每次长出一个 anthropic-2/-3 的重复项。
    真正不同的后端才用 provider 名，重名加序号。
    """
    existing = list_backends()
    for key, c in existing.items():
        if (c.source == cfg.source and c.name == cfg.name
                and c.provider == cfg.provider
                and c.base_url == cfg.base_url and c.model == cfg.model):
            return key
    base = cfg.provider or "backend"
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
    """加载只读命令白名单（现归 settings.json 的 readonly_whitelist，与可调参数同文件）。

    三态由 load_settings 统一兜底：
      缺失 → 内置默认（自举落盘进 settings.json）
      合法 → 用户名单（空数组 = 全部禁用自主只读）
      损坏 → 回退内置默认 + 打印警告
    旧版独立文件 readonly_commands.json 会自动迁移进 settings（首次自举或旧版本升级时）。

    安全提示：本白名单只是 agentic loop 自动执行的第一道闸，第二道风险分级
    （assess_risk==SAFE）永远会跑——即使把危险命令加进白名单，含重定向/管道/
    命令替换/删除标志时仍会被判非 SAFE 而要求用户确认。
    """
    return list(load_settings()["readonly_whitelist"])


# ---- 长期事实记忆（轻量持久，跨会话）----
# 设计红线：只存「用户偏好 / 项目事实」这类少量纯文本（如「习惯用 python3 而非
# python」「本项目用 pytest 跑测试」），**绝不持久化命令流水/输出**——那会把
# 命令历史持续上传云端，隐私+成本双重风险。条数与长度都封顶（max_facts /
# max_fact_len，可调，见 settings），注入 LLM 的是一段简短背景，而非历史堆叠。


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
            json.dumps(facts[-load_settings()["max_facts"]:], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def add_fact(fact: str) -> bool:
    """追加一条事实（去重、截断、封顶）。返回是否真的新增。"""
    fact = fact.strip()[:load_settings()["max_fact_len"]]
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


# ---- 可调参数（agentic loop 刹车阈值等）----
# 与白名单同一套三态：缺失→写默认自举（方便用户直接改）；损坏→回退默认+警告，
# 绝不因配置坏而崩、也绝不退化成无上限。撞闸频率见 brakes.jsonl——
# 撞闸率 >5% 说明阈值太紧或模型收尾欲太差，再调这里。
_DEFAULT_SETTINGS = {
    "max_look_rounds": 5,      # 单轮自动 LOOK（只读探查）上限
    "max_total_actions": 10,   # 单轮自主动作总闸（LOOK + CMD + ASK 合计）
    "auto_diagnose": True,     # 命令失败且输出非空时自动触发 AI 诊断（空输出静默）
    "persist_history": True,   # 命令历史脱敏后落盘（跨会话 ↑/频次）；False=纯内存（原行为）
    # ---- 记忆分层阈值（热窗口）。超出走 摘要/本地归档，不硬顶 256k ----
    "mem_max_turns": 20,        # 热窗口轮数上限
    "mem_max_total_chars": 16000,  # 热窗口总字符上限（≈4K tokens）
    "mem_max_output_chars": 8000,  # 单条输出上限（超过 offload 完整版到本地）
    "mem_full_turns": 4,        # 最近 N 轮给全量；更早的折叠成一行摘要（新近度分层）
    # ---- 持久化上限（事实条数/长度 + 日志/归档轮转保留数）----
    "max_facts": 50,            # 长期事实（facts）条数上限
    "max_fact_len": 200,        # 单条事实长度上限
    "keep_session_logs": 20,    # 会话日志轮转保留最近 N 个
    "keep_history_files": 30,   # 对话历史归档轮转保留最近 N 份
    # ---- 只读白名单（agentic loop「眼睛」可自主执行的命令前缀，词边界对齐匹配）----
    # 空数组 = 全部禁用自主只读；支持 "git status" 复合前缀（裸 git 非只读，故不列）。
    "readonly_whitelist": list(_DEFAULT_READONLY),
}


def _merge_settings(data: dict) -> dict:
    """把用户 settings 叠到默认上。按默认值的类型校验覆盖值：bool 只收 bool、
    int 只收正 int（注意 bool 是 int 子类，须显式排除）；类型不符/越界的键忽略，
    保留默认——绝不因一个键写错而拖垮整份配置。"""
    out = dict(_DEFAULT_SETTINGS)
    for k, v in data.items():
        if k not in out:
            continue                              # 未知键忽略（默认里也没有）
        default = out[k]
        if isinstance(default, bool):
            if isinstance(v, bool):
                out[k] = v
        elif isinstance(default, int):
            if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                out[k] = v
        elif isinstance(default, list):
            # 只收「纯字符串数组」；空数组合法（= 全禁用自主只读）。非字符串项整体回退默认。
            if isinstance(v, list) and all(isinstance(x, str) for x in v):
                out[k] = [x.strip() for x in v if x.strip()]
    return out


def load_settings() -> dict:
    """加载可调参数（刹车阈值/记忆阈值等）。键缺失补默认值，坏值忽略回退默认。

    自愈：文件缺失→写默认自举；文件存在但缺键（旧版本遗留）→合并后回写补齐，让磁盘上
    的 settings.json 始终与默认结构对齐，用户可直接看到/改全部键。
    """
    if not SETTINGS_FILE.exists():
        settings = dict(_DEFAULT_SETTINGS)
        _migrate_legacy_readonly(settings)   # 旧独立白名单文件 → 折进 settings
        _write_settings(settings)
        return settings
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("settings 必须是 JSON 对象")
    except (json.JSONDecodeError, ValueError, OSError) as e:
        print(f"⚠️  可调参数 {SETTINGS_FILE} 损坏（{e}），已回退内置默认。")
        return dict(_DEFAULT_SETTINGS)

    merged = _merge_settings(data)
    # 旧版独立白名单文件 → 折进 settings（settings 里还没显式写 readonly_whitelist 才迁）
    migrated = ("readonly_whitelist" not in data) and _migrate_legacy_readonly(merged)
    # 缺键补齐（旧版本升级）：有缺键或刚迁移，就回写；保留用户文件里我们还不认识的键
    if migrated or set(_DEFAULT_SETTINGS) - set(data):
        merged.update({k: v for k, v in data.items() if k not in _DEFAULT_SETTINGS})
        _write_settings(merged)
    return merged


def _write_settings(settings: dict) -> None:
    """把 settings 落盘（自举/迁移共用）。失败静默（不阻断主流程）。"""
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(
            json.dumps(settings, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def _migrate_legacy_readonly(settings: dict) -> bool:
    """旧版独立白名单文件 readonly_commands.json → settings 的 readonly_whitelist。

    有合法旧文件就用旧值并删旧文件（避免两处真相打架），返回 True；旧文件损坏/无文件
    则保持默认、静默，返回 False。
    """
    if not LEGACY_READONLY_FILE.exists():
        return False
    try:
        data = json.loads(LEGACY_READONLY_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list) and all(isinstance(x, str) for x in data):
            settings["readonly_whitelist"] = [x.strip() for x in data if x.strip()]
            LEGACY_READONLY_FILE.unlink()
            return True
    except (json.JSONDecodeError, ValueError, OSError):
        pass
    return False


# ---- 交互会话日志（无界会话的全量输出落盘；记忆里只留尾部）----
# 设计（双轨捕获）：全量只落本地磁盘（0600，永不自动上传），记忆/LLM 默认只见到
# 尾部环形缓冲；追问需要更多上下文时 AI 用 LOOK grep/tail 日志文件按需拉取。
# 轮转保留最近 N 个（keep_session_logs，可调），防无限堆积；单文件大小上限在
# shell_backend 写入侧执行。


def new_session_log(command: str) -> Optional[Path]:
    """为无界交互会话创建全量日志文件（0600），返回路径；失败返回 None（静默降级）。

    文件名带时间戳与命令梗概（ssh user@host → …-ssh-user-host.log），便于人查。
    顺手轮转：按文件名（时间戳序）保留最近 keep_session_logs 个，更旧的删掉。
    """
    import re as _re
    from datetime import datetime as _dt
    try:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        slug = _re.sub(r"[^A-Za-z0-9_.+-]+", "-", command.strip())[:48].strip("-")
        path = SESSIONS_DIR / f"{_dt.now():%Y%m%d-%H%M%S}-{slug or 'session'}.log"
        path.touch(mode=0o600)
        # 轮转：时间戳文件名天然按名字排序
        keep = load_settings()["keep_session_logs"]
        logs = sorted(SESSIONS_DIR.glob("*.log"))
        for old in logs[: max(0, len(logs) - keep)]:
            try:
                old.unlink()
            except OSError:
                pass
        return path
    except OSError:
        return None


# ---- 对话历史归档（分层上下文的「冷层」：全量 JSONL 落本地，永不自动上传）----
# 热窗口（记忆）只留最近几轮+摘要；完整对话逐轮追加到 history/*.jsonl。
# 需要更早上下文时，AI 用 LOOK grep/tail 归档文件按需拉回——不占每次请求的 token。
# 与会话日志同一哲学：0600、轮转保留最近 N 份（keep_history_files，可调）、
# 失败静默降级（绝不因归档崩主流程）。


def new_history_file() -> Optional[Path]:
    """为一次 REPL 会话创建历史归档文件（0600），返回路径；失败返回 None（静默降级）。

    文件名即时间戳（history-YYYYMMDD-HHMMSS.jsonl），天然按名字排序，便于轮转。
    """
    from datetime import datetime as _dt
    try:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        path = HISTORY_DIR / f"history-{_dt.now():%Y%m%d-%H%M%S}.jsonl"
        path.touch(mode=0o600)
        # 轮转：保留最近 N 份
        keep = load_settings()["keep_history_files"]
        files = sorted(HISTORY_DIR.glob("*.jsonl"))
        for old in files[: max(0, len(files) - keep)]:
            try:
                old.unlink()
            except OSError:
                pass
        return path
    except OSError:
        return None


def append_history(path: Optional[Path], record: dict) -> None:
    """把一轮对话以一行 JSON 追加进归档文件。best-effort：任何失败都静默，
    绝不让归档问题影响主流程。path 为 None（未启用归档）时直接返回。"""
    if path is None:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def latest_history_file(exclude: Optional[Path] = None) -> Optional[Path]:
    """最近一份**非空**历史归档。exclude 传本会话刚建的空文件（跳过它）。

    用于重启续上下文：新会话从上一份归档把尾巴预热回热窗口。
    """
    try:
        for p in sorted(HISTORY_DIR.glob("*.jsonl"), reverse=True):
            if exclude is not None and p == exclude:
                continue
            if p.stat().st_size > 0:
                return p
    except OSError:
        pass
    return None
