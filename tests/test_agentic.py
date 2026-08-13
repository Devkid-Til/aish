"""agentic loop 测试：只读白名单 + 双闸安全 + 循环行为。

网络（interpret）与命令执行一律 mock，不联网、不真跑命令。
白名单用 AISH_CONFIG_DIR + importlib.reload 隔离到临时目录。
"""

from __future__ import annotations

import importlib

import pytest

import aish.config as cfg_mod
import aish.cli as cli
import aish.agent as agent_mod
import aish.meta as meta_mod
from aish.memory import Memory


@pytest.fixture()
def cfg_tmp(monkeypatch, tmp_path):
    """把 config 指向临时目录并 reload，返回 (config, agent, meta, cli) 四模块。

    拆分后 monkeypatch 的目标按归属指向：agentic loop/执行辅助 → agent_mod；
    元命令 handler → meta_mod；存储 → cfg_mod。
    """
    monkeypatch.setenv("AISH_CONFIG_DIR", str(tmp_path))
    importlib.reload(cfg_mod)
    importlib.reload(meta_mod)   # meta 引用 config 的白名单/存储
    importlib.reload(agent_mod)  # agent 引用 meta/config
    importlib.reload(cli)        # cli 再导出 agent/meta
    yield cfg_mod, agent_mod, meta_mod, cli


# ---- 只读白名单加载 ----

def test_whitelist_bootstrap_default(cfg_tmp, tmp_path):
    m, _, _, _ = cfg_tmp
    wl = m.load_readonly_whitelist()
    assert "ls" in wl and "git status" in wl
    assert "git" not in wl                      # 裸 git 不是只读
    assert (tmp_path / "readonly_commands.json").exists()   # 自举生成


def test_whitelist_user_override(cfg_tmp, tmp_path):
    m, _, _, _ = cfg_tmp
    (tmp_path / "readonly_commands.json").write_text('["ls", "mycmd"]')
    assert m.load_readonly_whitelist() == ["ls", "mycmd"]


def test_whitelist_corrupt_falls_back(cfg_tmp, tmp_path):
    m, _, _, _ = cfg_tmp
    (tmp_path / "readonly_commands.json").write_text("{损坏")
    wl = m.load_readonly_whitelist()
    assert wl == m._DEFAULT_READONLY


# ---- 双闸安全 _is_safe_look ----

def test_safe_look_allows_plain_readonly(cfg_tmp):
    _, ag, _, _ = cfg_tmp
    assert ag._is_safe_look("ls -la") is True
    assert ag._is_safe_look("git status") is True
    assert ag._is_safe_look("pwd") is True


def test_safe_look_rejects_not_in_whitelist(cfg_tmp):
    _, ag, _, _ = cfg_tmp
    assert ag._is_safe_look("python3 script.py") is False   # 不在白名单
    assert ag._is_safe_look("git push") is False            # 裸 git 写操作
    assert ag._is_safe_look("rm file") is False


def test_safe_look_word_boundary(cfg_tmp):
    _, ag, _, _ = cfg_tmp
    # "lsat" 不能误中 "ls"（词边界）
    assert ag._is_safe_look("lsat foo") is False


