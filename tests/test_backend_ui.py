"""后端选择流程测试（choose_backend 的验证筛选 + 持久化分支）。"""
from __future__ import annotations

import aish.backend_ui as bui
from aish.config import BackendConfig


def _cfg(**kw):
    d = dict(name="x", provider="anthropic", api_key="k",
             base_url="https://h", model="m", source="manual")
    d.update(kw)
    return BackendConfig(**d)


def _patch_ui(monkeypatch, usable, verified, dropped):
    """把 choose_backend 的网络/持久化/输入全部隔离，返回 capture dict。"""
    monkeypatch.setattr(bui, "load_saved", lambda: None)
    monkeypatch.setattr(bui, "discover", lambda: (usable, []))
    monkeypatch.setattr(bui, "verify_claude_candidates",
                        lambda cands, timeout=8: (verified, dropped))
    capture = {}
    monkeypatch.setattr(bui, "save_selected",
                        lambda cfg, persist_key: capture.update(cfg=cfg, persist_key=persist_key) or "path")
    return capture


def test_choose_backend_keeps_verified_claude_json(monkeypatch):
    claude = _cfg(name="CC", source="claude_json", api_key="good")
    env = _cfg(name="Env", source="env")
    capture = _patch_ui(monkeypatch, [claude, env], verified=[claude], dropped=[])
    monkeypatch.setattr(bui, "_ask", lambda prompt: "1")
    chosen = bui.choose_backend()
    assert chosen is claude
    assert capture["cfg"] is claude
    assert capture["persist_key"] is True   # claude_json 已验证 key 直接落盘


def test_choose_backend_drops_invalid_claude_falls_to_cmdonly(monkeypatch):
    claude = _cfg(name="CC", source="claude_json", api_key="bad")
    _patch_ui(monkeypatch, [claude], verified=[], dropped=["Claude Code 候选 ...：HTTP 401，已跳过"])
    monkeypatch.setattr(bui, "_ask", lambda prompt: "2")   # 无可用后端 → idx_cmdonly=2
    chosen = bui.choose_backend()
    assert chosen.source == "none"   # 仅命令模式兜底


def test_choose_backend_claude_json_bad_settings_ok(monkeypatch):
    cj = _cfg(name="CC-json", source="claude_json", api_key="hash")
    cs = _cfg(name="CC-settings", source="claude_code", api_key="sk-good")
    capture = _patch_ui(monkeypatch, [cj, cs], verified=[cs], dropped=["...json 401..."])
    monkeypatch.setattr(bui, "_ask", lambda prompt: "1")
    chosen = bui.choose_backend()
    assert chosen is cs
    assert capture["cfg"] is cs
    assert capture["persist_key"] is False   # claude_code 存引用，不回写 key
