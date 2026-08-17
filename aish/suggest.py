"""幽灵建议模块：空提示符时预测「下一步命令」，含历史兜底 + LLM 预测 + 语义历史搜索。

设计（对齐 Claude Code 的 prompt suggestions，但触发时机按产品约束收紧）：
  - **只在输入为空时提示**：`NextCommandAutoSuggest.get_suggestion` 判
    `document.text_before_cursor` 为空才返回建议；用户一开始敲字，幽灵立即消失——
    绝不打扰输入，也绝不「每次按键都预测」。
  - **两级预测源**：历史兜底（同步、零成本、高频/最近命令）先顶上，让幽灵**即时**出现；
    LLM 异步算完再覆盖（升级成「根据上下文推理」的结果）。
  - **多候选**：`SuggestState` 持候选列表；Tab 采纳当前，Ctrl+N/Ctrl+P 循环。
  - **触发**：命令跑完后（cli 里）由后台线程算，绝不阻塞主循环。启动首屏也触发一次。
  - **语义历史搜索**：`/find` 用自然语言翻历史命令，独立入口，与「下一步预测」正交。

线程模型：prompt_toolkit 的 UI 跑在主线程事件循环里。预测线程算完只做两件事——
`SuggestState.set()`（写候选）+ 通过 `Application.invalidate()`（官方线程安全）触发重绘，
幽灵文本在空提示符上浮现，无需用户再敲一下。
"""

from __future__ import annotations

import re
import threading
from typing import List, Optional

from prompt_toolkit.auto_suggest import AutoSuggest, Suggestion
from prompt_toolkit.document import Document

from .config import BackendConfig
from .memory import Memory


class SuggestState:
    """多候选幽灵建议的共享状态（预测线程写、输入层读），线程安全。

    generation：每次 trigger 递增的序号。旧预测线程回来时若已被新预测取代，
    丢弃其结果，避免「过期的下一步」覆盖「最新的一步」。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._candidates: List[str] = []
        self._index = 0
        self._generation = 0
        self._app = None          # 当前 prompt_toolkit Application（主线程渲染时回填）

    # ---- 预测线程侧 ----

    def new_generation(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def set(self, candidates: List[str], generation: int) -> None:
        """写入一批候选（先清掉过期结果），并触发重绘让幽灵浮现。

        顺带去空白、去空项、去重——状态机自持，不依赖调用方是否已去重。
        """
        with self._lock:
            if generation != self._generation:
                return              # 过期预测，丢弃
            out: List[str] = []
            seen = set()
            for c in candidates:
                t = c.strip()
                if t and t not in seen:
                    seen.add(t)
                    out.append(t)
            self._candidates = out
            self._index = 0
        self._invalidate()

    def _invalidate(self) -> None:
        """从后台线程触发一次 UI 重绘（官方线程安全）。无 app（尚未进入 prompt）则跳过。"""
        app = self._app
        if app is not None:
            try:
                app.invalidate()
            except Exception:
                pass

    def bind_app(self, app) -> None:
        """主线程渲染时把当前 Application 记下，供后台线程 invalidate。"""
        if app is not None:
            self._app = app

    # ---- 输入层侧（主线程）----

    def has_candidates(self) -> bool:
        with self._lock:
            return bool(self._candidates)

    def current(self) -> Optional[str]:
        with self._lock:
            if not self._candidates:
                return None
            return self._candidates[self._index % len(self._candidates)]

    def next(self) -> None:
        with self._lock:
            if self._candidates:
                self._index = (self._index + 1) % len(self._candidates)

    def prev(self) -> None:
        with self._lock:
            if self._candidates:
                self._index = (self._index - 1) % len(self._candidates)

    def index_of(self) -> tuple:
        """(当前序号 1-based, 总数)，供提示显示。无候选返回 (0, 0)。"""
        with self._lock:
            n = len(self._candidates)
            return (0, 0) if not n else (self._index % n + 1, n)

    def clear(self) -> None:
        with self._lock:
            self._candidates = []
            self._index = 0


# 全局单例：cli 触发预测、input 层读取。会话级一份。
_state = SuggestState()


def state() -> SuggestState:
    return _state


class NextCommandAutoSuggest(AutoSuggest):
    """空输入时把「下一步命令」当幽灵文本；一有输入即返回 None（幽灵消失）。"""

    def __init__(self, st: SuggestState) -> None:
        self._st = st

    def get_suggestion(self, buffer, document: Document) -> Optional[Suggestion]:
        # 每次渲染（主线程）顺手把 app 记下，供后台线程 invalidate 用
        from prompt_toolkit.application import get_app
        self._st.bind_app(get_app())

        if document.text_before_cursor.strip():
            return None              # 用户已在输入 → 不提示
        cur = self._st.current()
        return Suggestion(cur) if cur else None


def _history_candidates(limit: int) -> List[str]:
    """历史兜底：最近的去重命令（最新优先）。零成本、即时幽灵，LLM 没回来前先顶上。"""
    from .input import history_strings
    out: List[str] = []
    for c in reversed(history_strings()):
        c = c.strip()
        if c and c not in out:
            out.append(c)
            if len(out) >= limit:
                break
    return out


# 「预测下一步」的专用 system prompt：只吐命令、多行、可空，不解释。
_PREDICT_SYSTEM = """# 角色
你是终端助手，任务是预测用户下一步最可能想执行的 shell 命令。

