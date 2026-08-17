"""幽灵建议模块测试：候选状态机 / 空输入判定 / 输出清洗 / 语义历史搜索。

不驱动真实终端——直接测 SuggestState、NextCommandAutoSuggest.get_suggestion、
_clean_candidates、search_history 的纯逻辑；LLM 调用 monkeypatch _chat 隔离网络。
"""

from __future__ import annotations

import prompt_toolkit.application as pta
from prompt_toolkit.document import Document

import aish.config as cfg_mod
import aish.input as inp
import aish.llm as llm
import aish.suggest as suggest
from aish.config import BackendConfig
from aish.suggest import NextCommandAutoSuggest, SuggestState


def _sample_cfg(**kw) -> BackendConfig:
    d = dict(name="DeepSeek", provider="openai_compat", api_key="sk-test",
             base_url="https://api.deepseek.com", model="deepseek-chat", source="manual")
    d.update(kw)
    return BackendConfig(**d)


# ---- 候选状态机 ----

def test_state_set_cycle_and_index():
    st = SuggestState()
    st.set(["a", "b", "c"], st.new_generation())
    assert st.has_candidates() is True
    assert st.current() == "a"
    assert st.index_of() == (1, 3)
    st.next()
    assert st.current() == "b"
    st.next(); st.next()
    assert st.current() == "a"                      # 循环回绕
    st.prev()
    assert st.current() == "c"                      # prev 反向回绕
    st.clear()
    assert st.has_candidates() is False
    assert st.current() is None
    assert st.index_of() == (0, 0)


def test_state_stale_generation_dropped():
    st = SuggestState()
    g1 = st.new_generation()
    g2 = st.new_generation()
    st.set(["old"], g1)                             # 过期 → 丢弃
    assert st.has_candidates() is False
    st.set(["new"], g2)
    assert st.current() == "new"


def test_state_set_strips_and_drops_blanks():
    st = SuggestState()
    st.set(["  git status  ", "", "  ", "git status", "ls"], st.new_generation())
    assert st.current() == "git status"
    assert st.index_of() == (1, 2)                  # 空项剔除、重复去重 → 只剩 2 条


# ---- 空输入才提示（产品约束核心）----

def test_get_suggestion_empty_shows_current(monkeypatch):
    st = SuggestState()
    st.set(["git status", "ls"], st.new_generation())
    monkeypatch.setattr(pta, "get_app", lambda: None)
    sugg = NextCommandAutoSuggest(st).get_suggestion(None, Document("", 0))
    assert sugg is not None and sugg.text == "git status"


def test_get_suggestion_nonempty_hides(monkeypatch):
    st = SuggestState()
    st.set(["git status"], st.new_generation())
    monkeypatch.setattr(pta, "get_app", lambda: None)
    sugg = NextCommandAutoSuggest(st).get_suggestion(None, Document("git", 3))
    assert sugg is None                             # 用户已在输入 → 幽灵消失


def test_get_suggestion_empty_no_candidates_is_none(monkeypatch):
    st = SuggestState()
    monkeypatch.setattr(pta, "get_app", lambda: None)
    sugg = NextCommandAutoSuggest(st).get_suggestion(None, Document("", 0))
    assert sugg is None


# ---- 输出清洗 ----

def test_clean_candidates_strips_fences_numbering_dedup():
    raw = "```\n1. git status\n2) git diff\n`git status`\n\ngit log\n"
    assert suggest._clean_candidates(raw, 5) == ["git status", "git diff", "git log"]


def test_clean_candidates_caps():
    assert suggest._clean_candidates("a\nb\nc\nd", 2) == ["a", "b"]


def test_clean_candidates_empty():
    assert suggest._clean_candidates("", 3) == []
    assert suggest._clean_candidates("```\n~~~", 3) == []


# ---- 历史兜底 ----

def test_history_candidates_dedup_recent_first(monkeypatch):
    # history_strings 旧→新；reversed 后最新在前、去重
    monkeypatch.setattr(inp, "history_strings",
                        lambda: ["ls", "git status", "ls", "git log"])
    assert suggest._history_candidates(3) == ["git log", "ls", "git status"]


# ---- 后端判定 ----

def test_has_backend_matrix():
    assert suggest._has_backend(BackendConfig(name="c", provider="none", source="manual")) is False
    assert suggest._has_backend(BackendConfig(name="o", provider="ollama", source="manual")) is True
    assert suggest._has_backend(_sample_cfg()) is True
    assert suggest._has_backend(_sample_cfg(api_key="", source="local_proxy")) is True
    assert suggest._has_backend(_sample_cfg(api_key="", source="manual")) is False


# ---- LLM 预测 / 触发接线 ----

def test_predict_via_llm_cleans(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda *a, **k: "1. git status\n2. git log")
    import aish.context as ctx
    monkeypatch.setattr(ctx, "collect", lambda: "")
    assert suggest._predict_via_llm(_sample_cfg(), None, 2) == ["git status", "git log"]


def test_predict_via_llm_failure_returns_empty(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("no backend")
    monkeypatch.setattr(llm, "_chat", _boom)
    import aish.context as ctx
    monkeypatch.setattr(ctx, "collect", lambda: "")
    assert suggest._predict_via_llm(_sample_cfg(), None, 2) == []


def test_trigger_disabled_by_setting(monkeypatch):
    monkeypatch.setattr(cfg_mod, "load_settings",
                        lambda: {"predict_next_command": False})
    st = SuggestState()
    monkeypatch.setattr(suggest, "_state", st)
    suggest.trigger_prediction(_sample_cfg(), None)
    assert st.has_candidates() is False            # 关掉开关 → 完全不预测


def test_trigger_history_fallback_when_no_backend(monkeypatch):
    monkeypatch.setattr(cfg_mod, "load_settings",
                        lambda: {"predict_next_command": True, "suggest_candidates": 3})
    monkeypatch.setattr(inp, "history_strings", lambda: ["ls", "git status"])
    st = SuggestState()
    monkeypatch.setattr(suggest, "_state", st)
    # 无后端（provider=none）→ 只留历史兜底，不调 LLM
    suggest.trigger_prediction(BackendConfig(name="cmd", provider="none", source="manual"), None)
    assert st.current() == "git status"            # reversed → 最新在前


# ---- 语义历史搜索 /find ----

def test_search_history_returns_matches(monkeypatch):
    monkeypatch.setattr(inp, "history_strings",
                        lambda: ["git log", "git status", "npm test"])
    monkeypatch.setattr(llm, "_chat", lambda *a, **k: "1. git status\n2. git log")
    assert suggest.search_history("查看状态", _sample_cfg()) == ["git status", "git log"]


def test_search_history_empty_history_returns_empty(monkeypatch):
    monkeypatch.setattr(inp, "history_strings", lambda: [])
    assert suggest.search_history("q", _sample_cfg()) == []


def test_search_history_llm_failure_returns_empty(monkeypatch):
    monkeypatch.setattr(inp, "history_strings", lambda: ["ls"])
    monkeypatch.setattr(llm, "_chat", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert suggest.search_history("q", _sample_cfg()) == []
