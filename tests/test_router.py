"""路由分类测试（router.classify）。

只测确定性规则；is_installable（联网查包管理器）一律 mock 掉，
避免 CI 依赖网络 / 本机包管理器。
"""

from __future__ import annotations

import shutil

import pytest

from aish import router
from aish.router import classify, Route


@pytest.fixture(autouse=True)
def no_installable(monkeypatch):
    """默认所有命令都「不可安装」，避免 is_installable 联网/依赖本机环境。

    需要测 NOT_INSTALLED 的用例用自己的 monkeypatch 覆盖。
    """
    monkeypatch.setattr("aish.executor.is_installable", lambda name: False)
    yield


@pytest.fixture(autouse=True)
def no_shell_resolve(monkeypatch):
    """默认常驻 shell「查不到任何词」（返回 none），避免 resolve_in_shell 真起 pty。

    三层递进第一层（resolve_in_shell）会驱动常驻 shell——测试一律 mock 成纯函数。
    需要测别名/函数/未定义的用例用自己的 monkeypatch 覆盖返回值。
    """
    monkeypatch.setattr("aish.platform.resolve_in_shell", lambda word: "none")
    yield


# ---- 已安装命令 → COMMAND ----

def test_real_command_is_command():
    # ls 几乎必然存在；用它断言「which 找到 → 命令」
    if shutil.which("ls") is None:
        pytest.skip("系统无 ls")
    assert classify("ls -la") == Route.COMMAND


def test_git_status_is_command():
    if shutil.which("git") is None:
        pytest.skip("系统无 git")
    assert classify("git status") == Route.COMMAND


def test_builtin_prefix_is_command():
    # cd / echo 等内建在 _COMMAND_PREFIXES 里，即使 which 找不到也判命令
    assert classify("cd /tmp") == Route.COMMAND
    assert classify("echo hello") == Route.COMMAND


def test_assignment_is_command():
    assert classify("FOO=bar") == Route.COMMAND
    assert classify("PATH=/usr/bin ls") == Route.COMMAND


def test_pipe_metachar_is_command():
    # 含 shell 元字符 → 命令（即便首词不是已装命令）
    assert classify("somecmd | grep x") == Route.COMMAND


# ---- 混合输入：命令 + 中文参数 → COMMAND ----

def test_mixed_command_with_chinese_arg():
    if shutil.which("ls") is None:
        pytest.skip("系统无 ls")
    assert classify("ls 中文目录") == Route.COMMAND


def test_mixed_git_commit_chinese_message():
    if shutil.which("git") is None:
        pytest.skip("系统无 git")
    assert classify("git commit -m 修复登录问题") == Route.COMMAND


# ---- 命令 + 疑问 → 不是执行，而是「问这个命令」→ 交 AI ----

def test_command_followed_by_howto_question_is_natural():
    # `tar 命令怎么用`：tar 虽装了，但用户在问用法，不是要执行
    if shutil.which("tar") is None:
        pytest.skip("系统无 tar")
    assert classify("tar 命令怎么用") == Route.NATURAL


def test_command_followed_by_what_question_is_natural():
    if shutil.which("git") is None:
        pytest.skip("系统无 git")
    assert classify("git 是什么") == Route.NATURAL


def test_command_followed_by_question_mark_is_natural():
    if shutil.which("ls") is None:
        pytest.skip("系统无 ls")
    assert classify("ls 这个命令吗？") == Route.NATURAL


def test_command_with_chinese_operand_still_command():
    # 操作数里没有疑问词：仍是「命令+中文操作数」，直通执行
    if shutil.which("ls") is None:
        pytest.skip("系统无 ls")
    assert classify("ls 月嫂服务合同20250803") == Route.COMMAND


# ---- 纯自然语言 → NATURAL ----

def test_chinese_is_natural():
    assert classify("查看磁盘占用") == Route.NATURAL
    assert classify("把大于100M的文件删了") == Route.NATURAL


# ---- 英文问句 → UNKNOWN（交 LLM 兜底）----

def test_english_sentence_is_unknown():
    # 多个普通英文单词、首词不是命令 → UNKNOWN
    assert classify("show me large files") == Route.UNKNOWN
    assert classify("undo last commit") == Route.UNKNOWN


# ---- 空输入 ----

def test_empty_is_command():
    assert classify("") == Route.COMMAND
    assert classify("   ") == Route.COMMAND


# ---- 未安装命令 → NOT_INSTALLED（需 mock is_installable 为 True）----

def test_not_installed_when_installable(monkeypatch):
    monkeypatch.setattr("aish.executor.is_installable", lambda name: True)
    # 首词是命令形状、which 找不到、is_installable 查得到 → NOT_INSTALLED
    assert classify("somefaketool123") == Route.NOT_INSTALLED
    assert classify("somefaketool123 -i in out") == Route.NOT_INSTALLED


def test_not_installed_requires_commandish_shape(monkeypatch):
    # 即便 is_installable 为 True，多词英文句子也不应被判为未安装命令
    monkeypatch.setattr("aish.executor.is_installable", lambda name: True)
    assert classify("show me large files") == Route.UNKNOWN


def test_single_letter_skips_install_check(monkeypatch):
    """单字符不是有意义的包名：跳过 is_installable 网络查询，直接 UNDEFINED（真机：敲 a 卡 30s）。"""
    monkeypatch.setattr("aish.platform.resolve_in_shell", lambda w: "none")
    monkeypatch.setattr("aish.executor.is_installable", lambda name: True)
    assert classify("a") == Route.UNDEFINED


