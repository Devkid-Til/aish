"""cd 持久化 + Tab 补全测试。

cd：验证主进程目录真的变了（os.chdir 生效），cd - 能回退，坏目录报错不退。
补全：验证 Trie 前缀查找、路径补全的目录/文件结尾符。
"""

from __future__ import annotations

import importlib

import pytest

import aish.config as cfg_mod
import aish.agent as agent_mod
import aish.meta as meta_mod
from aish.memory import Memory
import aish.completion as comp


@pytest.fixture()
def ag_tmp(monkeypatch, tmp_path):
    monkeypatch.setenv("AISH_CONFIG_DIR", str(tmp_path))
    importlib.reload(cfg_mod)
    importlib.reload(meta_mod)
    importlib.reload(agent_mod)
    yield agent_mod


# ---- cd 持久化 ----

def test_is_cd_detects_plain_cd(ag_tmp):
    ag = ag_tmp
    assert ag._is_cd("cd /usr") is True
    assert ag._is_cd("cd") is True
    assert ag._is_cd("cd ..") is True
    assert ag._is_cd("ls") is False
    assert ag._is_cd("cd /usr && ls") is False   # 串联的不拦截（子进程一次性 cd）


def test_cd_changes_main_process_dir(ag_tmp, tmp_path, monkeypatch):
    """cd 后主进程 cwd 真的变了（不再随子进程退出失效）。"""
    import os
    ag = ag_tmp
    target = tmp_path / "sub"
    target.mkdir()
    start = os.getcwd()
    try:
        ag.handle_input(f"cd {target}", None, Memory())
        assert os.getcwd() == str(target)         # 主进程目录已变
    finally:
        os.chdir(start)


def test_cd_bad_dir_reports_error(ag_tmp, capsys):
    """cd 到不存在的目录：报错（不退 REPL），退出码非 0 进记忆。"""
    ag = ag_tmp
    mem = Memory()
    ag.handle_input("cd /no/such/dir/xyz", None, mem)
    out = capsys.readouterr().out
    assert "没有那个目录" in out
    assert mem.turns[-1].exit_code == 1


def test_cd_dash_returns_to_previous(ag_tmp, tmp_path, monkeypatch):
    """cd - 回到上一个目录（OLDPWD）。"""
    import os
    ag = ag_tmp
    a = tmp_path / "a"; a.mkdir()
    b = tmp_path / "b"; b.mkdir()
    start = os.getcwd()
    try:
        os.chdir(a)
        ag.handle_input(f"cd {b}", None, Memory())
        assert os.getcwd() == str(b)
        ag.handle_input("cd -", None, Memory())
        assert os.getcwd() == str(a)
    finally:
        os.chdir(start)


# ---- Tab 补全 ----

def test_trie_prefix_completions():
    t = comp._Trie()
    for w in ("git", "go", "grep", "ls"):
        t.insert(w)
    assert sorted(t.completions("g")) == ["git", "go", "grep"]
    assert t.completions("gi") == ["git"]
    assert t.completions("zzz") == []


def test_trie_build_includes_path_and_builtins():
    """懒构建的 Trie 含 PATH 命令与内建（python3/sh 之类应在，cd 内建应在）。"""
    t = comp._build_trie()
    assert t.completions("cd")            # cd 内建可补
    # python3 大概率在 PATH（宽松断言：至少有大量命令可补）
    assert len(t.completions("")) > 50


def test_path_completions_dir_slash_file_space(tmp_path, monkeypatch):
    """路径补全：目录结尾 /，文件结尾空格。"""
    (tmp_path / "somedir").mkdir()
    (tmp_path / "somefile.txt").write_text("x")
    monkeypatch.chdir(tmp_path)
    comps = comp._path_completions("some")
    assert any(c == "somedir/" for c in comps)
    assert any(c == "somefile.txt " for c in comps)


def test_path_completions_root_no_double_slash():
    """根路径补全不应出现 //：/u 补出 /usr 而非 //usr（dirname 是 / 时不重复加分隔符）。

    回归：disp_dir 原为 dirname + os.sep，dirname="/" 时拼成 "//"，导致 //usr。
    """
    comps = comp._path_completions("/us")
    assert comps, "应能补出 /usr 等"
    assert all(not c.startswith("//") for c in comps)
    assert any(c.startswith("/us") for c in comps)


def test_path_completions_trailing_slash_dir(tmp_path, monkeypatch):
    """已带尾斜杠的目录前缀（如 sub/）：不重复加 /，补出其内条目。"""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "inner.txt").write_text("x")
    monkeypatch.chdir(tmp_path)
    comps = comp._path_completions("sub/in")
    assert any(c == "sub/inner.txt " for c in comps)
    assert all("//" not in c for c in comps)
