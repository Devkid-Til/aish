"""后端探测测试（discovery）。

本地代理候选探测基于「工具痕迹」（文件是否存在），不发网络请求，可直接测。
verify_backend 涉及真实网络，用 mock 隔离。
"""

from __future__ import annotations

import json
from pathlib import Path

import aish.discovery as disc
from aish.config import BackendConfig


def _patch_home(monkeypatch, tmp_path, make_cc_switch=True):
    """把 Path.home() 指向临时目录，可选地造一个 .cc-switch 痕迹。"""
    if make_cc_switch:
        (tmp_path / ".cc-switch").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))


def test_local_proxy_candidate_listed_when_trace_exists(monkeypatch, tmp_path):
    _patch_home(monkeypatch, tmp_path, make_cc_switch=True)
    candidates = disc._scan_local_proxies()
    assert len(candidates) == 1
    c = candidates[0]
    assert "cc-switch" in c.name
    assert c.base_url == "http://127.0.0.1:15721"
    assert c.source == "local_proxy_candidate"
    assert c.provider == "anthropic"


def test_no_candidate_without_trace(monkeypatch, tmp_path):
    _patch_home(monkeypatch, tmp_path, make_cc_switch=False)
    assert disc._scan_local_proxies() == []


def test_candidate_is_not_pre_verified(monkeypatch, tmp_path):
    """候选探测不应发网络请求——这里通过不 mock 网络也能返回来佐证。

    若探测函数发了网络请求，在 CI 干净环境大概率超时/失败，测试就会变慢或失败。
    """
    _patch_home(monkeypatch, tmp_path, make_cc_switch=True)
    # 直接调用应快速返回（无网络），若卡住说明误加了网络探测
    candidates = disc._scan_local_proxies()
    assert candidates, "应列出候选而无需网络"


def test_verify_backend_success(monkeypatch):
    monkeypatch.setattr("aish.llm.probe_backend", lambda cfg, timeout=8: ("ok", "连接成功"))
    ok, msg = disc.verify_backend(BackendConfig("x", "anthropic", "k", "http://h", "m", "local_proxy_candidate"))
    assert ok is True


def test_verify_backend_failure(monkeypatch):
    monkeypatch.setattr("aish.llm.probe_backend", lambda cfg, timeout=8: ("bad_key", "HTTP 401：key 无效"))
    ok, msg = disc.verify_backend(BackendConfig("x", "anthropic", "k", "http://h", "m", "local_proxy_candidate"))
    assert ok is False
    assert "401" in msg


def _patch_home_claude(monkeypatch, tmp_path):
    """把 Path.home() 指向临时目录（不造 cc-switch 痕迹，只测 Claude settings）。"""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))


def test_claude_settings_env_key_discovered(monkeypatch, tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"env": {
            "ANTHROPIC_API_KEY": "sk-test-123",
            "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
            "ANTHROPIC_MODEL": "deepseek-v4-pro[1m]",
        }}))
    _patch_home_claude(monkeypatch, tmp_path)
    out = disc._scan_claude_settings()
    assert len(out) == 1
    c = out[0]
    assert c.provider == "anthropic"
    assert c.api_key == "sk-test-123"
    assert c.base_url == "https://api.deepseek.com/anthropic"
    assert c.model == "deepseek-v4-pro[1m]"
    assert c.source == "claude_code"


def test_claude_settings_auth_token_fallback(monkeypatch, tmp_path):
    # DeepSeek 官方文档用 ANTHROPIC_AUTH_TOKEN 放 key，也应被复用
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "sk-auth-456", "ANTHROPIC_BASE_URL": "https://x"}}))
    _patch_home_claude(monkeypatch, tmp_path)
    out = disc._scan_claude_settings()
    assert len(out) == 1
    assert out[0].api_key == "sk-auth-456"


def test_claude_settings_no_key_returns_empty(monkeypatch, tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"permissions": {}}))
    _patch_home_claude(monkeypatch, tmp_path)
    assert disc._scan_claude_settings() == []


def test_claude_settings_short_custom_key_discovered(monkeypatch, tmp_path):
    # 公司自建兼容端点的 key 可能是任意格式（无 sk- 前缀、长度 < 20），也必须原样复用
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_API_KEY": "abc123", "ANTHROPIC_BASE_URL": "https://x"}}))
    _patch_home_claude(monkeypatch, tmp_path)
    out = disc._scan_claude_settings()
    assert len(out) == 1
    assert out[0].api_key == "abc123"


def test_claude_json_approved_hashes_are_not_keys(monkeypatch, tmp_path):
    # ~/.claude.json 的 customApiKeyResponses.approved 存的是 hash（非明文 key），
    # 不能据此还原 key——只有 settings.json env 才产出后端
    (tmp_path / ".claude.json").write_text(json.dumps({
        "customApiKeyResponses": {"approved": ["4db69600000000000000"], "rejected": []}
    }))
    _patch_home_claude(monkeypatch, tmp_path)
    assert disc._scan_claude_settings() == []


def test_claude_json_approved_creates_candidates(tmp_path):
    # claude.json 的 approved 条目 → 候选（source=claude_json），base_url/model 与 settings 配对
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude.json").write_text(json.dumps({
        "customApiKeyResponses": {"approved": ["key-a", "key-b"], "rejected": []}
    }))
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
                            "ANTHROPIC_MODEL": "deepseek-v4-pro[1m]"}}))
    out = disc._scan_claude_json(tmp_path)
    assert [c.api_key for c in out] == ["key-a", "key-b"]
    for c in out:
        assert c.provider == "anthropic"
        assert c.source == "claude_json"
        assert c.base_url == "https://api.deepseek.com/anthropic"
        assert c.model == "deepseek-v4-pro[1m]"


def test_claude_json_no_approved_returns_empty(tmp_path):
    (tmp_path / ".claude.json").write_text(json.dumps({
        "customApiKeyResponses": {"approved": [], "rejected": []}
    }))
    assert disc._scan_claude_json(tmp_path) == []


def test_claude_json_candidates_capped_at_five(tmp_path):
    (tmp_path / ".claude.json").write_text(json.dumps({
        "customApiKeyResponses": {"approved": [f"key-{i}" for i in range(8)], "rejected": []}
    }))
    out = disc._scan_claude_json(tmp_path)
    assert len(out) == 5


def test_verify_claude_candidates_keeps_ok_drops_bad(monkeypatch):
    def fake_probe(cfg, timeout=8):
        return ("ok", "连接成功") if cfg.api_key == "good" else ("bad_key", "HTTP 401：key 无效")
    monkeypatch.setattr("aish.llm.probe_backend", fake_probe)
    cands = [
        BackendConfig("c1", "anthropic", "good", "https://x", "m", "claude_json"),
        BackendConfig("c2", "anthropic", "bad", "https://x", "m", "claude_json"),
    ]
    ok_list, hints = disc.verify_claude_candidates(cands)
    assert [c.api_key for c in ok_list] == ["good"]
    assert len(hints) == 1
    assert "401" in hints[0]