def test_safe_look_rejects_dangerous_form(cfg_tmp):
    _, ag, _, _ = cfg_tmp
    # 首词在白名单，但被构造出危险形态 → 风险分级非 SAFE → 拒绝自动执行
    assert ag._is_safe_look("find . -delete") is False
    assert ag._is_safe_look("cat x > y") is False           # 重定向写入
    assert ag._is_safe_look("ls `rm -rf ~`") is False       # 命令替换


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
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(ag, "interpret", _mk_interp([
        Interpretation("look", "ls"),
        Interpretation("answer", "目录里有 aish 和 tests"),
    ]))
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "aish\ntests"))
    # confirm 若被调到就失败（LOOK 不该要确认）
    monkeypatch.setattr(ag, "confirm", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该确认")))

    mem = Memory()
    ag.handle_input("这个目录里有什么", _FakeCfg(), mem)
    # 最后一轮是 answer
    assert mem.turns[-1].kind == "answer"


def test_loop_ask_then_command(cfg_tmp, monkeypatch):
    """ASK（意图模糊）→ 问用户 → 用户答 → AI 据澄清给 CMD。

    回归（「我想 scp 那个文件」空转）：此前 AI 缺关键参数只能反复 LOOK 猜，
    撞硬刹车。现在应 ASK 澄清，用户答后一次给对命令。
    """
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    captured_histories = []
    def interp_stub(text, cfg, history=None):
        captured_histories.append([m["content"] for m in (history or [])])
        # 第二轮（history 已带用户澄清）→ CMD；否则 → ASK
        if any("我的回答" in c for c in captured_histories[-1]):
            return Interpretation("command", "scp test.a jiaqi@10.211.55.32:~/")
        return Interpretation("ask", "要 scp 哪个文件？目标主机是哪台？")
    monkeypatch.setattr(ag, "interpret", interp_stub)
    monkeypatch.setattr(ag, "_ask", lambda prompt: "就 test.a，到 10.211.55.32")
    monkeypatch.setattr(ag, "confirm", lambda *a, **k: True)         # 用户同意执行
    executed = []
    monkeypatch.setattr(ag, "_execute_checked",
                        lambda cmd, cfg=None, display=None, memory=None: executed.append(cmd) or (0, "ok"))
    ag.handle_input("我想 scp 那个文件", _FakeCfg(), Memory())
    # 澄清链路：ASK 后第二轮的 history 带了用户的回答
    assert any("我的回答" in c and "test.a" in c for c in captured_histories[-1])
    # 据澄清给出了正确命令并被执行
    assert executed == ["scp test.a jiaqi@10.211.55.32:~/"]


def test_loop_ask_user_aborts(cfg_tmp, monkeypatch):
    """ASK 时用户中断（_ask 返回 None）→ 取消本轮，不强行继续 loop。"""
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    calls = []
    def interp_stub(text, cfg, history=None):
        calls.append(1)
        return Interpretation("ask", "要哪个？")
    monkeypatch.setattr(ag, "interpret", interp_stub)
    monkeypatch.setattr(ag, "_ask", lambda prompt: None)             # 用户 Ctrl+C
    ag.handle_input("模糊请求", _FakeCfg(), Memory())
    assert len(calls) == 1                          # 只问了一轮即中断，没继续


def test_loop_look_unsafe_degrades_to_confirm(cfg_tmp, monkeypatch):
    """LOOK 但不安全（find -delete）→ 降级为 CMD，必须用户确认。"""
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(ag, "interpret", _mk_interp([
        Interpretation("look", "find . -delete"),
        Interpretation("answer", "ok"),
    ]))
    asked = []
    monkeypatch.setattr(ag, "confirm", lambda cmd, risk: asked.append(cmd) or False)  # 用户取消
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, ""))

    ag.handle_input("清理一下", _FakeCfg(), Memory())
    assert asked == ["find . -delete"]   # 确实走了用户确认


def test_loop_stops_at_max_looks(cfg_tmp, monkeypatch):
    """AI 一直 LOOK 不停 → 到 MAX_LOOK_ROUNDS 后强制收尾，不死循环。"""
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    calls = {"n": 0}
    def interp(text, cfg, history=None):
        calls["n"] += 1
        # 前 N 次都 LOOK，最后一次（强制收尾）给 ANSWER
        if calls["n"] <= ag.MAX_LOOK_ROUNDS:
            return Interpretation("look", "ls")
        return Interpretation("answer", "查了这么多，还是没有")
    monkeypatch.setattr(ag, "interpret", interp)
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "x"))

    ag.handle_input("找个东西", _FakeCfg(), Memory())
    # interpret 调用次数 = MAX_LOOK_ROUNDS 次 LOOK + 1 次强制收尾
    assert calls["n"] == ag.MAX_LOOK_ROUNDS + 1


# ---- 跨轮 LOOK 可见性：纯探查轮的结果必须落记忆，否则下一轮指代断裂 ----

def test_look_results_persist_across_turns(cfg_tmp, monkeypatch):
    """轮1 LOOK pwd 后 ANSWER 反问 → pwd 结果应进 memory，下一轮 history 能看到。

    回归：此前 LOOK 结果只进当轮临时 history、不落 memory。轮2 重建 history 时
    查无 pwd 结果，AI 把自己刚查过的路径忘光、重复反问「哪个仓库」。
    """
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(ag, "interpret", _mk_interp([
        Interpretation("look", "pwd"),
        Interpretation("answer", "请问要备份哪个仓库？"),
    ]))
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "/Users/x/proj/aish"))
    monkeypatch.setattr(ag, "confirm", lambda *a, **k: True)

    mem = Memory()
    ag.handle_input("帮我备份当前的项目", _FakeCfg(), mem)

    # 轮1 那轮应带 looks（pwd 结果）
    assert mem.turns[-1].looks, "纯探查轮的 LOOK 结果没落记忆"
    joined = "\n".join(m["content"] for m in mem.to_messages())
    assert "pwd" in joined and "/Users/x/proj/aish" in joined


