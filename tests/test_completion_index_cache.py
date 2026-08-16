"""命令索引磁盘缓存 + 指纹失效测试。

$PATH 命令名 Trie 的落盘缓存：指纹命中直接读列表（省冷扫），失配才真扫。刷新由
指纹变化触发（每次 _build_trie 都算指纹），不需要常驻线程。
"""

from __future__ import annotations

import aish.completion as comp


def _reset():
    comp._trie = None
    comp._trie_fp = None


def test_path_fingerprint_stable_within_process():
    fp1 = comp._path_fingerprint()
    fp2 = comp._path_fingerprint()
    assert fp1 == fp2
    assert fp1                          # 非空


def test_save_and_load_cmd_index_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(comp, "CMD_INDEX_FILE", tmp_path / "cmd_index.json")
    names = ["git", "ls", "python3"]
    comp._save_cmd_index("fp123", names)
    assert comp._load_cmd_index("fp123") == names
    assert comp._load_cmd_index("fp-other") is None      # 指纹不符 → 回退真扫


def test_load_cmd_index_corrupt_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(comp, "CMD_INDEX_FILE", tmp_path / "cmd_index.json")
    (tmp_path / "cmd_index.json").write_text("{not json", encoding="utf-8")
    assert comp._load_cmd_index("fp123") is None


def test_load_cmd_index_non_utf8_returns_none(tmp_path, monkeypatch):
    """非 UTF-8 字节（半截写入/坏缓存）→ 返回 None 回退真扫，而非 UnicodeDecodeError 穿透崩溃。"""
    monkeypatch.setattr(comp, "CMD_INDEX_FILE", tmp_path / "cmd_index.json")
    (tmp_path / "cmd_index.json").write_bytes(b"\xff\xfe\x00{broken")
    assert comp._load_cmd_index("fp123") is None


def test_build_trie_caches_and_rebuilds_on_change(tmp_path, monkeypatch):
    """首建落缓存；指纹不变复用内存 Trie（不重扫）；指纹变才重建。"""
    monkeypatch.setattr(comp, "CMD_INDEX_FILE", tmp_path / "cmd_index.json")
    _reset()
    fp = comp._path_fingerprint()

    monkeypatch.setattr(comp, "_scan_path_names", lambda: ["fakecmd", "ls"])
    t1 = comp._build_trie()
    assert "fakecmd" in t1.completions("fake")
    assert (tmp_path / "cmd_index.json").exists()       # 首建已落缓存

    # 指纹不变 → 复用内存 Trie，不触发真扫
    calls = {"n": 0}

    def _scan():
        calls["n"] += 1
        return ["fakecmd", "ls"]

    monkeypatch.setattr(comp, "_scan_path_names", _scan)
    comp._build_trie()
    assert calls["n"] == 0

    # 模拟 PATH 变化 → 指纹变 → 重建（触发真扫）
    monkeypatch.setattr(comp, "_path_fingerprint", lambda: fp + "changed")
    monkeypatch.setattr(comp, "_scan_path_names", lambda: ["newcmd"])
    t2 = comp._build_trie()
    assert "newcmd" in t2.completions("new")
    _reset()
