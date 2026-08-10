"""agentic loop 测试：只读白名单 + 双闸安全 + 循环行为。

网络（interpret）与命令执行一律 mock，不联网、不真跑命令。
白名单用 AISH_CONFIG_DIR + importlib.reload 隔离到临时目录。
"""

from __future__ import annotations

import importlib

import pytest

import aish.config as cfg_mod
import aish.cli as cli
from aish.memory import Memory


@pytest.fixture()
def cfg_tmp(monkeypatch, tmp_path):
    """把 config 指向临时目录并 reload，返回 (config 模块, cli 模块)。"""
    monkeypatch.setenv("AISH_CONFIG_DIR", str(tmp_path))
    importlib.reload(cfg_mod)
    importlib.reload(cli)   # cli 引用了 config 的白名单加载
    yield cfg_mod, cli


# ---- 只读白名单加载 ----

def test_whitelist_bootstrap_default(cfg_tmp, tmp_path):
    m, _ = cfg_tmp
    wl = m.load_readonly_whitelist()
    assert "ls" in wl and "git status" in wl
    assert "git" not in wl                      # 裸 git 不是只读
    assert (tmp_path / "readonly_commands.json").exists()   # 自举生成


def test_whitelist_user_override(cfg_tmp, tmp_path):
    m, _ = cfg_tmp
    (tmp_path / "readonly_commands.json").write_text('["ls", "mycmd"]')
    assert m.load_readonly_whitelist() == ["ls", "mycmd"]


def test_whitelist_corrupt_falls_back(cfg_tmp, tmp_path):
    m, _ = cfg_tmp
    (tmp_path / "readonly_commands.json").write_text("{损坏")
    wl = m.load_readonly_whitelist()
    assert wl == m._DEFAULT_READONLY


# ---- 双闸安全 _is_safe_look ----

def test_safe_look_allows_plain_readonly(cfg_tmp):
    _, c = cfg_tmp
    assert c._is_safe_look("ls -la") is True
    assert c._is_safe_look("git status") is True
    assert c._is_safe_look("pwd") is True


def test_safe_look_rejects_not_in_whitelist(cfg_tmp):
    _, c = cfg_tmp
    assert c._is_safe_look("python3 script.py") is False   # 不在白名单
    assert c._is_safe_look("git push") is False            # 裸 git 写操作
    assert c._is_safe_look("rm file") is False


def test_safe_look_word_boundary(cfg_tmp):
    _, c = cfg_tmp
    # "lsat" 不能误中 "ls"（词边界）
    assert c._is_safe_look("lsat foo") is False


def test_safe_look_rejects_dangerous_form(cfg_tmp):
    _, c = cfg_tmp
    # 首词在白名单，但被构造出危险形态 → 风险分级非 SAFE → 拒绝自动执行
    assert c._is_safe_look("find . -delete") is False
    assert c._is_safe_look("cat x > y") is False           # 重定向写入
    assert c._is_safe_look("ls `rm -rf ~`") is False       # 命令替换


# ---- agentic loop 行为 ----

class _FakeCfg:
    provider = "anthropic"


def _mk_interp(responses):
    """构造一个按队列依次返回 Interpretation 的 interpret stub。"""
    from aish.llm import Interpretation
    it = iter(responses)
    def stub(text, cfg, history=None):
        return next(it)
    return stub


