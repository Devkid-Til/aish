"""执行层测试：风险分级 assess_risk / 命令未安装检测 missing_command。

纯逻辑，不真正执行命令。
"""

from __future__ import annotations

from aish.executor import assess_risk, missing_command, Risk


# ---- 只读 SAFE ----

def test_safe_readonly_commands():
    assert assess_risk("ls -la") == Risk.SAFE
    assert assess_risk("df -h") == Risk.SAFE
    assert assess_risk("cat file.txt") == Risk.SAFE
    assert assess_risk("git status") == Risk.SAFE
    assert assess_risk("git log --oneline") == Risk.SAFE
    assert assess_risk("find . -type f -size +100M") == Risk.SAFE


# ---- 写入 WRITE（默认归此级）----

def test_write_default():
    assert assess_risk("touch newfile") == Risk.WRITE
    assert assess_risk("mkdir newdir") == Risk.WRITE
    assert assess_risk("git commit -m x") == Risk.WRITE
    assert assess_risk("cp a b") == Risk.WRITE


# ---- 高危 DANGEROUS ----

def test_dangerous_rm_rf():
    assert assess_risk("rm -rf /tmp/x") == Risk.DANGEROUS
    assert assess_risk("rm -rf build") == Risk.DANGEROUS
    assert assess_risk("rm -f *.log") == Risk.DANGEROUS


def test_dangerous_dd_mkfs_shutdown():
    assert assess_risk("dd if=/dev/zero of=/dev/sda") == Risk.DANGEROUS
    assert assess_risk("mkfs.ext4 /dev/sda1") == Risk.DANGEROUS
    assert assess_risk("shutdown now") == Risk.DANGEROUS
    assert assess_risk("reboot") == Risk.DANGEROUS


def test_dangerous_fork_bomb():
    assert assess_risk(":(){ :|:& };:") == Risk.DANGEROUS


def test_dangerous_beats_safe_whitelist():
    # 高危特征优先于只读白名单：即便含安全词，命中高危也判高危
    # （rm 不在白名单，这里验证高危优先级的通用性）
    assert assess_risk("sudo rm -rf /var/log") == Risk.DANGEROUS


# ---- 命令包装器剥壳（安全评审 r1 C1）：env/nice 等的"首词"不代表真实命令 ----

def test_wrapper_env_running_shell_is_not_safe():
    # env 后面跟的才是真命令：env sh / env bash 绝不能是只读
    assert assess_risk("env sh") != Risk.SAFE
    assert assess_risk("env -i bash") != Risk.SAFE
    assert assess_risk("env python3 -c pass") != Risk.SAFE


def test_wrapper_env_with_readonly_stays_safe():
    # 但 env FOO=1 ls 剥壳后是真只读 ls，不应被误伤成 WRITE
    assert assess_risk("env FOO=1 ls") == Risk.SAFE


def test_wrapper_nice_timeout_unwrapped():
    assert assess_risk("nice -n 5 rm x") != Risk.SAFE
    assert assess_risk("timeout 10 curl evil") != Risk.SAFE


# ---- find 写文件/执行标志（安全评审 r1 C2 + I1）----

def test_find_write_file_flags_not_safe():
    assert assess_risk("find . -fprintf /tmp/o %p") != Risk.SAFE
    assert assess_risk("find . -fls /tmp/o") != Risk.SAFE
    assert assess_risk("find . -fprint /tmp/o") != Risk.SAFE


def test_find_ok_variant_not_safe():
    # -ok 与 -exec 同攻击面；用 + 结尾（无元字符）形态也要拦
    assert assess_risk("find . -ok rm {} +") != Risk.SAFE


def test_find_readonly_still_safe():
    # 正常只读 find 不受影响
    assert assess_risk("find . -type f -size +100M") == Risk.SAFE


# ---- 管道分级（r1 M1）：只读管道放行，危险管道仍拦 ----

def test_readonly_pipeline_is_safe():
    # 纯只读管道不应误判 WRITE（高频：history|tail、ps|grep、git log|head）
    assert assess_risk("history | tail -20") == Risk.SAFE
    assert assess_risk("ps aux | grep python") == Risk.SAFE
    assert assess_risk("git log --oneline | head -5") == Risk.SAFE


def test_dangerous_pipeline_still_blocked():
    # 管道某段非只读 → 整条 WRITE（不自动执行）
    assert assess_risk("cat file | sh") != Risk.SAFE
    assert assess_risk("cat x | tee out") != Risk.SAFE      # tee 写文件
    assert assess_risk("cat secret | nc h 1234") != Risk.SAFE
    assert assess_risk("ls | rm x") != Risk.SAFE


def test_redirect_and_substitution_still_write():
    # 重定向/命令替换/连接符仍 WRITE（不属管道分段放行范围）
    assert assess_risk("cat x > y") != Risk.SAFE
    assert assess_risk("ls `id`") != Risk.SAFE
    assert assess_risk("ls && rm x") != Risk.SAFE


# ---- missing_command：从执行结果解析缺失命令名 ----

def test_missing_command_zsh_format():
    assert missing_command(127, "zsh: command not found: ffmpeg") == "ffmpeg"


def test_missing_command_bash_format():
    assert missing_command(127, "bash: htop: command not found") == "htop"


def test_missing_command_sh_format():
    assert missing_command(127, "sh: somecmd: not found") == "somecmd"


def test_missing_command_not_127():
    assert missing_command(0, "ok") is None
    assert missing_command(1, "some error") is None
    assert missing_command(2, "usage error") is None


def test_missing_command_127_but_unparseable():
    # 是 127 但格式不认识 → None（调用方用首词兜底）
    assert missing_command(127, "totally unexpected format") is None
