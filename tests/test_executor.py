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


# ---- r2 误伤修复（fail-safe 方向的假阳性，多弹确认）----

def test_git_readonly_subcommands_safe():
    # r2 I-a：_GIT_READONLY_PREFIXES 接线，这批只读 git 子命令不再误判 WRITE
    assert assess_risk("git remote -v") == Risk.SAFE
    assert assess_risk("git stash list") == Risk.SAFE
    assert assess_risk("git blame file.py") == Risk.SAFE
    assert assess_risk("git ls-files") == Risk.SAFE
    assert assess_risk("git rev-parse HEAD") == Risk.SAFE


def test_git_write_subcommands_not_safe():
    # r2 I-a 边界：只读前缀不能放过会改状态的 git 子命令
    assert assess_risk("git stash pop") != Risk.SAFE      # 改工作区
    assert assess_risk("git stash drop") != Risk.SAFE     # 删 stash
    assert assess_risk("git remote add x y") != Risk.SAFE  # 写 .git/config
    assert assess_risk("git remote remove x") != Risk.SAFE


def test_dash_w_per_command_not_global():
    # r2 I-b：-w 按命令归属——grep 整词匹配 / wc 数词数都是只读，不误伤
    assert assess_risk("grep -w pattern file") == Risk.SAFE
    assert assess_risk("wc -w file") == Risk.SAFE
    assert assess_risk("grep -rw pattern .") == Risk.SAFE


def test_quoted_metachars_not_write():
    # r2 I-c：引号内的元字符是字符串字面量，shell 不解释，不误伤
    assert assess_risk('echo "R&D"') == Risk.SAFE
    assert assess_risk('grep "a&b" file') == Risk.SAFE
    assert assess_risk('echo "a>b"') == Risk.SAFE
    # 引号内的 | 不是管道，不应被拆段误判
    assert assess_risk('grep "a|b" file') == Risk.SAFE


def test_unquoted_metachars_still_write():
    # r2 引号感知的前提是「真 shell 层面」的元字符仍要拦住（安全不能漏）
    assert assess_risk("cmd &") != Risk.SAFE            # 真后台执行
    assert assess_risk("cat x > y") != Risk.SAFE        # 真重定向
    assert assess_risk("ls && rm x") != Risk.SAFE       # 真连接
    assert assess_risk("echo $(date)") != Risk.SAFE     # 命令替换（保守拦）
    assert assess_risk("echo `hostname`") != Risk.SAFE  # 反引号替换（保守拦）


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


# ---- 包名 → 真实命令名（package_provided_command）----

import pytest
from aish.executor import package_provided_command


@pytest.fixture()
def brew_pm(monkeypatch):
    """让 detect_pkg_manager 报 brew（package_provided_command 的门卫）。"""
    monkeypatch.setattr("aish.executor.detect_pkg_manager",
                        lambda: {"name": "brew",
                                 "install": "brew install {pkg}",
                                 "check": ["brew", "info", "{pkg}"],
                                 "provided": [["brew", "list", "{pkg}"]]})


def _bindir_with(tmp_path, links):
    """造一个假 bin 目录，含 links{name: target} 的符号链接，返回其 str 路径。"""
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    for name, target in links.items():
        (d / name).symlink_to(target)
    return (str(d),)


def test_pkg_command_pkgname_is_command(tmp_path, brew_pm):
    # 包名本身就是命令（git）：优先返回 git，不被 git-receive-pack 之类带偏
    bindirs = _bindir_with(tmp_path, {
        "git": "/usr/local/Cellar/git/2.43/bin/git",
        "git-receive-pack": "/usr/local/Cellar/git/2.43/bin/git-receive-pack",
    })
    assert package_provided_command("git", bindirs) == "git"


def test_pkg_command_pkgname_differs(tmp_path, brew_pm):
    # 包名≠命令名（miniconda→conda）：扫到指向本包的链接取命令名
    bindirs = _bindir_with(tmp_path, {
        "conda": "/usr/local/Caskroom/miniconda/base/condabin/conda",
    })
    assert package_provided_command("miniconda", bindirs) == "conda"


def test_pkg_command_unknown_pkg(tmp_path, brew_pm):
    bindirs = _bindir_with(tmp_path, {"git": "/usr/local/Cellar/git/2.43/bin/git"})
    assert package_provided_command("nosuchpkg", bindirs) is None


