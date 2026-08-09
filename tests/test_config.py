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
