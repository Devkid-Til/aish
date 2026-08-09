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