def test_pkg_command_not_brew(monkeypatch, tmp_path):
    # 非 brew（apt 等）：暂不支持，返回 None（调用方保守处理）
    monkeypatch.setattr("aish.executor.detect_pkg_manager",
                        lambda: {"name": "apt", "install": "sudo apt install {pkg}",
                                 "check": ["apt", "show", "{pkg}"]})
    assert package_provided_command("git", (str(tmp_path),)) is None


# ---- is_installable 的本地 PATH 前置闸（「已装还提示装」的根治）----

from aish.executor import is_installable


def test_installable_false_when_already_on_path(monkeypatch):
    """命令已在本地 PATH（shutil.which 命中）→ 不可装（不用装），不再走远程探测。

    这是「已装 ffmpeg 还提示 brew install ffmpeg」的根治：本地 PATH 是最权威事实源，
    先于 brew info 远程探测。已装即直接 False，无论包管理器远程是否查得到。
    """
    monkeypatch.setattr("aish.executor.shutil.which", lambda name: f"/usr/local/bin/{name}")
    # 远程探测若被调用会报错——用「必失败」的 detect 证明本地闸已先行短路
    monkeypatch.setattr("aish.executor.detect_pkg_manager",
                        lambda: {"name": "brew", "install": "brew install {pkg}",
                                 "check": ["brew", "info", "{pkg}"]})
    assert is_installable("ffmpeg") is False


def test_installable_remote_check_when_not_on_path(monkeypatch):
    """本地 PATH 查不到 → 才落到包管理器远程探测（True/False 取决于远程退出码）。"""
    monkeypatch.setattr("aish.executor.shutil.which",
                        lambda name: None if name != "brew" else "/usr/local/bin/brew")
    monkeypatch.setattr("aish.executor.detect_pkg_manager",
                        lambda: {"name": "brew", "install": "brew install {pkg}",
                                 "check": ["brew", "info", "{pkg}"]})
    # 远程探测成功（退出码 0）→ 可装
    import subprocess as _sp
    monkeypatch.setattr("aish.executor.subprocess.run",
                        lambda *a, **k: _sp.CompletedProcess(a, 0))
    assert is_installable("somerealpkg") is True
    # 远程探测失败（退出码非 0）→ 不可装（换词，避免命中 is_installable 会话缓存）
    monkeypatch.setattr("aish.executor.subprocess.run",
                        lambda *a, **k: _sp.CompletedProcess(a, 1))
    assert is_installable("otherrealpkg") is False


# ---- is_pkg_installed + 「包名≠命令名」已装闸（第三形态根治）----

from aish.executor import is_pkg_installed
import subprocess as _sp


def _cp(rc, out=""):
    return _sp.CompletedProcess([], rc, out)


def test_pkg_installed_true_when_list_rc0(monkeypatch):
    """brew list <pkg> rc=0（formula 或 cask 已装）→ 已装。"""
    monkeypatch.setattr("aish.executor.detect_pkg_manager",
                        lambda: {"name": "brew", "install": "brew install {pkg}",
                                 "check": ["brew", "info", "{pkg}"],
                                 "installed": [["brew", "list", "{pkg}"]]})
    monkeypatch.setattr("aish.executor.subprocess.run", lambda *a, **k: _cp(0))
    assert is_pkg_installed("miniconda") is True


def test_pkg_installed_false_when_list_rc1(monkeypatch):
    """brew list <pkg> rc=1（未装）→ 未装。"""
    monkeypatch.setattr("aish.executor.detect_pkg_manager",
                        lambda: {"name": "brew", "install": "brew install {pkg}",
                                 "check": ["brew", "info", "{pkg}"],
                                 "installed": [["brew", "list", "{pkg}"]]})
    monkeypatch.setattr("aish.executor.subprocess.run", lambda *a, **k: _cp(1))
    assert is_pkg_installed("nosuch-xyz") is False


def test_pkg_installed_false_without_pm_or_field(monkeypatch):
    """无包管理器 / 该管理器无 installed 字段 → False（保守，不耽误可装判定）。"""
    monkeypatch.setattr("aish.executor.detect_pkg_manager", lambda: None)
    assert is_pkg_installed("miniconda") is False
    monkeypatch.setattr("aish.executor.detect_pkg_manager",
                        lambda: {"name": "brew", "check": ["brew", "info", "{pkg}"]})
    assert is_pkg_installed("miniconda") is False