# 依据
下方「历史」是用户最近的命令与输出（可能为空）。结合这些和当前运行环境，
推断用户接下来大概率要做什么。

# 输出（严格）
只输出命令本身，每行一条，按可能性从高到低，最多 {n} 条。
不要编号、不要解释、不要 markdown 代码块、不要反引号。
若没有明显合理的下一步，就输出空（不要硬凑一条）。
"""


_NUM_PREFIX = re.compile(r"^\d+[.)、]\s*")


def _clean_candidates(raw: str, limit: int) -> List[str]:
    """把 LLM 输出清洗成候选命令列表：逐行、去代码块围栏/反引号、去编号、去空、去重、封顶。"""
    out: List[str] = []
    for line in (raw or "").splitlines():
        t = line.strip()
        if not t or t.startswith("```") or t.startswith("~~~"):
            continue
        t = t.strip("`").strip()
        t = _NUM_PREFIX.sub("", t).strip()
        if t and t not in out:
            out.append(t)
            if len(out) >= limit:
                break
    return out


def _has_backend(cfg: BackendConfig) -> bool:
    """是否具备可调 LLM 的后端（与 cli 的 keyless 判定同一口径）。"""
    if cfg.provider == "none":
        return False
    if cfg.provider == "ollama":
        return True
    return bool(cfg.api_key) or cfg.source in ("ollama", "local_proxy")


def _predict_via_llm(cfg: BackendConfig, memory: Optional[Memory], n: int) -> List[str]:
    """用 LLM 预测下一步命令。任何失败返回 []（调用方用历史兜底顶着）。"""
    from .llm import _chat
    from .context import collect
    try:
        history = memory.to_messages() if memory is not None else []
    except Exception:
        history = []
    try:
        env = collect()
    except Exception:
        env = ""
    system = _PREDICT_SYSTEM.format(n=n)
    if env:
        system += f"\n# 运行环境\n{env}\n"
    try:
        raw = _chat("请预测用户下一步最可能想执行的命令。", cfg, system=system, history=history)
    except Exception:
        return []                                   # LLM 失败 → 历史兜底顶着
    return _clean_candidates(raw, n)


def trigger_prediction(cfg: BackendConfig, memory: Optional[Memory]) -> None:
    """命令跑完后（或启动首屏）触发一次预测。同步给历史兜底（即时幽灵），LLM 异步覆盖。

    非阻塞：LLM 在 daemon 线程里跑，慢/失败都不影响主循环；结果回来经 invalidate 浮现。
    """
    from .config import load_settings
    try:
        s = load_settings()
        if not s.get("predict_next_command", True):
            return
        n = s.get("suggest_candidates", 3)
    except Exception:
        n = 3

    gen = _state.new_generation()
    _state.set(_history_candidates(n), gen)          # 历史兜底即时生效

    if not _has_backend(cfg):
        return                                         # 无后端 → 只留历史兜底

    def _run() -> None:
        try:
            cands = _predict_via_llm(cfg, memory, n)
        except Exception:
            cands = []
        if cands:
            _state.set(cands, gen)

    threading.Thread(target=_run, daemon=True).start()


# ---- 语义历史搜索（/find）：用自然语言翻历史命令 ----

_SEARCH_SYSTEM = """# 角色
你是终端助手。给你一份用户的历史命令清单和一句自然语言描述，找出最相关的命令。

# 输出（严格）
只输出匹配的命令原文，每行一条，按相关度从高到低，最多 {n} 条。
不要编号、不要解释、不要 markdown 代码块、不要反引号。没有匹配就输出空。
"""


def search_history(query: str, cfg: BackendConfig, n: int = 5) -> List[str]:
    """语义搜索命令历史：自然语言 → 最相关的历史命令。失败返回 []。"""
    from .llm import _chat
    from .input import history_strings
    hist = list(dict.fromkeys(reversed(history_strings())))   # 最新在前、去重
    if not hist:
        return []
    hist = hist[:200]                                         # 封顶，控制 prompt 体积
    system = _SEARCH_SYSTEM.format(n=n)
    user = "用户的历史命令：\n" + "\n".join(hist) + f"\n\n用户想找：{query}"
    try:
        raw = _chat(user, cfg, system=system)
    except Exception:
        return []
    return _clean_candidates(raw, n)