def test_look_summary_capped(cfg_tmp, monkeypatch):
    """超大 LOOK 输出落记忆时按上限截断，防记忆/账单膨胀。"""
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    big = "x" * 5000
    monkeypatch.setattr(ag, "interpret", _mk_interp([
        Interpretation("look", "ls"),
        Interpretation("answer", "看完了"),
    ]))
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, big))

    mem = Memory()
    ag.handle_input("看看", _FakeCfg(), mem)
    looks = mem.turns[-1].looks
    assert looks and len(looks[0]) <= ag._LOOK_SUMMARY_MAX + 40  # 前缀 + 截断上限


def test_command_turn_carries_prior_looks(cfg_tmp, monkeypatch):
    """先 LOOK 再 CMD 的一轮：执行轮的记忆里也应带此前的探查结果（完整因果）。"""
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(ag, "interpret", _mk_interp([
        Interpretation("look", "pwd"),
        Interpretation("command", "tar czf /tmp/bak.tgz ."),
        Interpretation("answer", "备份完成"),   # CMD 执行后 loop 会再调一次收尾
    ]))
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "/Users/x/proj"))
    monkeypatch.setattr(ag, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(ag, "missing_command", lambda code, out: None)

    mem = Memory()
    ag.handle_input("备份这个目录", _FakeCfg(), mem)
    cmd_turn = [t for t in mem.turns if t.kind == "command"][-1]
    assert cmd_turn.looks and "pwd" in cmd_turn.looks[0]



# ---- 失败诊断的 ? 触发（含全角问号兼容）----

def _run_failed_and_answer(ag, monkeypatch, answer):
    """跑一条失败命令，模拟用户在诊断提示里输入 answer，返回 _diagnose 收到的命令。"""
    diagnosed = []
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (1, "boom"))
    monkeypatch.setattr(ag, "missing_command", lambda code, out: None)
    monkeypatch.setattr(ag, "_ask", lambda prompt: answer)
    monkeypatch.setattr(ag, "_diagnose", lambda cmd, out, cfg, memory=None: diagnosed.append(cmd))
    ag._execute_checked("false", _FakeCfg())
    return diagnosed


def test_diagnose_triggered_by_halfwidth_question(cfg_tmp, monkeypatch):
    """半角 ? 触发 AI 诊断。"""
    _, ag, _, _ = cfg_tmp
    assert _run_failed_and_answer(ag, monkeypatch, "?") == ["false"]


def test_diagnose_triggered_by_fullwidth_question(cfg_tmp, monkeypatch):
    """全角 ？（中文输入法）也应触发诊断，而不是被当「其它键」静默跳过。"""
    _, ag, _, _ = cfg_tmp
    assert _run_failed_and_answer(ag, monkeypatch, "？") == ["false"]


def test_diagnose_skipped_by_other_input(cfg_tmp, monkeypatch):
    """其它输入（回车/任意字符）不触发诊断。"""
    _, ag, _, _ = cfg_tmp
    assert _run_failed_and_answer(ag, monkeypatch, "") == []
    assert _run_failed_and_answer(ag, monkeypatch, "n") == []


# ---- 裸 ? 一律解读上一条命令 ----

def test_bare_question_explains_last_command(cfg_tmp, monkeypatch):
    """裸 ? 路由到解读上一条命令，不进 agentic loop、不自由指代。"""
    _, ag, _, _ = cfg_tmp
    # 先执行一条命令（登记 last_command）
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "total 96"))
    ag.handle_input("/etc/hosts", _FakeCfg(), Memory())
    # 再敲 ?：应调 explain_command 解读那条命令
    explained = []
    import aish.llm as llm_mod
    monkeypatch.setattr(llm_mod, "explain_command",
                        lambda cmd, code, out, cfg: explained.append((cmd, code)) or "这是 hosts 文件")
    interpreted = []
    monkeypatch.setattr(ag, "interpret", lambda *a, **k: interpreted.append(a))
    ag.handle_input("?", _FakeCfg(), Memory())
    assert explained == [("/etc/hosts", 0)]          # 解读的是上一条命令
    assert interpreted == []                            # 没进 agentic loop


