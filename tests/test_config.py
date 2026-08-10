"""配置持久化测试（config.load_saved / save_selected）。

用 tmp_path + 环境变量重定向到隔离目录，不碰真实 ~/.config/aish。
"""

from __future__ import annotations

import importlib

import aish.config as cfg_mod
from aish.config import BackendConfig


def _reload_with_tmp(monkeypatch, tmp_path):
    """把 config 的 CONFIG_DIR/CONFIG_FILE 指向临时目录后重载模块。"""
    monkeypatch.setenv("AISH_CONFIG_DIR", str(tmp_path))
    importlib.reload(cfg_mod)
    return cfg_mod


def _sample(provider="openai_compat", source="manual"):
    return BackendConfig(
        name="DeepSeek", provider=provider,
        api_key="sk-test", base_url="https://api.deepseek.com",
        model="deepseek-chat", source=source,
    )


def test_save_and_load_roundtrip(monkeypatch, tmp_path):
    m = _reload_with_tmp(monkeypatch, tmp_path)
    cfg = _sample()
    m.save_selected(cfg, persist_key=True)
    loaded = m.load_saved()
    assert loaded is not None
    assert loaded.provider == "openai_compat"
    assert loaded.model == "deepseek-chat"
    assert loaded.api_key == "sk-test"


def test_key_not_persisted_when_flag_off(monkeypatch, tmp_path):
    m = _reload_with_tmp(monkeypatch, tmp_path)
    cfg = _sample(source="env")
    m.save_selected(cfg, persist_key=False)
    # 落盘的文件里不应包含 key
    raw = m.CONFIG_FILE.read_text(encoding="utf-8")
    assert "sk-test" not in raw


def test_load_missing_returns_none(monkeypatch, tmp_path):
    m = _reload_with_tmp(monkeypatch, tmp_path)
    assert m.load_saved() is None


def test_load_corrupt_returns_none(monkeypatch, tmp_path):
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    m.CONFIG_FILE.write_text("{ not valid json", encoding="utf-8")
    assert m.load_saved() is None


def test_clear_saved(monkeypatch, tmp_path):
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.save_selected(_sample(), persist_key=True)
    assert m.CONFIG_FILE.exists()
    m.clear_saved()
    assert not m.CONFIG_FILE.exists()


# ---- 多配置管理 ----

def test_multi_save_list_use_del(monkeypatch, tmp_path):
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.save_backend("deepseek", _sample(), persist_key=True)
    m.save_backend("claude", BackendConfig(
        name="Anthropic", provider="anthropic", api_key="sk-b",
        base_url="https://api.anthropic.com", model="claude-haiku-4-5", source="manual"),
        persist_key=True, make_current=False)

    assert sorted(m.list_backends().keys()) == ["claude", "deepseek"]
    assert m.current_key() == "deepseek"          # 第一个 add 默认成为当前
    assert m.load_saved().name == "DeepSeek"

    assert m.set_current("claude") is True
    assert m.load_saved().name == "Anthropic"

    assert m.delete_backend("deepseek") is True
    assert "deepseek" not in m.list_backends()
    assert m.delete_backend("nonexistent") is False
    assert m.set_current("nonexistent") is False


def test_delete_current_clears_pointer(monkeypatch, tmp_path):
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.save_backend("a", _sample(), persist_key=True)
    assert m.current_key() == "a"
    m.delete_backend("a")
    assert m.current_key() is None
    assert m.load_saved() is None


def test_save_backend_key_not_persisted_when_flag_off(monkeypatch, tmp_path):
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.save_backend("claude", _sample(provider="anthropic", source="env"), persist_key=False)
    assert "sk-test" not in m.CONFIG_FILE.read_text(encoding="utf-8")


def test_update_model(monkeypatch, tmp_path):
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.save_backend("deepseek", _sample(), persist_key=True)
    assert m.update_model("deepseek", "deepseek-reasoner") is True
    assert m.load_saved().model == "deepseek-reasoner"
    assert m.update_model("nonexistent", "x") is False


def test_legacy_format_auto_migrates(monkeypatch, tmp_path):
    """旧格式（只有 selected）load_saved 时自动迁移为多配置。"""
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    m.CONFIG_FILE.write_text(
        '{"selected": {"name": "Old", "provider": "openai_compat", "api_key": "sk-old",'
        ' "base_url": "https://x", "model": "m1", "source": "manual"}}',
        encoding="utf-8")
    cfg = m.load_saved()
    assert cfg is not None and cfg.name == "Old" and cfg.api_key == "sk-old"
    # 已迁移为新格式
    assert "backends" in m.CONFIG_FILE.read_text(encoding="utf-8")
    assert m.current_key() == "default"


def test_env_source_refills_key_on_load(monkeypatch, tmp_path):
    """env 来源的配置，加载时从环境变量回填 key。"""
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.save_backend("claude", BackendConfig(
        name="Anthropic (env)", provider="anthropic", api_key="",
        base_url="https://api.anthropic.com", model="m", source="env"),
        persist_key=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-from-env")
    assert m.load_saved().api_key == "sk-from-env"