# ---- 三层递进第一层：常驻 shell 命中的词（别名/函数/内建/命令）→ COMMAND ----
# shell 级终端的「认识你」：主进程 which 看不到别名/函数，常驻 shell 才认识。

def test_alias_resolves_to_command(monkeypatch):
    # ll 这类别名：which 查不到，但常驻 shell 里是 alias → 直通执行
    monkeypatch.setattr("aish.platform.resolve_in_shell", lambda w: "alias")
    assert classify("ll") == Route.COMMAND


def test_function_resolves_to_command(monkeypatch):
    monkeypatch.setattr("aish.platform.resolve_in_shell", lambda w: "function")
    assert classify("myfn") == Route.COMMAND


def test_shell_command_resolves_to_command(monkeypatch):
    # 常驻 shell 里的 command（which 漏掉的）→ 直通
    monkeypatch.setattr("aish.platform.resolve_in_shell", lambda w: "command")
    assert classify("sometool") == Route.COMMAND


def test_not_installed_when_shell_none_and_installable(monkeypatch):
    # L1 常驻 shell 查无（none）+ L2 包管理器可装 → NOT_INSTALLED
    monkeypatch.setattr("aish.platform.resolve_in_shell", lambda w: "none")
    monkeypatch.setattr("aish.executor.is_installable", lambda name: True)
    assert classify("somerealtool") == Route.NOT_INSTALLED


def test_undefined_when_nowhere(monkeypatch):
    # L1 常驻 shell 查无 + L2 包管理器也查无 → UNDEFINED（如实告知，不瞎编）
    monkeypatch.setattr("aish.platform.resolve_in_shell", lambda w: "none")
    monkeypatch.setattr("aish.executor.is_installable", lambda name: False)
    assert classify("ll") == Route.UNDEFINED
    assert classify("nosuchtool-xyz") == Route.UNDEFINED


def test_multiword_sentence_skips_shell_resolve(monkeypatch):
    # 多词英文句子不触发 resolve/brew 查询（性能护栏）——即使它们都被 mock 成「有」
    monkeypatch.setattr("aish.platform.resolve_in_shell", lambda w: "alias")
    monkeypatch.setattr("aish.executor.is_installable", lambda name: True)
    assert classify("show me large files") == Route.UNKNOWN


# ---- 绝对路径 / 元命令形状 ----

def test_real_absolute_path_is_command():
    # 真实存在的绝对路径（/etc/hosts 在 macOS/Linux 都有）→ 命令直通
    assert classify("/etc/hosts") == Route.COMMAND
    assert classify("/etc/hosts extra") == Route.COMMAND


def test_absolute_path_routing():
    # 多段路径（含后续 /）→ 直通 shell（存在与否都算，shell 报 no such file / is a directory）
    assert classify("/etc/hosts") == Route.COMMAND
    assert classify("/path/to/nonexistent-xyz-123.sh") == Route.COMMAND
    # 单段 /word 且真实存在 → 执行该路径（/tmp 一定存在）
    assert classify("/tmp") == Route.COMMAND
    # 单段 /word 且不存在 → 元命令意图，与 ll 这类未知词一致落 UNDEFINED 交 LLM 兜底
    assert classify("/usage") == Route.UNDEFINED
    assert classify("/nonexistent-xyz-123") == Route.UNDEFINED


def test_slash_word_question_is_natural():
    # /word 后面是疑问 → 用户在「问」它，不是执行它，落 NATURAL 交 AI
    assert classify("/usage 怎么用") == Route.NATURAL


# ---- 问 aish 自身 → ABOUT（能力/是什么/怎么用，走自我介绍不翻成命令）----

@pytest.mark.parametrize("text", [
    "你有哪些能力", "你会什么", "你能做什么", "你能做哪些", "你会干什么",
    "你是谁", "你是什么", "怎么用你", "怎么使用你", "你有什么", "你能干嘛",
    "aish 怎么用", "什么是 aish", "aish 能干嘛", "aish 能做什么",
])
def test_about_aish_questions(text):
    # 问 aish 自身 → ABOUT（即便 aish 是本机可执行文件，也不能被当命令直通）
    assert classify(text) == Route.ABOUT


@pytest.mark.parametrize("text", [
    "你能帮我吗", "你会帮我写代码吗", "你能帮我做什么", "你能帮我看看日志",
    "你会写脚本吗", "怎么压缩文件", "git 怎么用", "你说刚才那个文件多大",
])
def test_help_requests_not_about(text):
    # 带具体宾语的真实求助/操作/指代 → 不是问 aish 能力，走 NATURAL 交 AI 处理
    assert classify(text) == Route.NATURAL


def test_aish_executable_still_about_when_asked(monkeypatch):
    # aish 恰是本机可执行文件——规则 0 的 which 会命中，但「问 aish」必须先判 ABOUT。
    # 这里即便 which 能找到 aish，问句也不该被直通成「执行 aish」。
    assert classify("aish 能干嘛") == Route.ABOUT
    assert classify("什么是 aish") == Route.ABOUT


def test_aish_as_command_argument_is_not_about():
    # aish 是别的命令的参数/操作数时，是正常命令直通，不是「问 aish 自身」。
    # 回归：早期 \baish\b 全句搜，把 echo aish / cd aish / ls aish-x 全误判成自我介绍。
    assert classify("echo aish") == Route.COMMAND
    assert classify("echo aish-smoke-12345") == Route.COMMAND
    assert classify("cd aish") == Route.COMMAND
    assert classify("ls aish-x") == Route.COMMAND
    assert classify("grep aish config") == Route.COMMAND