def test_bare_question_fullwidth(cfg_tmp, monkeypatch):
    """全角 ？ 同样路由到解读上一条。"""
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (1, "boom"))
    ag.handle_input("/etc/hosts", _FakeCfg(), Memory())
    explained = []
    import aish.llm as llm_mod
    monkeypatch.setattr(llm_mod, "explain_command",
                        lambda cmd, code, out, cfg: explained.append(code) or "失败原因…")
    ag.handle_input("？", _FakeCfg(), Memory())
    assert explained == [1]                              # 带上真实退出码


def test_bare_question_no_prior_command_falls_to_ai(cfg_tmp, monkeypatch):
    """中间态：没有任何上一条命令时，裸 ? 回退给 AI 自由发挥（进 agentic loop）。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod.record_last_command(None, None, None)      # 清空：没有上一条命令
    from aish.llm import Interpretation
    seen = []
    monkeypatch.setattr(ag, "interpret",
                        lambda text, cfg, history=None: seen.append(text) or Interpretation("answer", "自由解读"))
    ag.handle_input("?", _FakeCfg(), Memory())
    assert seen == ["?"]          # ? 被交给 AI 自由发挥，而非提示「没有可解读的命令」


def test_bare_question_records_answer_turn(cfg_tmp, monkeypatch):
    """? 解读结果落记忆（answer 轮），供后续指代。"""
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "x"))
    ag.handle_input("/etc/hosts", _FakeCfg(), Memory())
    import aish.llm as llm_mod
    monkeypatch.setattr(llm_mod, "explain_command", lambda *a, **k: "它是主机名映射表")
    mem = Memory()
    ag.handle_input("?", _FakeCfg(), mem)
    assert mem.turns[-1].kind == "answer"
    assert "主机名映射表" in mem.turns[-1].ai_response


def test_command_turn_response_carries_entity(cfg_tmp, monkeypatch):
    """COMMAND 分支的 ai_response 应含命令实体（供「这个/刚才」指代），
    且明确标记为用户直通（不冒充 AI 的第一人称回应，避免污染后续指代）。"""
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "ok"))
    mem = Memory()
    ag.handle_input("/etc/hosts", _FakeCfg(), mem)
    assert "/etc/hosts" in mem.turns[0].ai_response
    assert "用户直接执行" in mem.turns[0].ai_response


def test_offer_install_guidance_recorded_in_memory(cfg_tmp, monkeypatch):
    """安装引导的交互（建议/取消）应并入 turn.output，供模型看到闭环。"""
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (127, "zsh: no such file: foo"))
    monkeypatch.setattr(ag, "missing_command", lambda code, out: "foo")
    monkeypatch.setattr(ag, "_offer_install",
                        lambda name, rerun, **kw: f"命令 `{name}` 未安装；用户取消了安装。")
    mem = Memory()
    ag.handle_input("/etc/hosts", _FakeCfg(), mem)
    assert "[安装引导]" in mem.turns[0].output
    assert "取消" in mem.turns[0].output


def test_offer_install_success_guidance(cfg_tmp, monkeypatch):
    """安装成功的引导也应被记录。"""
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "install_command", lambda name: f"brew install {name}")
    monkeypatch.setattr(ag, "detect_pkg_manager", lambda: {"name": "brew"})
    monkeypatch.setattr(ag, "_ask", lambda prompt: "y")        # 用户同意安装
    monkeypatch.setattr(ag, "run_command", lambda cmd: 0)      # 安装成功
    # 新逻辑装完会 rehash + resolve_in_shell（起常驻 pty）——mock 成「原词现在能跑」，
    # 走「重跑成功」分支，不真起 shell。
    monkeypatch.setattr("aish.shell_backend.rehash_shell", lambda: None)
    monkeypatch.setattr("aish.shell_backend.resolve_in_shell", lambda w: "command")
    monkeypatch.setattr(ag, "_execute_checked",
                        lambda cmd, cfg=None, display=None, memory=None: (0, "ok"))
    note = ag._offer_install("foo", rerun="foo arg")
    assert "安装成功" in note


def test_offer_install_pkgname_differs_from_command(cfg_tmp, monkeypatch):
    """包名≠命令名（装 miniconda 得 conda）：装完不瞎跑原词，如实告知真实命令名。

    回归：此前装完无脑 run_command(原词)，miniconda 必然 command not found。
    """
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "install_command", lambda name: f"brew install {name}")
    monkeypatch.setattr(ag, "detect_pkg_manager", lambda: {"name": "brew"})
    monkeypatch.setattr(ag, "_ask", lambda prompt: "y")
    monkeypatch.setattr(ag, "run_command", lambda cmd: 0)      # 安装成功
    # 装完 rehash 后，原词 miniconda 仍解析不到（none）→ 不瞎跑；
    # package_provided_command 推出真实命令名 conda。
    monkeypatch.setattr("aish.shell_backend.rehash_shell", lambda: None)
    monkeypatch.setattr("aish.shell_backend.resolve_in_shell", lambda w: "none")
    monkeypatch.setattr("aish.executor.package_provided_command", lambda p: "conda")
    # 绝不能调 _execute_checked 去重跑一个不存在的词
    def _no_rerun(*a, **k):
        raise AssertionError("不应重跑一个解析不到的原词")
    monkeypatch.setattr(ag, "_execute_checked", _no_rerun)
    note = ag._offer_install("miniconda", rerun="miniconda")
    assert "安装成功" in note
    assert "conda" in note                       # 告知了真实命令名
    assert "不是" in note and "命令" in note      # 说明包名≠命令名


def test_not_installed_turn_enters_memory(cfg_tmp, monkeypatch):
    """未安装命令（NOT_INSTALLED）那轮也要进记忆，且引导结果对 AI 可见。

    回归：此前该分支只 _offer_install 就 return，不 memory.add——
    /status 前后记忆轮数不变，「这个是什么」追问丢失指代。
    """
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "classify", lambda t: __import__("aish.router", fromlist=["Route"]).Route.NOT_INSTALLED)
    monkeypatch.setattr(ag, "_offer_install",
                        lambda name, rerun, **kw: f"命令 `{name}` 未安装；建议 `brew install {name}`，用户取消了安装。")
    mem = Memory()
    ag.handle_input("status", _FakeCfg(), mem)
    assert len(mem) == 1                          # 轮数确实增加
    msgs = mem.to_messages()
    joined = "\n".join(m["content"] for m in msgs)
    assert "status" in joined                     # 命令实体可见
    assert "安装" in joined                       # 引导结果可见（供「这个/刚才」指代）


# ---- 已装包名≠命令名（miniconda）：NOT_INSTALLED 前置拦截 → 转 LLM，不再安装 ----

def test_installed_pkg_routes_to_llm_not_install(cfg_tmp, monkeypatch):
    """包已装但包名≠命令名（miniconda→conda）：不 offer_install，转 LLM 解释真实命令名。

    回归（第三形态）：miniconda 已装（cask，命令是 conda），which 查不到、L1 resolve 查无，
    路由误判 NOT_INSTALLED。若直接 _offer_install 会让用户「重装一个已装的包」。
    前置 is_pkg_installed 拦截：转 explain_installed_package，绝不走安装。
    """
    _, ag, _, _ = cfg_tmp
    Route = __import__("aish.router", fromlist=["Route"]).Route
    monkeypatch.setattr(ag, "classify", lambda t: Route.NOT_INSTALLED)
    monkeypatch.setattr("aish.executor.is_pkg_installed", lambda pkg, timeout=8: True)
    monkeypatch.setattr("aish.executor.package_provided_command", lambda p: "conda")
    monkeypatch.setattr(ag, "detect_pkg_manager", lambda: {"name": "brew"})
    # 绝不能走安装引导
    monkeypatch.setattr(ag, "_offer_install",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("已装包不应走安装引导")))
    explained = {}
    def _fake_explain(pkg, real, pm, cfg):
        explained["args"] = (pkg, real, pm)
        return "已装好，用 conda。"
    monkeypatch.setattr("aish.llm.explain_installed_package", _fake_explain)
    mem = Memory()
    ag.handle_input("miniconda", _FakeCfg(), mem)
    assert explained["args"] == ("miniconda", "conda", "brew")   # 把包名/真实命令/管理器都给了 AI
    assert len(mem) == 1                                          # 这轮落记忆了
    assert "conda" in "\n".join(m["content"] for m in mem.to_messages())


def test_installed_pkg_command_only_mode_no_install(cfg_tmp, monkeypatch, capsys):
    """仅命令模式（provider=none）：没 AI 也如实告知真实命令名，不走安装。"""
    _, ag, _, _ = cfg_tmp
    Route = __import__("aish.router", fromlist=["Route"]).Route

    class _NoneCfg:
        provider = "none"
    monkeypatch.setattr(ag, "classify", lambda t: Route.NOT_INSTALLED)
    monkeypatch.setattr("aish.executor.is_pkg_installed", lambda pkg, timeout=8: True)
    monkeypatch.setattr("aish.executor.package_provided_command", lambda p: "conda")
    monkeypatch.setattr(ag, "detect_pkg_manager", lambda: {"name": "brew"})
    monkeypatch.setattr(ag, "_offer_install",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("已装包不应走安装引导")))
    ag.handle_input("miniconda", _NoneCfg(), Memory())
    out = capsys.readouterr().out
    assert "已" in out and "安装" in out      # 说了「已安装」
    assert "conda" in out                       # 告知真实命令名


def test_not_installed_still_offers_install_when_pkg_absent(cfg_tmp, monkeypatch):
    """包确实没装（is_pkg_installed False）→ 正常走 _offer_install（不被新闸误拦）。"""
    _, ag, _, _ = cfg_tmp
    Route = __import__("aish.router", fromlist=["Route"]).Route
    monkeypatch.setattr(ag, "classify", lambda t: Route.NOT_INSTALLED)
    monkeypatch.setattr("aish.executor.is_pkg_installed", lambda pkg, timeout=8: False)
    offered = {}
    monkeypatch.setattr(ag, "_offer_install",
                        lambda name, rerun, **kw: offered.setdefault("name", name) or f"建议安装 {name}")
    ag.handle_input("somenewtool", _FakeCfg(), Memory())
    assert offered["name"] == "somenewtool"      # 走了正常安装引导


def test_undefined_installed_pkg_also_explains_not_warns(cfg_tmp, monkeypatch):
    """UNDEFINED 分支也要识别「包已装」：真机 miniconda 就落在 UNDEFINED（闸2 让
    is_installable=False）。若仍按「未定义/查不到」告知，对一个装好的包是说错话。
    这里应转 _explain_installed_pkg（→ LLM），不打「未定义」警告、不安装。
    """
    _, ag, _, _ = cfg_tmp
    Route = __import__("aish.router", fromlist=["Route"]).Route
    monkeypatch.setattr(ag, "classify", lambda t: Route.UNDEFINED)
    monkeypatch.setattr("aish.executor.is_pkg_installed", lambda pkg, timeout=8: True)
    monkeypatch.setattr("aish.executor.package_provided_command", lambda p: "conda")
    monkeypatch.setattr(ag, "detect_pkg_manager", lambda: {"name": "brew"})
    explained = {}
    def _fake(pkg, real, pm, cfg):
        explained["args"] = (pkg, real, pm)
        return "已装好，用 conda。"
    monkeypatch.setattr("aish.llm.explain_installed_package", _fake)
    ag.handle_input("miniconda", _FakeCfg(), Memory())
    assert explained["args"] == ("miniconda", "conda", "brew")


# ---- 未知 /xxx 拦截（不直通 shell、不进 LLM）----

def test_unknown_meta_not_executed(cfg_tmp, monkeypatch):
    """未知 /xxx：提示并 return，不触发 _execute_checked、不进 LLM。"""
    _, ag, _, _ = cfg_tmp
    executed, interpreted = [], []
    monkeypatch.setattr(ag, "_execute_checked", lambda *a, **k: executed.append(a))
    monkeypatch.setattr(ag, "interpret", lambda *a, **k: interpreted.append(a))
    ag.handle_input("/foo bar", _FakeCfg(), Memory())
    assert executed == [] and interpreted == []


def test_real_absolute_path_not_blocked(cfg_tmp, monkeypatch):
    """真实绝对路径（/etc/hosts）不被未知 meta 拦截，正常走命令执行。"""
    _, ag, _, _ = cfg_tmp
    ran = []
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: ran.append(cmd) or (0, ""))
    ag.handle_input("/etc/hosts", _FakeCfg(), Memory())
    assert ran == ["/etc/hosts"]


# ---- /status 面板 ----

class _StatusCfg:
    provider = "anthropic"; base_url = "https://api.anthropic.com"; source = "env"
    def display(self): return "Anthropic (env)  ·  claude-haiku-4-5"


def test_cmd_status_output(cfg_tmp, capfd):
    """/status 输出含版本、后端、记忆字段。"""
    _, _, mt, _ = cfg_tmp
    mt._cmd_status(_StatusCfg(), Memory())
    out = capfd.readouterr().out
    assert "aish 状态" in out
    assert "claude-haiku-4-5" in out
    assert "记忆" in out and "轮" in out


def test_cmd_status_command_only_mode(cfg_tmp, capfd):
    """仅命令模式（provider=none）标注自然语言未启用。"""
    _, _, mt, _ = cfg_tmp
    class NoneCfg:
        provider = "none"
    mt._cmd_status(NoneCfg(), Memory())
    assert "仅命令模式" in capfd.readouterr().out


def test_memory_total_chars_public():
    """公开访问器 total_chars() 与内部 _total_chars() 一致。"""
    from aish.memory import Turn
    mem = Memory()
    mem.add(Turn(user_text="hi", ai_response="hello", kind="answer"))
    assert mem.total_chars() == mem._total_chars() == len("hi") + len("hello")


def test_memory_messages_carry_time_dimension():
    """记忆摊平成 messages 时带时间维度：用户输入前标 [时刻]，执行结果带 执行于。

    让 AI 对「刚才/之前/那次」等时间指代有据可依（信息主体完整 + 时间维度）。
    """
    from aish.memory import Turn
    mem = Memory()
    # 一条带时间戳的回答轮
    t1 = Turn(user_text="看一下目录", ai_response="好的", kind="answer")
    t1.timestamp = "2026-08-13 10:00:00"
    mem.add(t1)
    # 一条命令轮（record_execution 自带时间戳）
    t2 = Turn(user_text="ls", ai_response="（用户直接执行了 `ls`，未经 AI）", kind="command")
    mem.record_execution(t2, "ls", 0, "file1\nfile2")
    mem.add(t2)
    joined = "\n".join(m["content"] for m in mem.to_messages())
    assert "[2026-08-13 10:00:00]" in joined     # 回答轮带时间
    assert "执行于" in joined                     # 执行轮带时间
    assert "file1" in joined                      # 信息主体完整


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
    m, _, mt, _ = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    mt._cmd_config(["list"], cur)
    out = capfd.readouterr().out
    assert "deepseek" in out and "claude" in out


def test_config_use_switches(cfg_tmp, capfd):
    m, _, mt, _ = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    new = mt._cmd_config(["use", "claude"], cur)
    capfd.readouterr()
    assert new.name == "Anthropic"
    assert m.current_key() == "claude"


def test_config_use_nonexistent_keeps_current(cfg_tmp, capfd):
    m, _, mt, _ = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    new = mt._cmd_config(["use", "nonexistent"], cur)
    assert "没有名为" in capfd.readouterr().out
    assert new is cur                      # 未切换
    assert m.current_key() == "deepseek"


def test_config_model_update_and_show(cfg_tmp, capfd):
    m, _, mt, _ = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    mt._cmd_config(["model", "deepseek-reasoner"], cur)
    capfd.readouterr()
    assert cur.model == "deepseek-reasoner"
    mt._cmd_config(["model"], cur)          # 无参：显示
    assert "deepseek-reasoner" in capfd.readouterr().out


def test_config_del_removes(cfg_tmp, capfd):
    m, _, mt, _ = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    mt._cmd_config(["del", "claude"], cur)
    capfd.readouterr()
    assert "claude" not in m.list_backends()


def test_handle_input_known_meta_in_single_shot(cfg_tmp, capfd):
    """单条模式（handle_input 直调）下已知元命令 /status、/config list 也能用。"""
    m, ag, _, _ = cfg_tmp
    _seed_two_backends(m)
    cur = m.load_saved()
    ag.handle_input("/status", cur, Memory())
    assert "aish 状态" in capfd.readouterr().out
    ag.handle_input("/config list", cur, Memory())
    assert "deepseek" in capfd.readouterr().out


def test_handle_input_unknown_meta_blocked_in_single_shot(cfg_tmp, capfd, monkeypatch):
    """单条模式下未知 /foo 仍拦截，不进 LLM、不执行。"""
    m, ag, _, _ = cfg_tmp
    cur = m.load_saved()
    interpreted = []
    monkeypatch.setattr(ag, "interpret", lambda *a, **k: interpreted.append(a))
    ag.handle_input("/foo bar", cur, Memory())
    assert "未知命令" in capfd.readouterr().out
    assert interpreted == []