def test_loop_look_then_answer(cfg_tmp, monkeypatch):
    """LOOK（安全）→ 自动执行 → 再 ANSWER，全程无需用户确认。"""
    _, c = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(c, "interpret", _mk_interp([
        Interpretation("look", "ls"),
        Interpretation("answer", "目录里有 aish 和 tests"),
    ]))
    monkeypatch.setattr(c, "run_captured", lambda cmd: (0, "aish\ntests"))
    # confirm 若被调到就失败（LOOK 不该要确认）
    monkeypatch.setattr(c, "confirm", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该确认")))

    mem = Memory()
    c.handle_input("这个目录里有什么", _FakeCfg(), mem)
    # 最后一轮是 answer
    assert mem.turns[-1].kind == "answer"


def test_loop_look_unsafe_degrades_to_confirm(cfg_tmp, monkeypatch):
    """LOOK 但不安全（find -delete）→ 降级为 CMD，必须用户确认。"""
    _, c = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(c, "interpret", _mk_interp([
        Interpretation("look", "find . -delete"),
        Interpretation("answer", "ok"),
    ]))
    asked = []
    monkeypatch.setattr(c, "confirm", lambda cmd, risk: asked.append(cmd) or False)  # 用户取消
    monkeypatch.setattr(c, "run_captured", lambda cmd: (0, ""))

    c.handle_input("清理一下", _FakeCfg(), Memory())
    assert asked == ["find . -delete"]   # 确实走了用户确认


def test_loop_stops_at_max_looks(cfg_tmp, monkeypatch):
    """AI 一直 LOOK 不停 → 到 MAX_LOOK_ROUNDS 后强制收尾，不死循环。"""
    _, c = cfg_tmp
    from aish.llm import Interpretation
    calls = {"n": 0}
    def interp(text, cfg, history=None):
        calls["n"] += 1
        # 前 N 次都 LOOK，最后一次（强制收尾）给 ANSWER
        if calls["n"] <= c.MAX_LOOK_ROUNDS:
            return Interpretation("look", "ls")
        return Interpretation("answer", "查了这么多，还是没有")
    monkeypatch.setattr(c, "interpret", interp)
    monkeypatch.setattr(c, "run_captured", lambda cmd: (0, "x"))

    c.handle_input("找个东西", _FakeCfg(), Memory())
    # interpret 调用次数 = MAX_LOOK_ROUNDS 次 LOOK + 1 次强制收尾
    assert calls["n"] == c.MAX_LOOK_ROUNDS + 1


# ---- 失败诊断的 ? 触发（含全角问号兼容）----

def _run_failed_and_answer(c, monkeypatch, answer):
    """跑一条失败命令，模拟用户在诊断提示里输入 answer，返回 _diagnose 收到的命令。"""
    diagnosed = []
    monkeypatch.setattr(c, "run_captured", lambda cmd: (1, "boom"))
    monkeypatch.setattr(c, "missing_command", lambda code, out: None)
    monkeypatch.setattr(c, "_ask", lambda prompt: answer)
    monkeypatch.setattr(c, "_diagnose", lambda cmd, out, cfg: diagnosed.append(cmd))
    c._execute_checked("false", _FakeCfg())
    return diagnosed


def test_diagnose_triggered_by_halfwidth_question(cfg_tmp, monkeypatch):
    """半角 ? 触发 AI 诊断。"""
    _, c = cfg_tmp
    assert _run_failed_and_answer(c, monkeypatch, "?") == ["false"]


def test_diagnose_triggered_by_fullwidth_question(cfg_tmp, monkeypatch):
    """全角 ？（中文输入法）也应触发诊断，而不是被当「其它键」静默跳过。"""
    _, c = cfg_tmp
    assert _run_failed_and_answer(c, monkeypatch, "？") == ["false"]


def test_diagnose_skipped_by_other_input(cfg_tmp, monkeypatch):
    """其它输入（回车/任意字符）不触发诊断。"""
    _, c = cfg_tmp
    assert _run_failed_and_answer(c, monkeypatch, "") == []
    assert _run_failed_and_answer(c, monkeypatch, "n") == []


# ---- 记忆指代：占位语带实体 + 安装引导进记忆 ----

def test_command_turn_response_carries_entity(cfg_tmp, monkeypatch):
    """COMMAND 分支的 ai_response 应含命令实体（非空占位），供「这个/刚才」指代。"""
    _, c = cfg_tmp
    monkeypatch.setattr(c, "run_captured", lambda cmd: (0, "ok"))
    mem = Memory()
    c.handle_input("/etc/hosts", _FakeCfg(), mem)
    assert mem.turns[0].ai_response == "执行了命令 `/etc/hosts`"


def test_offer_install_guidance_recorded_in_memory(cfg_tmp, monkeypatch):
    """安装引导的交互（建议/取消）应并入 turn.output，供模型看到闭环。"""
    _, c = cfg_tmp
    monkeypatch.setattr(c, "run_captured", lambda cmd: (127, "zsh: no such file: foo"))
    monkeypatch.setattr(c, "missing_command", lambda code, out: "foo")
    monkeypatch.setattr(c, "_offer_install",
                        lambda name, rerun: f"命令 `{name}` 未安装；用户取消了安装。")
    mem = Memory()
    c.handle_input("/etc/hosts", _FakeCfg(), mem)
    assert "[安装引导]" in mem.turns[0].output
    assert "取消" in mem.turns[0].output


def test_offer_install_success_guidance(cfg_tmp, monkeypatch):
    """安装成功的引导也应被记录。"""
    _, c = cfg_tmp
    monkeypatch.setattr(c, "install_command", lambda name: f"brew install {name}")
    monkeypatch.setattr(c, "detect_pkg_manager", lambda: {"name": "brew"})
    monkeypatch.setattr(c, "_ask", lambda prompt: "y")        # 用户同意安装
    monkeypatch.setattr(c, "run_command", lambda cmd: 0)      # 安装成功
    note = c._offer_install("foo", rerun="foo arg")
    assert "安装成功" in note


def test_not_installed_turn_enters_memory(cfg_tmp, monkeypatch):
    """未安装命令（NOT_INSTALLED）那轮也要进记忆，且引导结果对 AI 可见。

    回归：此前该分支只 _offer_install 就 return，不 memory.add——
    /status 前后记忆轮数不变，「这个是什么」追问丢失指代。
    """
    _, c = cfg_tmp
    monkeypatch.setattr(c, "classify", lambda t: __import__("aish.router", fromlist=["Route"]).Route.NOT_INSTALLED)
    monkeypatch.setattr(c, "_offer_install",
                        lambda name, rerun: f"命令 `{name}` 未安装；建议 `brew install {name}`，用户取消了安装。")
    mem = Memory()
    c.handle_input("status", _FakeCfg(), mem)
    assert len(mem) == 1                          # 轮数确实增加
    msgs = mem.to_messages()
    joined = "\n".join(m["content"] for m in msgs)
    assert "status" in joined                     # 命令实体可见
    assert "安装" in joined                       # 引导结果可见（供「这个/刚才」指代）


# ---- 未知 /xxx 拦截（不直通 shell、不进 LLM）----

def test_unknown_meta_not_executed(cfg_tmp, monkeypatch):
    """未知 /xxx：提示并 return，不触发 _execute_checked、不进 LLM。"""
    _, c = cfg_tmp
    executed, interpreted = [], []
    monkeypatch.setattr(c, "_execute_checked", lambda *a, **k: executed.append(a))
    monkeypatch.setattr(c, "interpret", lambda *a, **k: interpreted.append(a))
    c.handle_input("/foo bar", _FakeCfg(), Memory())
    assert executed == [] and interpreted == []


def test_real_absolute_path_not_blocked(cfg_tmp, monkeypatch):
    """真实绝对路径（/etc/hosts）不被未知 meta 拦截，正常走命令执行。"""
    _, c = cfg_tmp
    ran = []
    monkeypatch.setattr(c, "run_captured", lambda cmd: ran.append(cmd) or (0, ""))
    c.handle_input("/etc/hosts", _FakeCfg(), Memory())
    assert ran == ["/etc/hosts"]


# ---- /status 面板 ----

class _StatusCfg:
    provider = "anthropic"; base_url = "https://api.anthropic.com"; source = "env"
    def display(self): return "Anthropic (env)  ·  claude-haiku-4-5"


def test_cmd_status_output(cfg_tmp, capfd):
    """/status 输出含版本、后端、记忆、shell 集成字段。"""
    _, c = cfg_tmp
    c._cmd_status(_StatusCfg(), Memory())
    out = capfd.readouterr().out
    assert "aish 状态" in out
    assert "claude-haiku-4-5" in out
    assert "记忆" in out and "轮" in out
    assert "shell" in out


def test_cmd_status_command_only_mode(cfg_tmp, capfd):
    """仅命令模式（provider=none）标注自然语言未启用。"""
    _, c = cfg_tmp
    class NoneCfg:
        provider = "none"
    c._cmd_status(NoneCfg(), Memory())
    assert "仅命令模式" in capfd.readouterr().out


def test_memory_total_chars_public():
    """公开访问器 total_chars() 与内部 _total_chars() 一致。"""
    from aish.memory import Turn
    mem = Memory()
    mem.add(Turn(user_text="hi", ai_response="hello", kind="answer"))
    assert mem.total_chars() == mem._total_chars() == len("hi") + len("hello")


# ---- /config 子命令 ----

def _seed_two_backends(cfg_mod):
    from aish.config import BackendConfig
    cfg_mod.save_backend("deepseek", BackendConfig(
        "DeepSeek", "openai_compat", "sk-a", "https://api.deepseek.com",
        "deepseek-chat", "manual"), persist_key=True)
    cfg_mod.save_backend("claude", BackendConfig(
        "Anthropic", "anthropic", "sk-b", "https://api.anthropic.com",
        "claude-haiku-4-5", "manual"), persist_key=True, make_current=False)


def test_config_list_highlights_current(cfg_tmp, capfd):
    m, c = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    c._cmd_config(["list"], cur)
    out = capfd.readouterr().out
    assert "deepseek" in out and "claude" in out


def test_config_use_switches(cfg_tmp, capfd):
    m, c = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    new = c._cmd_config(["use", "claude"], cur)
    capfd.readouterr()
    assert new.name == "Anthropic"
    assert m.current_key() == "claude"


def test_config_use_nonexistent_keeps_current(cfg_tmp, capfd):
    m, c = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    new = c._cmd_config(["use", "nonexistent"], cur)
    assert "没有名为" in capfd.readouterr().out
    assert new is cur                      # 未切换
    assert m.current_key() == "deepseek"


def test_config_model_update_and_show(cfg_tmp, capfd):
    m, c = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    c._cmd_config(["model", "deepseek-reasoner"], cur)
    capfd.readouterr()
    assert cur.model == "deepseek-reasoner"
    c._cmd_config(["model"], cur)          # 无参：显示
    assert "deepseek-reasoner" in capfd.readouterr().out


def test_config_del_removes(cfg_tmp, capfd):
    m, c = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    c._cmd_config(["del", "claude"], cur)
    capfd.readouterr()
    assert "claude" not in m.list_backends()


def test_handle_input_known_meta_in_single_shot(cfg_tmp, capfd):
    """单条模式（handle_input 直调）下已知元命令 /status、/config list 也能用。"""
    m, c = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    c.handle_input("/status", cur, Memory())
    assert "aish 状态" in capfd.readouterr().out
    c.handle_input("/config list", cur, Memory())
    assert "deepseek" in capfd.readouterr().out


def test_handle_input_unknown_meta_blocked_in_single_shot(cfg_tmp, capfd, monkeypatch):
    """单条模式下未知 /foo 仍拦截，不进 LLM、不执行。"""
    m, c = cfg_tmp
    cur = m.load_saved()
    interpreted = []
    monkeypatch.setattr(c, "interpret", lambda *a, **k: interpreted.append(a))
    c.handle_input("/foo bar", cur, Memory())
    assert "未知命令" in capfd.readouterr().out
    assert interpreted == []