def test_installable_false_when_pkg_installed_but_cmd_not_on_path(monkeypatch):
    """包名≠命令名（miniconda→conda）：which 查不到命令，但包已装 → 不可装（闸2 拦住）。

    这是 miniconda 惨案的核心：shutil.which("miniconda")=None（命令是 conda），
    若只靠闸1（PATH）会漏到远程 brew info（rc=0）→ 误判「可装」→ 重复安装。
    闸2（is_pkg_installed）拦下它：包已装 → is_installable=False。
    """
    monkeypatch.setattr("aish.executor.shutil.which", lambda name: None)  # 命令名查不到
    monkeypatch.setattr("aish.executor.is_pkg_installed", lambda pkg, timeout=8: True)  # 但包已装
    assert is_installable("miniconda") is False


# ---- package_provided_command：解析 brew list 输出取真实命令名 ----

def test_pkg_command_brew_symlink_scan_pkgname_is_command(tmp_path, brew_pm):
    """brew：扫 bin 目录符号链接——包名本身是命令（git→git）：优先返回包名。"""
    bindirs = _bindir_with(tmp_path, {
        "git": "/usr/local/Cellar/git/2.43/bin/git",
        "git-receive-pack": "/usr/local/Cellar/git/2.43/bin/git-receive-pack",
    })
    assert package_provided_command("git", bindirs) == "git"


def test_pkg_command_brew_symlink_scan_cask(tmp_path, brew_pm):
    """brew：cask 包名≠命令名（miniconda→conda）——扫到指向本包安装目录的链接取命令名。"""
    bindirs = _bindir_with(tmp_path, {
        "conda": "/usr/local/Caskroom/miniconda/base/condabin/conda",
    })
    assert package_provided_command("miniconda", bindirs) == "conda"


# ---- apt（Ubuntu）兼容：installed 用输出正则判定、provided 用 dpkg -L ----

_APT_PM = {
    "name": "apt",
    "install": "sudo apt install {pkg}",
    "check": ["apt", "show", "{pkg}"],
    "installed": [{"argv": ["apt", "list", "--installed", "{pkg}"], "match": "^{pkg}/"}],
    "provided": [["dpkg", "-L", "{pkg}"]],
}


def test_pkg_installed_apt_match_output(monkeypatch):
    """apt list --installed 退出码不可靠（已装/未装都 rc=0）→ 用输出正则判定。

    已装：输出含 `python3-requests/... [installed]` 行 → 命中 ^python3-requests/ → True。
    未装：输出仅 "Listing..." 无包行 → False。（Ubuntu 26.04 实测）
    """
    from aish.executor import init_installed_cache, _clear_pkg_caches
    monkeypatch.setattr("aish.executor.detect_pkg_manager", lambda: _APT_PM)
    installed_out = "Listing...\npython3-requests/resolute,now 2.32.5+dfsg-1ubuntu1 all [installed,automatic]\n"
    monkeypatch.setattr("aish.executor.subprocess.run", lambda *a, **k: _cp(0, installed_out))
    init_installed_cache()          # 枚举全集填缓存
    assert is_pkg_installed("python3-requests") is True
    _clear_pkg_caches()
    not_installed_out = "Listing...\n"
    monkeypatch.setattr("aish.executor.subprocess.run", lambda *a, **k: _cp(0, not_installed_out))
    init_installed_cache()          # 重新枚举
    assert is_pkg_installed("nosuchpkg-xyz") is False


def test_pkg_command_apt_dpkg_list(monkeypatch):
    """apt：provided 用 dpkg -L 列包文件，取 /bin|/sbin 下的 basename（net-tools→ifconfig）。

    包名≠命令名（net-tools 提供 ifconfig/netstat 等）。包名本身不是命令，
    返回第一个筛到的可执行名（按 dpkg -L 输出顺序，netstat 在前）。
    """
    monkeypatch.setattr("aish.executor.detect_pkg_manager", lambda: _APT_PM)
    dpkg_out = "/.\n/usr\n/usr/bin\n/usr/bin/netstat\n/usr/sbin\n/usr/sbin/ifconfig\n"
    monkeypatch.setattr("aish.executor.subprocess.run", lambda *a, **k: _cp(0, dpkg_out))
    assert package_provided_command("net-tools") in ("netstat", "ifconfig")


