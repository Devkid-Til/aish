"""配置持久化测试（config.load_saved / save_selected）。

用 tmp_path + 环境变量重定向到隔离目录，不碰真实 ~/.config/aish。
"""

from __future__ import annotations

import importlib
import json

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


def test_slugify_reuses_identical_backend(monkeypatch, tmp_path):
    """反复选同一逻辑后端应复用 key（覆盖），不产出 anthropic-2 重复项。"""
    m = _reload_with_tmp(monkeypatch, tmp_path)
    claude = BackendConfig(
        name="Claude Code 配置 (https://api.deepseek.com/anthropic)",
        provider="anthropic", api_key="sk-real-key",
        base_url="https://api.deepseek.com/anthropic",
        model="deepseek-v4-pro[1m]", source="claude_code",
    )
    m.save_selected(claude, persist_key=False)
    m.save_selected(claude, persist_key=False)          # 再选同一候选 → 复用 key
    assert sorted(m.list_backends().keys()) == ["anthropic"]

    # 真正不同的后端（不同 base_url/name）才加序号，不误合并
    other = BackendConfig(
        name="Claude Code 配置 (https://api.other.com)",
        provider="anthropic", api_key="sk-other",
        base_url="https://api.other.com",
        model="claude-haiku-4-5-20251001", source="claude_code",
    )
    m.save_selected(other, persist_key=False)
    assert sorted(m.list_backends().keys()) == ["anthropic", "anthropic-2"]


# ---- 交互会话日志（双轨捕获的全量轨）----

def test_new_session_log_creates_0600_and_slug(monkeypatch, tmp_path):
    """会话日志：0600 权限、文件名带命令梗概、返回路径存在。"""
    m = _reload_with_tmp(monkeypatch, tmp_path)
    p = m.new_session_log("ssh user@host")
    assert p is not None and p.exists()
    assert "ssh-user-host" in p.name
    assert (p.stat().st_mode & 0o777) == 0o600


def test_new_session_log_rotation(monkeypatch, tmp_path):
    """轮转：超过 keep_session_logs 个旧日志被清掉，最新的保留。"""
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    # 先造 25 个旧日志（时间戳序文件名）
    for i in range(25):
        (m.SESSIONS_DIR / f"202601{i:02d}-000000-old.log").touch()
    p = m.new_session_log("ssh host")
    remaining = sorted(m.SESSIONS_DIR.glob("*.log"))
    assert len(remaining) == m._DEFAULT_SETTINGS["keep_session_logs"]
    assert remaining[-1] == p                    # 最新的还在
    assert not (m.SESSIONS_DIR / "20260100-000000-old.log").exists()  # 最旧的已删


def test_load_settings_defaults_and_override(monkeypatch, tmp_path):
    """settings.json：缺失自举默认；用户覆盖生效；坏值忽略回退默认。"""
    m = _reload_with_tmp(monkeypatch, tmp_path)
    s = m.load_settings()
    assert s == {
        "max_look_rounds": 5, "max_total_actions": 10, "auto_diagnose": True,
        "persist_history": True,
        "mem_max_turns": 20, "mem_max_total_chars": 16000, "mem_max_output_chars": 8000,
        "mem_full_turns": 4,
        "max_facts": 50, "max_fact_len": 200,
        "keep_session_logs": 20, "keep_history_files": 30,
        "readonly_whitelist": m._DEFAULT_READONLY,
    }
    assert m.SETTINGS_FILE.exists()              # 自举落盘
    m.SETTINGS_FILE.write_text('{"max_look_rounds": 8, "max_total_actions": -1}',
                               encoding="utf-8")
    s = m.load_settings()
    assert s["max_look_rounds"] == 8             # 合法覆盖生效
    assert s["max_total_actions"] == 10          # 非法值（<=0）回退默认


def test_load_settings_typed_merge(monkeypatch, tmp_path):
    """bool/int 分型校验：bool 键只收 bool，int 键只收正 int（bool 不算 int）。"""
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.load_settings()                            # 自举
    m.SETTINGS_FILE.write_text(
        '{"auto_diagnose": false, "mem_max_turns": 50, "max_total_actions": true}',
        encoding="utf-8")
    s = m.load_settings()
    assert s["auto_diagnose"] is False           # bool 合法覆盖
    assert s["mem_max_turns"] == 50              # int 合法覆盖
    assert s["max_total_actions"] == 10          # bool 塞进 int 键 → 忽略回退默认


def test_load_settings_backfills_missing_keys(monkeypatch, tmp_path):
    """旧版本遗留的 settings.json（缺键）加载后回写补齐到磁盘。"""
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    m.SETTINGS_FILE.write_text('{"max_look_rounds": 8}', encoding="utf-8")
    s = m.load_settings()
    assert s["max_look_rounds"] == 8
    assert s["max_total_actions"] == m._DEFAULT_SETTINGS["max_total_actions"]
    on_disk = json.loads(m.SETTINGS_FILE.read_text(encoding="utf-8"))
    assert on_disk["max_total_actions"] == m._DEFAULT_SETTINGS["max_total_actions"]  # 落盘补齐
    assert on_disk["readonly_whitelist"] == m._DEFAULT_READONLY


def test_persistence_limits_configurable(monkeypatch, tmp_path):
    """settings.json 覆盖持久化上限：max_fact_len 截断、keep_session_logs 轮转都生效。"""
    m = _reload_with_tmp(monkeypatch, tmp_path)
    m.load_settings()                            # 自举
    m.SETTINGS_FILE.write_text(
        '{"max_fact_len": 8, "keep_session_logs": 3}', encoding="utf-8")

    # max_fact_len 生效：超长事实被截到 8 字
    assert m.add_fact("abcdefghijklmnop") is True
    assert m.load_facts() == ["abcdefgh"]

    # keep_session_logs 生效：造 10 个旧日志 + 新建 1 个，只保留最近 3 个
    m.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    for i in range(10):
        (m.SESSIONS_DIR / f"202601{i:02d}-000000-old.log").touch()
    m.new_session_log("ssh host")
    assert len(sorted(m.SESSIONS_DIR.glob("*.log"))) == 3

