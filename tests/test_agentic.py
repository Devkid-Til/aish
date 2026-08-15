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


def test_loop_backend_failure_recorded_in_memory(cfg_tmp, monkeypatch, capsys):
    """interpret 抛 LLMError（后端请求失败）→ 打印错误，且**落记忆**。

    不落记忆的话模型不知道这轮后端挂了（记忆里既无 curl 也无失败），
    下一轮被追问「为什么执行 curl」时会矢口否认——真机发生过。
    """
    _, ag, _, _ = cfg_tmp
    from aish.llm import LLMError
    def boom(text, cfg, history=None):
        raise LLMError("AI 后端请求失败（aish 经 curl 调用 LLM API，非 shell 命令）: timeout")
    monkeypatch.setattr(ag, "interpret", boom)
    mem = Memory()
    ag.handle_input("可以", _FakeCfg(), mem)
    out = capsys.readouterr().out
    assert "AI 后端请求失败" in out                  # 用户看到的错误带归属说明
    assert len(mem.turns) == 1                        # 失败轮也进了记忆
    assert "未产生任何动作" in mem.turns[-1].ai_response


# ---- LLM 提案命令的形状校验（static-first：明显不是命令的不展示、不确认、不执行）----

def test_cmd_shape_rejected_and_retried(cfg_tmp, monkeypatch):
    """CMD 提案是 Markdown 标题（「SSH 基本用法：」）→ 打回重试，不 confirm、不执行。

    真机惨案：「ssh怎么用」被翻成 CMD「SSH 基本用法：」，用户回车即执行了垃圾命令。
    """
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(ag, "interpret", _mk_interp([
        Interpretation("command", "SSH 基本用法："),   # 垃圾提案（全角冒号）
        Interpretation("answer", "ssh 的用法是 ssh [用户@]主机 …"),
    ]))
    monkeypatch.setattr(ag, "confirm",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该走到确认")))
    monkeypatch.setattr(ag, "_execute_checked",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该执行")))
    mem = Memory()
    ag.handle_input("ssh怎么用", _FakeCfg(), mem)
    assert mem.turns[-1].kind == "answer"             # 打回后模型改答 ANSWER


def test_cmd_placeholder_rejected(cfg_tmp, monkeypatch):
    """CMD 提案含占位符模板（ssh user@host）→ 打回——模板执行注定失败。"""
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(ag, "interpret", _mk_interp([
        Interpretation("command", "ssh user@host"),
        Interpretation("answer", "把 host 换成真实主机名，例如 ssh root@192.168.1.1"),
    ]))
    monkeypatch.setattr(ag, "confirm",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该走到确认")))
    ag.handle_input("帮我连服务器", _FakeCfg(), Memory())


def test_cmd_shape_allows_chinese_args(cfg_tmp, monkeypatch):
    """形状校验不误伤合法形态：中文参数（mkdir 备份）应正常进确认流程。"""
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(ag, "interpret", _mk_interp([
        Interpretation("command", "mkdir 备份"),
        Interpretation("answer", "已创建「备份」目录"),
    ]))
    confirmed = []
    monkeypatch.setattr(ag, "confirm", lambda *a, **k: confirmed.append(a) or True)
    monkeypatch.setattr(ag, "_execute_checked",
                        lambda cmd, cfg=None, display=None, memory=None: (0, ""))
    ag.handle_input("建个叫备份的目录", _FakeCfg(), Memory())
    assert len(confirmed) == 1                        # 正常确认执行，没被打回


def test_diagnose_fix_sentence_not_executed(cfg_tmp, monkeypatch):
    """诊断的「修复命令」是自然语言句子 → 降级为文本展示，不 confirm、不执行。

    真机惨案：「无法给出确切修复命令——需要先看到实际错误（如 `Permission denied`…）」
    被当命令执行，反引号触发命令替换炸出一串 command not found。
    """
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (1, "some error"))
    monkeypatch.setattr(ag, "missing_command", lambda code, out: None)
    monkeypatch.setattr(ag, "_ask", lambda prompt: "?")          # 用户按 ? 诊断
    monkeypatch.setattr("aish.llm.diagnose_failure",
                        lambda *a, **k: "原因：输出未捕获\n修复：无法给出确切修复命令——需要先看到实际错误（如 `Permission denied`）")
    monkeypatch.setattr(ag, "confirm",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该走到确认")))
    ag.handle_input("/etc/hosts", _FakeCfg(), Memory())


def test_diagnose_uncaptured_output_annotated(cfg_tmp, monkeypatch):
    """交互命令（ssh）capture=False 的空输出 → 诊断输入带「未捕获」标注，不脑补无错误。"""
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (255, ""))
    monkeypatch.setattr(ag, "missing_command", lambda code, out: None)
    monkeypatch.setattr(ag, "_ask", lambda prompt: "?")
    monkeypatch.setattr("aish.executor.is_line_interactive_command", lambda c: True)
    monkeypatch.setattr("aish.executor.is_fullscreen_command", lambda c: False)
    seen = {}
    def fake_diag(cmd, out, cfg, **k):
        seen["out"] = out
        return "原因：x"
    monkeypatch.setattr("aish.llm.diagnose_failure", fake_diag)
    ag.handle_input("ssh foo", _FakeCfg(), Memory())
    assert "未被捕获" in seen["out"]


# ---- 统一刹车：诊断循环「失败后原样/叠加旗标重试」----

def test_cmd_fingerprint_ignores_flag_values(cfg_tmp):
    """指纹滤掉 KEY=VALUE 形旗标值：叠加 -o A=B 的变体与原命令同指纹（绕不过重复刹车）。"""
    _, ag, _, _ = cfg_tmp
    base = ag._cmd_fingerprint("ssh-copy-id jiaqi@h")
    variant = ag._cmd_fingerprint("ssh-copy-id -o StrictHostKeyChecking=no jiaqi@h")
    assert base == variant
    # 但目标不同仍是不同意图
    assert ag._cmd_fingerprint("ssh-copy-id a@h1") != ag._cmd_fingerprint("ssh-copy-id a@h2")


def test_fix_already_failed_matches_flag_variant(cfg_tmp, monkeypatch):
    """新尺度：逐字同串第一次就刹；换旗标的变体允许一次，失败 ≥2 次才刹。

    指纹对旗标是盲的——ssh-copy-id 叠 -o（幌子，该刹）与 fc -；→fc -l（旗标即
    修复点，不该刹）分不开，故给变体一次尝试机会，第二次同意图失败才刹。
    """
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    # 只失败 1 次：换旗标的变体放行（fc -； → fc -l 的情形不该被误刹）
    render_mod.record_last_command("fc -；", 1, "bad option")
    assert ag._fix_already_failed("fc -l") is None
    # 但逐字同串第一次就刹（一模一样再跑大概率同样的错）
    assert ag._fix_already_failed("fc -；") is not None
    # 同一意图失败 ≥2 次 → 变体也刹（ssh-copy-id 叠 -o 蒙混的情形）
    render_mod.record_last_command("ssh-copy-id jiaqi@h", 255, "denied")
    render_mod.record_last_command("ssh-copy-id -o PubkeyAuthentication=no jiaqi@h", 1, "denied")
    assert ag._fix_already_failed("ssh-copy-id -o StrictHostKeyChecking=no jiaqi@h") is not None
    # 成功过的命令不算「失败」
    render_mod.record_last_command("ls", 0, "ok")
    assert ag._fix_already_failed("ls -la") is None
    # 不同 head 不算
    assert ag._fix_already_failed("scp -i ~/.ssh/other jiaqi@h") is None
    render_mod._RECENT_CMDS.clear()


def test_diagnose_repeat_fix_deadend_not_executed(cfg_tmp, monkeypatch, capsys):
    """? 建议的 fix 撞已失败指纹，反思后仍给同方案 → 判死胡同，不执行。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    render_mod.record_last_command("ssh-copy-id jiaqi@h", 1, "Permission denied")
    monkeypatch.setattr("aish.llm.diagnose_failure",
                        lambda *a, **k: "原因：死锁\n修复：ssh-copy-id jiaqi@h")
    monkeypatch.setattr(ag, "render_markdown", lambda t: None)
    executed = []
    monkeypatch.setattr(ag, "_execute_checked", lambda *a, **k: executed.append(a))
    ag._diagnose("ssh jiaqi@h", "Permission denied (publickey)", _FakeCfg(), Memory())
    assert executed == []
    assert "此路似乎不通" in capsys.readouterr().out
    render_mod._RECENT_CMDS.clear()


def test_diagnose_repeat_retries_and_adopts_different_fix(cfg_tmp, monkeypatch):
    """同一意图已失败 ≥2 次，AI 又给同族变体 → 触发反思；反思给出不同方案 → 采纳。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    # 同一意图已失败 2 次（叠旗标也算同族）→ 下次同族建议会触发反思
    render_mod.record_last_command("ssh-copy-id jiaqi@h", 255, "denied")
    render_mod.record_last_command("ssh-copy-id -o PubkeyAuthentication=no jiaqi@h", 1, "denied")
    calls = {"n": 0}
    def fake_diag(cmd, out, cfg, history=None, extra_fact=""):
        calls["n"] += 1
        if calls["n"] == 1:
            return "原因：x\n修复：ssh-copy-id -o StrictHostKeyChecking=no jiaqi@h"  # 撞已失败族
        return "原因：改带外\n修复：cat ~/.ssh/id_rsa.pub"   # 反思后：不同方案
    monkeypatch.setattr("aish.llm.diagnose_failure", fake_diag)
    monkeypatch.setattr(ag, "render_markdown", lambda t: None)
    confirmed = []
    monkeypatch.setattr(ag, "confirm", lambda c, r: confirmed.append(c) or False)
    ag._diagnose("ssh jiaqi@h", "denied", _FakeCfg(), Memory())
    assert calls["n"] == 2                            # 确实做了一次反思重诊断
    assert confirmed == ["cat ~/.ssh/id_rsa.pub"]     # 采纳的是新方案
    render_mod._RECENT_CMDS.clear()


def test_diagnose_single_failure_variant_allowed(cfg_tmp, monkeypatch):
    """只失败 1 次时，换旗标的变体直接放行（fc -； → fc -l 不该被误刹）——走正常确认。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    render_mod.record_last_command("fc -；", 1, "bad option")   # 只 1 次失败
    monkeypatch.setattr("aish.llm.diagnose_failure",
                        lambda *a, **k: "原因：选项错\n修复：fc -l")
    monkeypatch.setattr(ag, "render_markdown", lambda t: None)
    confirmed = []
    monkeypatch.setattr(ag, "confirm", lambda c, r: confirmed.append(c) or False)
    ag._diagnose("fc -；", "bad option", _FakeCfg(), Memory())
    assert confirmed == ["fc -l"]                     # 正确修复被放行去确认，没触发反思
    render_mod._RECENT_CMDS.clear()


# ---- 降安全旗标：显式化「用安全换通畅」----

def test_security_lowering_note_detection(cfg_tmp):
    """识别各类降安全旗标；普通命令不误伤。"""
    _, ag, _, _ = cfg_tmp
    assert "主机身份核验" in ag._security_lowering_note("ssh -o StrictHostKeyChecking=no h")
    assert "TLS" in ag._security_lowering_note("curl -k https://x")
    assert "TLS" in ag._security_lowering_note("curl --insecure https://x")
    assert "权限" in ag._security_lowering_note("chmod 777 /tmp/x")
    assert "签名" in ag._security_lowering_note("apt --allow-unauthenticated install x")
    assert ag._security_lowering_note("ls -la") == ""
    assert ag._security_lowering_note("curl https://x") == ""


def test_diagnose_security_flag_requires_explicit_yes(cfg_tmp, monkeypatch, capsys):
    """fix 含降安全旗标 → 不走普通 confirm，升级逐字 yes；答非 yes 不执行。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    monkeypatch.setattr("aish.llm.diagnose_failure",
                        lambda *a, **k: "原因：证书\n修复：curl -k https://h")
    monkeypatch.setattr(ag, "render_markdown", lambda t: None)
    monkeypatch.setattr(ag, "confirm",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该走普通 confirm")))
    monkeypatch.setattr(ag, "_ask", lambda prompt: "n")
    executed = []
    monkeypatch.setattr(ag, "_execute_checked", lambda *a, **k: executed.append(a))
    ag._diagnose("curl https://h", "cert error", _FakeCfg(), Memory())
    assert executed == []
    assert "降安全旗标" in capsys.readouterr().out
    render_mod._RECENT_CMDS.clear()


def test_diagnose_security_flag_yes_executes(cfg_tmp, monkeypatch):
    """用户逐字确认 yes → 明知风险仍执行（尊重知情决策）。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    monkeypatch.setattr("aish.llm.diagnose_failure",
                        lambda *a, **k: "原因：证书\n修复：curl -k https://h")
    monkeypatch.setattr(ag, "render_markdown", lambda t: None)
    monkeypatch.setattr(ag, "_ask", lambda prompt: "yes")
    executed = []
    monkeypatch.setattr(ag, "_execute_checked", lambda c, *a, **k: executed.append(c))
    ag._diagnose("curl https://h", "cert error", _FakeCfg(), Memory())
    assert executed == ["curl -k https://h"]
    render_mod._RECENT_CMDS.clear()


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
    """AI 一直 LOOK 不停（每次换不同目标，绕开换皮空转闸）→ 到 MAX_LOOK_ROUNDS 后强制收尾。"""
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    calls = {"n": 0}
    def interp(text, cfg, history=None):
        calls["n"] += 1
        # 前 N 次都 LOOK（每次不同目标，避免触发指纹空转闸），最后一次（强制收尾）给 ANSWER
        if calls["n"] <= ag.MAX_LOOK_ROUNDS:
            return Interpretation("look", f"ls d{calls['n']}")
        return Interpretation("answer", "查了这么多，还是没有")
    monkeypatch.setattr(ag, "interpret", interp)
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "x"))

    ag.handle_input("找个东西", _FakeCfg(), Memory())
    # interpret 调用次数 = MAX_LOOK_ROUNDS 次 LOOK + 1 次强制收尾
    assert calls["n"] == ag.MAX_LOOK_ROUNDS + 1


def test_loop_look_spin_brakes_early(cfg_tmp, monkeypatch):
    """换皮空转闸：同一意图指纹（ls/ls -l/ls -la）成功后允许一次变体细化，再重复即强制收尾。

    指纹 = 可执行名 + 位置参数（忽略旗标），所以 `ls`✓→`ls -l`→`ls -la`
    在第 3 次提案时刹车，而不是等到 MAX_LOOK_ROUNDS。
    """
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    calls = {"n": 0}
    def interp(text, cfg, history=None):
        calls["n"] += 1
        if calls["n"] <= 3:
            return Interpretation("look", ["ls", "ls -l", "ls -la"][calls["n"] - 1])
        return Interpretation("answer", "就这些了")   # 第 4 次是空转收尾
    monkeypatch.setattr(ag, "interpret", interp)
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "x"))

    mem = Memory()
    ag.handle_input("看看这里有什么", _FakeCfg(), mem)
    # 2 次 LOOK 执行（ls、ls -l）+ 第 3 次提案（ls -la）触发空转收尾 = 4 次 interpret
    assert calls["n"] == 4
    assert mem.turns[-1].ai_response == "就这些了"   # 收尾正常落记忆（含 looked）


def test_settings_override_look_rounds(cfg_tmp, monkeypatch):
    """settings.json 覆盖刹车阈值：max_look_rounds=2 → 第 2 次 LOOK 后即强制收尾。"""
    import json as _json
    cfg_mod, ag, _, _ = cfg_tmp
    cfg_mod.SETTINGS_FILE.write_text(
        _json.dumps({"max_look_rounds": 2, "max_total_actions": 10}), encoding="utf-8")
    from aish.llm import Interpretation
    calls = {"n": 0}
    def interp(text, cfg, history=None):
        calls["n"] += 1
        return Interpretation("look", f"ls d{calls['n']}")
    monkeypatch.setattr(ag, "interpret", interp)
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "x"))

    ag.handle_input("找个东西", _FakeCfg(), Memory())
    assert calls["n"] == 4       # 2 次 LOOK + 第 3 次提案触发收尾 + 1 次收尾 interpret（阈值已被覆盖为 2）


def test_look_limit_wrapup_failure_still_recorded(cfg_tmp, monkeypatch):
    """探查到顶后的收尾 interpret 抛 LLMError → 已有探查成果（looked）与失败事实仍落记忆。

    不修的话：5 轮 LOOK 白跑，下一轮模型对「刚才查了些什么」查无此事，
    被追问时矢口否认（与主解释分支的 curl 抵赖案同构）。
    """
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation, LLMError
    calls = {"n": 0}
    def interp(text, cfg, history=None):
        calls["n"] += 1
        if calls["n"] <= ag.MAX_LOOK_ROUNDS + 1:
            return Interpretation("look", f"ls d{calls['n']}")
        raise LLMError("AI 后端请求失败: timeout")   # 收尾这次挂掉
    monkeypatch.setattr(ag, "interpret", interp)
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "x"))

    mem = Memory()
    ag.handle_input("找个东西", _FakeCfg(), mem)
    assert mem.turns, "收尾失败也必须落记忆"
    assert "AI 后端请求失败" in mem.turns[-1].ai_response
    assert mem.turns[-1].looks                      # 探查成果没丢


def test_brake_hits_logged(cfg_tmp, monkeypatch):
    """刹车命中写 brakes.jsonl：撞闸频率是调阈值的依据，必须可观测。"""
    import json as _json
    cfg_mod, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    calls = {"n": 0}
    def interp(text, cfg, history=None):
        calls["n"] += 1
        return Interpretation("look", f"ls d{calls['n']}")
    monkeypatch.setattr(ag, "interpret", interp)
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (0, "x"))

    ag.handle_input("找个东西", _FakeCfg(), Memory())
    lines = [l for l in cfg_mod.BRAKES_LOG.read_text(encoding="utf-8").splitlines() if l]
    assert any(_json.loads(l)["kind"] == "max_look_rounds" for l in lines)


# ---- CMD 分支：重复/换皮空转硬刹车（先于 confirm，顺序矛盾曾是真 bug）----

def test_cmd_repeat_brakes_before_confirm(cfg_tmp, monkeypatch):
    """已成功执行过的命令被原样再提 → 不问用户直接收尾。

    回归（顺序矛盾）：修前先 confirm 再刹车——WRITE/高危命令会让用户答完 yes
    又被告知「不再重复执行」，自相矛盾。
    """
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(ag, "interpret", _mk_interp([
        Interpretation("command", "touch a.txt"),   # 第一次：正常确认执行（成功）
        Interpretation("command", "touch a.txt"),   # 第二次：精确重复 → 刹车
    ]))
    monkeypatch.setattr(ag, "_execute_checked",
                        lambda cmd, cfg=None, display=None, memory=None: (0, ""))
    confirm_calls = []
    monkeypatch.setattr(ag, "confirm", lambda *a, **k: confirm_calls.append(a) or True)
    ag.handle_input("建个文件", _FakeCfg(), Memory())
    assert len(confirm_calls) == 1      # 第二次提案没再问用户


def test_cmd_variant_spin_brakes(cfg_tmp, monkeypatch):
    """CMD 换皮空转：ls✓ → ls -l（允许一次细化）→ ls -la（指纹相同且已两次 → 刹车）。"""
    _, ag, _, _ = cfg_tmp
    from aish.llm import Interpretation
    monkeypatch.setattr(ag, "interpret", _mk_interp([
        Interpretation("command", "ls"),
        Interpretation("command", "ls -l"),
        Interpretation("command", "ls -la"),
    ]))
    monkeypatch.setattr(ag, "_execute_checked",
                        lambda cmd, cfg=None, display=None, memory=None: (0, "x"))
    confirm_calls = []
    monkeypatch.setattr(ag, "confirm", lambda *a, **k: confirm_calls.append(a) or True)
    mem = Memory()
    ag.handle_input("看看", _FakeCfg(), mem)
    assert len(confirm_calls) == 2      # 第三次提案直接刹车，不再确认
    assert "换皮空转" in mem.turns[-1].ai_response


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


# ---- 自动诊断（退出码 ≥2 直接诊断，不等用户按 ?）----

def _run_failed_auto(ag, monkeypatch, code):
    """跑一条以 code 退出的失败命令（miss=None），返回 (_diagnose收到的命令, _ask是否被调)。"""
    diagnosed, asked = [], []
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: (code, "boom"))
    monkeypatch.setattr(ag, "missing_command", lambda c, o: None)
    monkeypatch.setattr(ag, "_ask", lambda prompt: asked.append(prompt) or "")
    monkeypatch.setattr(ag, "_diagnose", lambda cmd, out, cfg, memory=None: diagnosed.append(cmd))
    ag._execute_checked("somecmd", _FakeCfg())
    return diagnosed, asked


def test_auto_diagnose_on_error_code(cfg_tmp, monkeypatch):
    """退出码 ≥2（如 2/255）→ 直接自动诊断，不再等用户按 ?（_ask 不该被调）。"""
    _, ag, _, _ = cfg_tmp
    diagnosed, asked = _run_failed_auto(ag, monkeypatch, 255)
    assert diagnosed == ["somecmd"]
    assert asked == []                              # 关键：没有停下来等输入


def test_no_auto_diagnose_on_code_1(cfg_tmp, monkeypatch):
    """退出码 1（grep 没匹配/diff 有差异的语义）→ 不自动诊断，保留 ? 手动入口。"""
    _, ag, _, _ = cfg_tmp
    diagnosed, asked = _run_failed_auto(ag, monkeypatch, 1)
    assert diagnosed == []
    assert asked != []                              # 仍有手动 ? 提示


def test_auto_diagnose_off_via_settings(cfg_tmp, monkeypatch):
    """settings.json 关掉 auto_diagnose → 即使 ≥2 也回到手动 ? 入口。"""
    m, ag, _, _ = cfg_tmp
    m.SETTINGS_FILE.write_text('{"auto_diagnose": false}', encoding="utf-8")
    diagnosed, asked = _run_failed_auto(ag, monkeypatch, 2)
    assert diagnosed == []
    assert asked != []


# ---- 诊断看到级联失败的命令链 ----

def test_recent_chain_fact_lists_prior_commands(cfg_tmp, monkeypatch):
    """? 诊断携带最近命令链：cd 错目录→后续全炸 这类级联失败能被看到。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    render_mod.record_last_command("cd /不存在", 1, "no such file or directory")
    render_mod.record_last_command("ls", 2, "cannot open")
    fact = ag._recent_chain_fact("当前命令")
    assert "cd /不存在" in fact and "ls" in fact
    assert "退出码 1" in fact and "退出码 2" in fact
    assert "当前命令" not in fact                  # 不含当前这条
    render_mod._RECENT_CMDS.clear()


def test_recent_chain_fact_excludes_current_and_empty(cfg_tmp, monkeypatch):
    """当前命令被排除；没有更早命令时返回空串（不附加）。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    assert ag._recent_chain_fact("x") == ""        # 空 → 空串
    render_mod.record_last_command("ls", 0, "ok")
    assert ag._recent_chain_fact("ls") == ""       # 只有当前这条 → 也空串
    render_mod._RECENT_CMDS.clear()


def test_recent_commands_deque_bounded(cfg_tmp, monkeypatch):
    """recent_commands 只留最近 5 条（maxlen），旧的被挤掉。"""
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    for i in range(8):
        render_mod.record_last_command(f"cmd{i}", 0, "")
    recent = render_mod.recent_commands()
    assert len(recent) == 5
    assert recent[0]["command"] == "cmd3"          # 最旧的 cmd0-2 已挤出
    assert recent[-1]["command"] == "cmd7"
    render_mod._RECENT_CMDS.clear()


# ---- /copy：复制最近 AI 回答 / 最近命令输出 ----

def test_copy_last_answer(cfg_tmp, monkeypatch, capsys):
    """/copy 复制最近一次 AI 回答到剪贴板。"""
    _, _, meta, _ = cfg_tmp
    import aish.render as render_mod
    render_mod.record_last_answer("这是答案")
    copied = []
    monkeypatch.setattr(render_mod, "copy_to_clipboard", lambda t: copied.append(t) or True)
    handled, _ = meta._dispatch_meta("/copy", _FakeCfg())
    assert handled is True
    assert copied == ["这是答案"]


def test_copy_out_uses_last_command_output(cfg_tmp, monkeypatch, capsys):
    """/copy out 复制最近一次被执行命令的输出。"""
    _, _, meta, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    render_mod.record_last_command("ls", 0, "aish\ntests")
    copied = []
    monkeypatch.setattr(render_mod, "copy_to_clipboard", lambda t: copied.append(t) or True)
    handled, _ = meta._dispatch_meta("/copy out", _FakeCfg())
    assert handled is True
    assert copied == ["aish\ntests"]
    render_mod._RECENT_CMDS.clear()


def test_copy_nothing_to_copy(cfg_tmp, monkeypatch, capsys):
    """没有可复制内容时友好提示，不调用剪贴板。"""
    _, _, meta, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._LAST_ANSWER[0] = ""
    called = []
    monkeypatch.setattr(render_mod, "copy_to_clipboard", lambda t: called.append(t) or True)
    meta._dispatch_meta("/copy", _FakeCfg())
    assert called == []
    assert "还没有可复制" in capsys.readouterr().out


# ---- /history：查看命令历史 ----

def test_history_lists_commands(cfg_tmp, monkeypatch, capsys):
    """/history 列出命令历史（旧→新，编号）。"""
    _, _, meta, _ = cfg_tmp
    import aish.input as inp
    monkeypatch.setattr(inp, "history_strings", lambda: ["ls", "git status", "pwd"])
    handled, _ = meta._dispatch_meta("/history", _FakeCfg())
    assert handled is True
    out = capsys.readouterr().out
    assert "ls" in out and "git status" in out and "pwd" in out


def test_history_filter_by_keyword(cfg_tmp, monkeypatch, capsys):
    """/history <词> 只显示含该词的命令。"""
    _, _, meta, _ = cfg_tmp
    import aish.input as inp
    monkeypatch.setattr(inp, "history_strings", lambda: ["ls -la", "git status", "pwd"])
    meta._dispatch_meta("/history git", _FakeCfg())
    out = capsys.readouterr().out
    assert "git status" in out
    assert "ls -la" not in out and "pwd" not in out


def test_history_empty_prompt(cfg_tmp, monkeypatch, capsys):
    """无历史时 /history 友好提示，不炸。"""
    _, _, meta, _ = cfg_tmp
    import aish.input as inp
    monkeypatch.setattr(inp, "history_strings", lambda: [])
    meta._dispatch_meta("/history", _FakeCfg())
    assert "还没有命令历史" in capsys.readouterr().out


def test_render_markdown_records_answer(cfg_tmp, monkeypatch):
    """render_markdown（AI 回答的统一呈现口）会暂存回答供 /copy。"""
    import aish.render as render_mod
    render_mod._LAST_ANSWER[0] = ""
    monkeypatch.setattr(render_mod, "_is_tty", lambda: False)   # 走 print 分支
    render_mod.render_markdown("**加粗** 回答")
    assert render_mod.last_answer() == "**加粗** 回答"


# ---- 冷层归档：完整对话逐轮落本地 JSONL ----

def test_memory_archive_writes_full_turn(cfg_tmp, tmp_path):
    """Memory(archive_path=...) 在 add 时把整轮（含全量输出）追加进归档。"""
    import json
    from aish.memory import Turn
    archive = tmp_path / "h.jsonl"
    mem = Memory(archive_path=archive)
    t = Turn(user_text="看下磁盘", ai_response="df -h", kind="command")
    mem.record_execution(t, "df -h", 0, "完整输出" * 5000)   # 触发 offload
    mem.add(t)
    lines = archive.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["command"] == "df -h" and rec["exit_code"] == 0
    # 归档存的是全量 full_output，不是发给 LLM 的截断版
    assert len(rec["output"]) > 8000
    assert rec["user"] == "看下磁盘"


def test_memory_archive_before_shrink(cfg_tmp, tmp_path):
    """热窗口滚动淘汰的轮，在归档里仍有全量——归档先于收缩。"""
    import json
    from aish.memory import Turn
    archive = tmp_path / "h.jsonl"
    mem = Memory(max_turns=2, max_total_chars=10**9, archive_path=archive)
    for i in range(4):
        mem.add(Turn(user_text=f"问{i}", ai_response=f"答{i}", kind="answer"))
    assert len(mem.turns) == 2                     # 热窗口只留最近 2 轮
    lines = archive.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4                         # 归档里 4 轮全在


def test_build_memory_uses_settings_and_archive(cfg_tmp, tmp_path, monkeypatch):
    """cli._build_memory：阈值取自 settings.json，且挂上归档文件。"""
    m, _, _, cli_mod = cfg_tmp
    m.SETTINGS_FILE.write_text(
        '{"mem_max_turns": 7, "mem_max_total_chars": 999, "mem_max_output_chars": 111}',
        encoding="utf-8")
    mem = cli_mod._build_memory()
    assert mem.max_turns == 7
    assert mem.max_total_chars == 999
    assert mem.max_output_chars == 111
    assert mem.archive_path is not None
    assert str(mem.archive_path).startswith(str(m.HISTORY_DIR))


# ---- 重启续上下文：从上一份归档预热热窗口 ----

def test_warm_from_archive_restores_tail(cfg_tmp, tmp_path):
    """重启续上下文：上一份会话的尾巴进**摘要区**（梗概），不当全量最近轮。

    跨会话的轮本质是「早前」——若以全量紧邻当前输入，会诱导 AI 把旧话题当正在
    进行的事主动复述（nihao 惨案）。进摘要区则只剩梗概，指代余迹在、细节靠归档。
    """
    import json
    prev = tmp_path / "history-20260101-000000.jsonl"
    recs = [
        {"ts": "2026-01-01 00:00:01", "kind": "answer", "user": "你好", "ai": "你好！"},
        {"ts": "2026-01-01 00:00:02", "kind": "command", "user": "看磁盘",
         "ai": "df -h", "command": "df -h", "exit_code": 0, "output": "Filesystem…"},
    ]
    prev.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs),
                    encoding="utf-8")
    mem = Memory()                       # 新会话：空热窗口
    n = mem.warm_from_archive(prev)
    assert n == 2
    assert len(mem.turns) == 0           # 旧轮不进全量 turns
    assert len(mem.summaries) == 2       # 进摘要区
    assert any("df -h" in s for s in mem.summaries)
    # nihao 时模型只看到梗概，看不到可复述的全量细节
    msgs = mem.to_messages()
    assert len(msgs) == 1 and "早前摘要" in msgs[0]["content"]


def test_warm_from_archive_respects_budget_and_skips_corrupt(cfg_tmp, tmp_path):
    """预热只取尾巴（limit），坏行跳过。"""
    import json
    prev = tmp_path / "h.jsonl"
    lines = ['{"user": "坏行', '{not json']
    for i in range(10):
        lines.append(json.dumps({"kind": "answer", "user": f"问{i}", "ai": f"答{i}"},
                                ensure_ascii=False))
    prev.write_text("\n".join(lines), encoding="utf-8")
    mem = Memory(max_turns=3)
    n = mem.warm_from_archive(prev, limit=5)
    assert n == 5                        # 只取最近 5 条
    assert len(mem.summaries) == 5
    assert "问9" in mem.summaries[-1]    # 最新的在


def test_build_memory_warms_from_previous_session(cfg_tmp, tmp_path):
    """_build_memory：上一份非空归档的尾巴被预热进新会话（本轮新建的空归档被跳过）。"""
    import json
    m, _, _, cli_mod = cfg_tmp
    # 造一份「上一次会话」的归档（时间戳比 new_history_file 生成的早）
    old = m.HISTORY_DIR / "history-20000101-000000.jsonl"
    m.HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    old.write_text(json.dumps(
        {"kind": "answer", "user": "上次的问题", "ai": "上次的回答"},
        ensure_ascii=False) + "\n", encoding="utf-8")
    mem = cli_mod._build_memory()
    assert len(mem.turns) == 0                       # 旧轮进摘要区，不进全量 turns
    assert len(mem.summaries) == 1
    assert "上次的问题" in mem.summaries[0]


# ---- 诊断指引呈现：自然语言指引进框，不带「未执行」注脚 ----

def test_diagnose_prose_guidance_rendered_not_annotated(cfg_tmp, monkeypatch, capsys):
    """死锁时修复槽是自然语言指引 → 渲染进框，不打「未予执行」的机器注脚。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    monkeypatch.setattr("aish.llm.diagnose_failure",
                        lambda *a, **k: "原因：死锁\n修复：请通过带外途径添加公钥")
    rendered = []
    monkeypatch.setattr(ag, "render_markdown", lambda t: rendered.append(t))
    ag._diagnose("ssh h", "Permission denied (publickey)", _FakeCfg(), Memory())
    out = capsys.readouterr().out
    # 原因和指引都走了 markdown 渲染（进框）
    assert any("死锁" in r for r in rendered)
    assert any("带外途径" in r for r in rendered)
    assert "未予执行" not in out         # 不再有那句机器注脚
    render_mod._RECENT_CMDS.clear()


def test_diagnose_placeholder_keeps_hint(cfg_tmp, monkeypatch, capsys):
    """修复槽是占位符模板（user@host）→ 仍展示，但保留「换成真实值」的提醒。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    monkeypatch.setattr("aish.llm.diagnose_failure",
                        lambda *a, **k: "原因：x\n修复：scp file user@host:/tmp")
    monkeypatch.setattr(ag, "render_markdown", lambda t: None)
    ag._diagnose("scp f h", "err", _FakeCfg(), Memory())
    out = capsys.readouterr().out
    assert "占位符" in out               # 提醒还在
    render_mod._RECENT_CMDS.clear()


# ---- 形状校验：尾巴混中文口语短句 → 拦 ----

def test_shape_rejects_command_with_trailing_prose(cfg_tmp):
    """命令尾巴混入中文口语短句（我看看/试试）→ 判为解释而非命令，拦下不执行。"""
    _, ag, _, _ = cfg_tmp
    assert "口语" in ag._command_shape_issue("ssh-copy-id jiaqi@h 我看看 config")
    assert "口语" in ag._command_shape_issue("cat log 试试这个")
    assert "口语" in ag._command_shape_issue("ls 你可以加上 -la")


def test_shape_allows_chinese_noun_args(cfg_tmp):
    """合法中文参数仍放行：mkdir 备份 / grep 应该 file（中文名词/检索词不是口水话）。"""
    _, ag, _, _ = cfg_tmp
    assert ag._command_shape_issue("mkdir 备份") == ""
    assert ag._command_shape_issue("grep 应该 file") == ""   # 「应该」可作检索词，不收
    assert ag._command_shape_issue("touch 新建文件.txt") == ""


# ---- SSH 公钥拒绝：注入本机 key/config 事实 ----

def _mk_ssh_home(tmp_path, monkeypatch, with_config=True):
    """造一个带 key 和 config 的假 ~/.ssh，并把 HOME 指过去。"""
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "id_ed25519.pub").write_text("ssh-ed25519 AAAA", encoding="utf-8")
    (ssh / "cc_server_ed25519.pub").write_text("ssh-ed25519 BBBB", encoding="utf-8")
    if with_config:
        (ssh / "config").write_text(
            "Host cc-jiaqi\n"
            "  HostName 10.211.55.32\n"
            "  User jiaqi\n"
            "  IdentityFile ~/.ssh/cc_server_ed25519\n"
            "Host *\n"
            "  ServerAliveInterval 60\n",
            encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    return ssh


def test_ssh_auth_fact_lists_keys_and_config_hosts(cfg_tmp, tmp_path, monkeypatch):
    """publickey 失败 → 事实串列出本机公钥 + config Host（含别名/主机/密钥），并提示优先用别名。"""
    _, ag, _, _ = cfg_tmp
    _mk_ssh_home(tmp_path, monkeypatch)
    fact = ag._ssh_auth_fact("ssh jiaqi@10.211.55.32",
                             "jiaqi@10.211.55.32: Permission denied (publickey).")
    assert "cc_server_ed25519" in fact and "id_ed25519" in fact   # 公钥列出
    assert "cc-jiaqi" in fact                                    # Host 别名列出
    assert "10.211.55.32" in fact                                # HostName 解析到
    assert "优先建议" in fact                                    # 引导用语在


def test_ssh_auth_fact_not_triggered_without_publickey(cfg_tmp, tmp_path, monkeypatch):
    """非 publickey 失败 → 空串，不附加。"""
    _, ag, _, _ = cfg_tmp
    _mk_ssh_home(tmp_path, monkeypatch)
    assert ag._ssh_auth_fact("ls", "Permission denied") == ""     # 无 publickey 字样
    assert ag._ssh_auth_fact("ls", "some other error") == ""


def test_ssh_auth_fact_empty_when_no_credentials(cfg_tmp, tmp_path, monkeypatch):
    """本机既无公钥也无 config → 空串（不附加，让死锁判断照常走）。"""
    _, ag, _, _ = cfg_tmp
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ag._ssh_auth_fact("ssh h", "Permission denied (publickey).") == ""


def test_ssh_auth_fact_config_without_pub_still_helps(cfg_tmp, tmp_path, monkeypatch):
    """有 config 但无 .pub（比如用 agent/密码以外的凭据）→ 仍列出 Host，不判空。"""
    _, ag, _, _ = cfg_tmp
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "config").write_text("Host myhost\n  HostName 1.2.3.4\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    fact = ag._ssh_auth_fact("ssh u@1.2.3.4", "Permission denied (publickey).")
    assert "myhost" in fact
    assert "没有任何公钥" in fact                     # 如实说明无 .pub


def test_diagnose_injects_ssh_fact(cfg_tmp, tmp_path, monkeypatch):
    """端到端：ssh publickey 失败时，_diagnose 的 extra_fact 含本机凭据现状。"""
    _, ag, _, _ = cfg_tmp
    import aish.render as render_mod
    render_mod._RECENT_CMDS.clear()
    _mk_ssh_home(tmp_path, monkeypatch)
    seen = {}
    def fake_diag(cmd, out, cfg, history=None, extra_fact=""):
        seen["fact"] = extra_fact
        return "原因：x"
    monkeypatch.setattr("aish.llm.diagnose_failure", fake_diag)
    monkeypatch.setattr(ag, "render_markdown", lambda t: None)
    ag._diagnose("ssh jiaqi@10.211.55.32",
                 "Permission denied (publickey).", _FakeCfg(), Memory())
    assert "cc-jiaqi" in seen["fact"]
    render_mod._RECENT_CMDS.clear()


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
    # L2 闸：foo 确实是真实可装的包（否则不该走到安装引导）
    monkeypatch.setattr("aish.executor.is_installable", lambda pkg, timeout=8: True)
    monkeypatch.setattr(ag, "_offer_install",
                        lambda name, rerun, **kw: f"命令 `{name}` 未安装；用户取消了安装。")
    mem = Memory()
    ag.handle_input("/etc/hosts", _FakeCfg(), mem)
    assert "[安装引导]" in mem.turns[0].output
    assert "取消" in mem.turns[0].output


def test_uninstallable_word_not_offered_install(cfg_tmp, monkeypatch):
    """L2 闸：抓到的词查遍包管理器也不存在 → 不提安装，如实告知（防 brew install Permission）。

    真机惨案：AI 修复建议里的反引号触发命令替换，"command not found: Permission"
    被 missing_command 抓到 → 修前竟建议 brew install Permission。
    """
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "run_captured",
                        lambda cmd, display=None: (127, "zsh: command not found: Permission"))
    monkeypatch.setattr(ag, "missing_command", lambda code, out: "Permission")
    monkeypatch.setattr("aish.executor.is_installable", lambda pkg, timeout=8: False)
    monkeypatch.setattr("aish.executor.is_pkg_installed", lambda pkg, timeout=8: False)
    monkeypatch.setattr(ag, "_offer_install",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该提安装")))
    monkeypatch.setattr(ag, "_ask", lambda prompt: "")           # 跳过 ? 诊断
    mem = Memory()
    ag.handle_input("/etc/hosts", _FakeCfg(), mem)
    assert "[查证]" in mem.turns[0].output
    assert "不存在" in mem.turns[0].output
    assert "不提供安装建议" in mem.turns[0].output


def test_installed_pkg_name_points_to_real_command(cfg_tmp, monkeypatch):
    """L2 闸另一支：包已装但包名≠命令名（miniconda→conda）→ 指出真实命令名，不重装。"""
    _, ag, _, _ = cfg_tmp
    monkeypatch.setattr(ag, "run_captured",
                        lambda cmd, display=None: (127, "zsh: command not found: miniconda"))
    monkeypatch.setattr(ag, "missing_command", lambda code, out: "miniconda")
    monkeypatch.setattr("aish.executor.is_installable", lambda pkg, timeout=8: False)
    monkeypatch.setattr("aish.executor.is_pkg_installed", lambda pkg, timeout=8: True)
    monkeypatch.setattr("aish.executor.package_provided_command", lambda p: "conda")
    monkeypatch.setattr(ag, "_offer_install",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该提安装")))
    monkeypatch.setattr(ag, "_ask", lambda prompt: "")
    mem = Memory()
    ag.handle_input("/etc/hosts", _FakeCfg(), mem)
    assert "conda" in mem.turns[0].output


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


def test_undefined_falls_through_to_llm_with_evidence(cfg_tmp, monkeypatch):
    """UNDEFINED（真哪都没有）+ 有 AI 后端 → 带「已查证」证据转 agentic loop。

    拼音输入（kanyixia＝看一下）是纯 ASCII，路由只能判成「命令形状」——硬编码
    死路提示对它是说错话。证据（禁止建议安装）喂在模型嘴边，杜绝无证据瞎编。
    """
    _, ag, _, _ = cfg_tmp
    Route = __import__("aish.router", fromlist=["Route"]).Route
    monkeypatch.setattr(ag, "classify", lambda t: Route.UNDEFINED)
    monkeypatch.setattr("aish.executor.is_pkg_installed", lambda pkg, timeout=8: False)
    monkeypatch.setattr(ag, "detect_pkg_manager", lambda: {"name": "brew"})
    seen = {}
    from aish.llm import Interpretation
    def interp_stub(text, cfg, history=None):
        seen["text"] = text
        return Interpretation("answer", "你是想「看一下」当前目录吗？")
    monkeypatch.setattr(ag, "interpret", interp_stub)
    ag.handle_input("kanyixia", _FakeCfg(), Memory())
    # 进了 LLM（没走硬编码死路），且带上了查证证据与禁令
    assert "路由已查证" in seen["text"]
    assert "kanyixia" in seen["text"]
    assert "禁止建议安装" in seen["text"]


def test_undefined_no_backend_keeps_hardcoded_notice(cfg_tmp, monkeypatch, capsys):
    """UNDEFINED + 无 AI 后端（provider none）→ 保持原硬编码如实告知，不碰 LLM。"""
    _, ag, _, _ = cfg_tmp
    Route = __import__("aish.router", fromlist=["Route"]).Route
    monkeypatch.setattr(ag, "classify", lambda t: Route.UNDEFINED)
    monkeypatch.setattr("aish.executor.is_pkg_installed", lambda pkg, timeout=8: False)
    monkeypatch.setattr(ag, "detect_pkg_manager", lambda: {"name": "brew"})
    class _NoneCfg:
        provider = "none"
    monkeypatch.setattr(ag, "interpret",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该进 LLM")))
    ag.handle_input("nosuchtool-xyz", _NoneCfg(), Memory())
    out = capsys.readouterr().out
    assert "未定义" in out and "nosuchtool-xyz" in out


# ---- 非已知元命令的 /xxx：路径 → shell；单段且不存在的 /word → LLM 兜底 ----

def test_bare_unknown_slash_word_falls_to_llm(cfg_tmp, monkeypatch):
    """单段且不存在的 /word（如 /usage）→ 元命令意图，带证据交 LLM，不烧 shell 127。"""
    _, ag, _, _ = cfg_tmp
    ran, interpreted = [], []
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: ran.append(cmd) or (0, ""))
    from aish.llm import Interpretation
    def interp_stub(text, cfg, history=None):
        interpreted.append(text)
        return Interpretation("answer", "aish 没有 /usage 命令，想查用量用 /status")
    monkeypatch.setattr(ag, "interpret", interp_stub)
    monkeypatch.setattr("aish.executor.is_pkg_installed", lambda pkg, timeout=8: False)
    monkeypatch.setattr(ag, "detect_pkg_manager", lambda: {"name": "brew"})
    ag.handle_input("/usage", _FakeCfg(), Memory())
    assert ran == []
    assert interpreted and "路由已查证" in interpreted[0] and "/usage" in interpreted[0]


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


def test_cmd_status_usage_line(cfg_tmp, capfd, monkeypatch):
    """有 LLM 用量记录时 /status 显示「用量」行：累计 token + 上次 prompt 占用百分比。"""
    from aish import llm as llm_mod
    _, _, mt, _ = cfg_tmp
    monkeypatch.setattr(llm_mod, "_USAGE",
                        {"calls": 3, "prompt_tokens": 500, "completion_tokens": 100,
                         "total_tokens": 600})
    monkeypatch.setattr(llm_mod, "_last_prompt_tokens", 400)
    class Cfg:
        provider = "openai_compat"; base_url = ""; source = "manual"; model = "gpt-4o"
        def display(self): return "gpt-4o"
    mt._cmd_status(Cfg(), Memory())
    out = capfd.readouterr().out
    assert "用量" in out
    assert "600 tokens" in out
    assert "400/128000 tokens" in out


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


def test_handle_input_absolute_path_executes_single_shot(cfg_tmp, monkeypatch):
    """单条模式下真实绝对路径（/etc/hosts）也放行给 shell 执行。"""
    m, ag, _, _ = cfg_tmp
    cur = m.load_saved()
    ran = []
    monkeypatch.setattr(ag, "run_captured", lambda cmd, display=None: ran.append(cmd) or (0, ""))
    ag.handle_input("/etc/hosts", cur, Memory())
    assert ran == ["/etc/hosts"]