def test_pkg_command_apt_no_command(monkeypatch):
    """apt：包不提供任何 /bin|/sbin 可执行（如 python3-requests 纯库）→ None。"""
    monkeypatch.setattr("aish.executor.detect_pkg_manager", lambda: _APT_PM)
    dpkg_out = "/.\n/usr\n/usr/lib\n/usr/lib/python3/dist-packages/requests/__init__.py\n"
    monkeypatch.setattr("aish.executor.subprocess.run", lambda *a, **k: _cp(0, dpkg_out))
    assert package_provided_command("python3-requests") is None


def test_load_installed_cache_drops_none(monkeypatch, tmp_path):
    """磁盘缓存里的 null（枚举失败标记）应被丢弃，不落盘信任（C1 回归）。

    否则一次 winget list 超时把 None 落盘，跨会话被当有效缓存 → 已装检测整层失效。
    """
    from aish import executor
    f = tmp_path / "installed_packages.json"
    monkeypatch.setattr(executor, "_installed_cache_file", lambda: f)
    f.write_text('{"[\\"winget\\", \\"list\\", \\"{pkg}\\"]": null}', encoding="utf-8")
    assert executor._load_installed_cache_file() is None   # null 被丢弃 → 视为无缓存 → 重新枚举


# ---- 交互命令分类（场景一/二 回归：ssh 家族被静默折叠进 /o、计时挂死、远端敲不进）----

from aish.executor import (needs_stdin_forwarding, is_line_interactive_command,
                           is_unbounded_session_command, is_fullscreen_command,
                           needs_password_prompt)


def test_needs_stdin_forwarding_ssh_family():
    """ssh 家族「索要输入但非无界会话」的命令也要转发 stdin（否则挂死等输入、计时一直走）。"""
    for cmd in ("scp a b host:", "rsync -avz x host:y", "ssh-copy-id host",
                "ssh-add ~/.ssh/id_rsa", "sshfs host:/mnt /mnt"):
        assert needs_stdin_forwarding(cmd), cmd


def test_needs_stdin_forwarding_line_interactive():
    """行式交互（ssh/telnet/REPL/su）天然要转发 stdin。"""
    for cmd in ("ssh host", "ssh host 'ls'", "telnet host", "python3", "su -"):
        assert needs_stdin_forwarding(cmd), cmd


def test_needs_stdin_forwarding_plain_command_false():
    """普通命令不转发 stdin（不误判成交互，避免不必要的 raw 模式）。"""
    for cmd in ("ls -l", "echo hi", "git status", "cat file.txt"):
        assert not needs_stdin_forwarding(cmd), cmd


def test_ssh_batch_vs_unbounded():
    """批处理 ssh（带远程命令）非无界会话；裸 ssh 登录才是无界会话。"""
    assert not is_unbounded_session_command("ssh host 'ls -l'")
    assert not is_unbounded_session_command("ssh -p 2222 host 'cat /etc/os-release'")
    assert is_unbounded_session_command("ssh host")
    assert is_unbounded_session_command("ssh -p 2222 host")


def test_ssh_batch_still_line_interactive():
    """批处理 ssh 仍需转发 stdin（密码/host-key 确认走 /dev/tty，不转发会永久挂起）。"""
    assert is_line_interactive_command("ssh host 'ls'")
    assert needs_stdin_forwarding("ssh host 'ls'")


def test_fullscreen_vs_line_interactive_disjoint():
    """python3 无参是行式 REPL（不进内存屏），vim/top 才是真·全屏。"""
    assert is_line_interactive_command("python3")
    assert not is_fullscreen_command("python3")
    assert is_fullscreen_command("vim")
    assert is_fullscreen_command("top")


def test_password_prompt_classification():
    """sudo/su/doas 触发密码提示（mask 遮罩），普通命令不触发。"""
    assert needs_password_prompt("sudo apt update")
    assert needs_password_prompt("su - root")
    assert needs_password_prompt("doas make install")
    assert not needs_password_prompt("ls -l")

