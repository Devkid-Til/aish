"""后端探测测试（discovery）。

本地代理候选探测基于「工具痕迹」（文件是否存在），不发网络请求，可直接测。
verify_backend 涉及真实网络，用 mock 隔离。
"""

from __future__ import annotations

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
    monkeypatch.setattr("aish.llm.translate_to_command", lambda text, cfg: "ls")
    ok, msg = disc.verify_backend(BackendConfig("x", "anthropic", "k", "http://h", "m", "local_proxy_candidate"))
    assert ok is True


def test_verify_backend_failure(monkeypatch):
    from aish.llm import LLMError
    def boom(text, cfg):
        raise LLMError("连接被拒绝")
    monkeypatch.setattr("aish.llm.translate_to_command", boom)
    ok, msg = disc.verify_backend(BackendConfig("x", "anthropic", "k", "http://h", "m", "local_proxy_candidate"))
    assert ok is False
    assert "连接被拒绝" in msg
