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


# ---- cd（走常驻 shell，cwd 经 OSC7 读回）----

def _fake_backend(monkeypatch, cwd_after):
    """桩一个常驻 shell 后端：cd 后 cwd 变为 cwd_after，模拟 OSC7 已读回。"""
    import aish.shell_backend as sb
    class _B:
        available = True
        _cwd = cwd_after
        @property
        def cwd(self): return self._cwd
    b = _B()
    monkeypatch.setattr(sb.ShellBackend, "_instance", b)
    monkeypatch.setattr(sb, "run_persistent",
                        lambda c, echo=True, **kw: (0, ""))
    return b


def test_cd_goes_to_persistent_shell(ag_tmp, tmp_path, monkeypatch):
    """cd 不再主进程拦截，而是直通常驻 shell；命令被执行（run_persistent 收到 cd）。"""
    import aish.shell_backend as sb
    target = tmp_path / "sub"; target.mkdir()
    sent = []
    class _B:
        available = True
        _cwd = str(target)
        @property
        def cwd(self): return self._cwd
    monkeypatch.setattr(sb.ShellBackend, "_instance", _B())
    monkeypatch.setattr(sb, "run_persistent",
                        lambda c, capture=True, interactive_stdin=False, echo=True, **kw: sent.append(c) or (0, ""))
    ag = ag_tmp
    ag.handle_input(f"cd {target}", None, Memory())
    assert sent == [f"cd {target}"]            # cd 真发给了常驻 shell


def test_prompt_dir_follows_shell_cwd(ag_tmp, tmp_path, monkeypatch):
    """提示符目录跟随常驻 shell 的 cwd（cd 后经 OSC7 读回），而非主进程 os.getcwd()。"""
    import aish.context as ctx
    target = tmp_path / "mydir"; target.mkdir()
    _fake_backend(monkeypatch, str(target))
    pc = ctx.prompt_context()
    assert pc["dir"] == "mydir"                # 显示 shell 的当前目录


def test_cd_error_output_from_shell(ag_tmp, monkeypatch):
    """cd 到不存在目录：常驻 shell 返回非 0 与错误文本，进记忆。"""
    import aish.shell_backend as sb
    class _B:
        available = True
        @property
        def cwd(self): return "/"
    monkeypatch.setattr(sb.ShellBackend, "_instance", _B())
    monkeypatch.setattr(sb, "run_persistent",
                        lambda c, capture=True, interactive_stdin=False, echo=True, **kw: (1, "cd: no such file or directory: /no/such\n"))
    ag = ag_tmp
    mem = Memory()
    ag.handle_input("cd /no/such", None, mem)
    assert mem.turns[-1].exit_code == 1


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
