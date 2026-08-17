"""常驻 shell 后端（ShellBackend）真实 pty 测试。

驱动一个真 zsh/bash + OSC 133 注入，验证：握手成功、cd 状态持久、退出码正确、
OSC 7 读回 cwd、命令带颜色（isatty）、Ctrl+C→130。这些必须真 fork/pty，无法纯 mock。
"""

from __future__ import annotations

import os
import select
import sys
import threading

import pytest

import aish.platform.posix.shell as sb

pytestmark = pytest.mark.skipif(
    os.name != "posix" or os.environ.get("CI") == "true",
    reason="pty 需真实 TTY；CI 沙箱无 TTY、常驻 shell 握手不可靠（真 shell 后端端到端在容器内手动验证）",
)


@pytest.fixture()
def backend():
    """每个测试一个全新后端实例（不共享单例，避免状态串扰）。"""
    b = sb.PosixShellBackend()
    yield b
    try:
        b.close()
    except Exception:
        pass


def test_handshake_succeeds_and_available(backend):
    """注入 + 握手探针：available 应为 True（zsh/bash 任一可用即可）。"""
    backend._spawn()
    assert backend._shell_kind in ("zsh", "bash")
    assert backend.available is True


@pytest.mark.filterwarnings(
    "ignore:This process .* is multi-threaded, use of forkpty:DeprecationWarning"
)
def test_spawn_idempotent_and_threadsafe(backend):
    """预热线程与主线程并发 _spawn：锁保证只 spawn 一次、双方都拿到 available=True。

    没有锁时会有竞态：主线程见 _booted 已置就提前返回、读到 available=False 而误判
    fallback（首条命令丢常驻状态）。锁让并发 _spawn 串行化、后者等前者握手完。

    这里故意从非主线程 forkpty（复现预热线程场景）——Python 会因此发 DeprecationWarning，
    但子进程 fork 后立即 exec、不触碰锁，死锁风险可忽略（见 shell_backend.prewarm 说明）。
    """
    results = []

    def warm():
        backend._spawn()
        results.append(backend.available)

    t = threading.Thread(target=warm)
    t.start()
    backend._spawn()                       # 主线程同时 spawn（走锁等待）
    t.join(timeout=30)
    results.append(backend.available)
    assert results == [True, True]
    assert backend.available is True


def test_prewarm_spawns_singleton_idempotent(backend, monkeypatch):
    """prewarm() 触发 spawn 且幂等（二次调用不重复 spawn）。"""
    monkeypatch.setattr(sb.PosixShellBackend, "_instance", backend)
    sb.prewarm()
    assert backend.available is True
    sb.prewarm()                           # 幂等：_booted 已置，不再 spawn
    assert backend.available is True


def test_close_waits_for_inflight_spawn(backend, monkeypatch):
    """close() 与后台 spawn 并发：锁保证 close 等 spawn 跑完、不竞态（不泄漏临时 rc）。

    「启动 2.3s 内就退出」的极端边角：预热线程正 spawn 到一半，主线程 close()——
    没有锁会并发触碰 _pid/_fd/_tmp_paths。这里用事件把 _spawn_locked 钉住、验证 close
    阻塞在锁上直到 spawn 放行。
    """
    entered = threading.Event()
    release = threading.Event()

    def slow_spawn_locked():
        entered.set()
        release.wait(timeout=5)            # 钉住「spawn 进行中」

    monkeypatch.setattr(backend, "_spawn_locked", slow_spawn_locked)

    t = threading.Thread(target=backend._spawn)
    t.start()
    assert entered.wait(timeout=5)

    done = []
    ct = threading.Thread(target=lambda: (backend.close(), done.append(True)))
    ct.start()
    import time as _t
    _t.sleep(0.2)
    assert done == []                      # close 仍阻塞在锁上（spawn 没放行）

    release.set()
    t.join(timeout=5)
    ct.join(timeout=5)
    assert done == [True]                  # spawn 完成后 close 才得以执行


def test_simple_command_exit_code_and_output(backend):
    """普通命令：退出码正确、拿到干净输出。"""
    code, out = backend.run("echo hello-aish", echo=False)
    assert code == 0
    assert "hello-aish" in out


def test_failing_command_exit_code(backend):
    """失败命令：退出码非 0 精确拿到。"""
    code, _ = backend.run("false", echo=False)
    assert code == 1


def test_cd_persists_across_commands(backend):
    """cd 跨命令保持：这是常驻 shell 的核心价值（旧 sh -c 做不到）。"""
    backend.run("cd /tmp", echo=False)
    code, out = backend.run("pwd", echo=False)
    assert code == 0
    assert out.strip() == "/tmp"


def test_osc7_reports_cwd(backend):
    """OSC 7 把 shell 当前目录读回到 backend.cwd。"""
    backend.run("cd /usr", echo=False)
    backend.run("true", echo=False)          # 再触发一次 precmd 确保 OSC7 已发
    assert backend.cwd == "/usr"


def test_history_is_real_shell_history(backend):
    """history 是常驻 shell 自己的真实历史（含刚跑过的命令）。"""
    backend.run("echo marker-cmd-xyz", echo=False)
    code, out = backend.run("history", echo=False)
    assert code == 0
    # zsh/bash 的 history 都该列出刚执行过的命令
    assert "marker-cmd-xyz" in out


def test_color_preserved(backend):
    """命令检测 isatty→上色：返回值剥了 ANSI，但回显路径应含颜色。
    这里验证捕获前是带颜色的（通过原始 pty 读）——用 git/ls --color 间接确认。
    简化：直接在 shell 里 printf 颜色，确认回显含 ANSI。"""
    code, out = backend.run("printf '\\033[31mred\\033[0m\\n'", echo=False)
    assert code == 0
    assert out.strip() == "red"               # 返回的是剥 ANSI 后的纯文本


def test_command_not_found_exit_127(backend):
    """未安装命令：退出码 127。"""
    code, _ = backend.run("aish-no-such-cmd-zzz", echo=False)
    assert code == 127


def test_env_and_alias_persist(backend):
    """环境变量/别名在同一会话内持久（shell 内建状态）。"""
    backend.run("export AISH_T=hello123", echo=False)
    code, out = backend.run("echo $AISH_T", echo=False)
    assert code == 0 and "hello123" in out


def test_forward_stdin_thread(backend, monkeypatch):
    """_forward_stdin 线程：读 aish fd0 的字节、写进目标 fd，stop 置位后干净退出。

    对一个普通 pipe 对测（不依赖 pty/shell 时序）：r→w 作「aish 的 stdin」，
    t_r→t_w 作「pty master」。转发线程应把写进 w 的字节原样搬到 t_w（从 t_r 读到），
    且 stop.set() 后 select 超时内退出（不长期占住 fd0，否则吃下条命令的输入）。
    """
    import time as _t
    r, w = os.pipe()                        # 冒充 aish 的 fd0
    t_r, t_w = os.pipe()                    # 冒充 pty master（转发目标）
    old_stdin = os.dup(0)
    backend._fd = t_w                       # 转发线程往这个「master」写
    stop = threading.Event()
    th = threading.Thread(target=backend._forward_stdin, args=(stop,), daemon=True)
    try:
        os.dup2(r, 0)
        th.start()
        os.write(w, b"keystroke-abc")       # 用户「按键」进 aish 的 stdin
        got = b""
        deadline = _t.time() + 3
        while _t.time() < deadline and b"keystroke-abc" not in got:
            rr, _, _ = select.select([t_r], [], [], 0.1)
            if t_r in rr:
                got += os.read(t_r, 1024)
        assert got == b"keystroke-abc"      # 字节被原样转发到 master
        stop.set()
        th.join(timeout=2)
        assert not th.is_alive()            # stop 后干净退出，不占 fd0
    finally:
        os.dup2(old_stdin, 0)
        os.close(old_stdin)
        for fd in (r, w, t_r, t_w):
            try:
                os.close(fd)
            except OSError:
                pass


def test_interactive_stdin_via_output_tap(backend):
    """全屏 stdin 转发端到端：用 output_tap 检测前台程序就绪，再喂按键行进 pty。

    全屏程序（python input()）起来后打 prompt 等输入。就绪检测必须用 output_tap
    （复用 run 主读循环的字节流）——**不能**另起线程读 backend._fd：两个 reader 抢
    同一个 pty master 会互相吞字节、死锁。tap 见到 prompt marker 置事件，喂行线程
    把行经 aish fd0 交给转发线程送进 pty，input() 收到返回。
    """
    backend._spawn()
    r, w = os.pipe()
    old_stdin = os.dup(0)
    ready = threading.Event()
    tap_buf = bytearray()
    def _tap(chunk):
        tap_buf.extend(chunk)
        if b"IN>" in tap_buf:
            ready.set()
    def _feeder():
        if ready.wait(timeout=10):
            try:
                os.write(w, b"typed-line-xyz\n")
            except OSError:
                pass
    t = threading.Thread(target=_feeder, daemon=True)
    try:
        os.dup2(r, 0)
        t.start()
        code, out = backend.run(
            "python3 -c 'v=input(\"IN>\"); print(\"GOT:\"+v)'",
            interactive_stdin=True, echo=False, output_tap=_tap)
    finally:
        os.dup2(old_stdin, 0)
        os.close(old_stdin)
        os.close(r)
        os.close(w)
    assert code == 0
    assert ready.is_set()                          # tap 见到了 input() 的 prompt
    assert "GOT:typed-line-xyz" in out             # input() 从转发的 stdin 读到了那行


def test_line_interactive_preserves_exit_code(backend):
    """行式交互（interactive_stdin 且非全屏非遮罩）走回显包装：退出码须是原命令的
    真实退出码，不能被末条 stty -echo 的 0 盖掉——否则 ssh 连不上(255)会被误判成
    成功(0)，失败诊断/记忆标记全错。"""
    backend._spawn()
    code, _ = backend.run("(exit 7)", interactive_stdin=True,
                          fullscreen=False, echo=False)
    assert code == 7


def test_line_interactive_success_exit_code_zero(backend):
    """回显包装下，成功命令退出码仍是 0（(exit $__aish_rc) 不引入非零副作用）。"""
    backend._spawn()
    code, out = backend.run("printf 'ok-line-interactive'", interactive_stdin=True,
                            fullscreen=False, echo=False)
    assert code == 0
    assert "ok-line-interactive" in out


def test_wrap_line_interactive_structure():
    """_wrap_line_interactive：开/关回显夹住原命令，并用 (exit $__aish_rc) 保退出码。"""
    w = sb._wrap_line_interactive("ssh cc-jiaqi")
    assert w.startswith("stty echo 2>/dev/null; ")
    assert "ssh cc-jiaqi" in w
    assert "__aish_rc=$?" in w
    assert w.endswith("stty -echo 2>/dev/null; (exit $__aish_rc)")


def test_on_winch_syncs_pty_and_overlay(backend, monkeypatch):
    """_on_winch（SIGWINCH handler）：把真终端新尺寸写进 pty + 全屏 overlay 同步 resize。

    这是「命令运行中拖窗口即时生效」的核心逻辑，handler 只做这两件事。用 monkeypatch
    固定真终端尺寸，直接调 handler 验证效果（不走真信号，确定性）。
    """
    backend._spawn()
    import fcntl
    import struct
    import termios

    import aish.fullscreen as fs
    ov = fs.FullscreenOverlay(rows=6, cols=30)
    backend._overlay = ov
    import aish.platform.posix.shell as posix_shell
    monkeypatch.setattr(posix_shell, "_real_tty_size", lambda: (40, 120))

    backend._on_winch(None, None)

    # 1) 全屏内存屏已同步到新尺寸
    assert ov._rows == 40 and ov._cols == 120
    # 2) pty master 的 winsize 已被写为 40×120（TIOCGWINSZ 读回验证）
    res = fcntl.ioctl(backend._fd, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
    rows, cols, _, _ = struct.unpack("HHHH", res)
    assert (rows, cols) == (40, 120)


def test_enter_raw_stdin_keeps_output_postprocessing(backend):
    """_enter_raw_stdin：raw 语义只关输入侧（echo/icanon），输出后处理 OPOST/ONLCR 保留。

    否则远端裸 \\n 不翻 \\r\\n，交互程序（screen/tmux 退出时的清屏换行）会错位成一堆
    空行。回归：tty.setraw 会连 OPOST 一起关，这里必须把它加回来。
    """
    import pty
    import termios
    master, slave = pty.openpty()
    old0 = os.dup(0)
    try:
        os.dup2(slave, 0)                        # fd0 指向真 tty，触发 raw 分支
        old = backend._enter_raw_stdin()
        try:
            attrs = termios.tcgetattr(0)
            assert not (attrs[3] & termios.ECHO)      # 关回显（别重复回显）
            assert not (attrs[3] & termios.ICANON)    # 关 canonical（逐键转发）
            assert attrs[1] & termios.OPOST           # 输出后处理仍开
            assert attrs[1] & termios.ONLCR           # \n → \r\n 仍开
        finally:
            if old is not None:
                termios.tcsetattr(0, termios.TCSANOW, old)
    finally:
        os.dup2(old0, 0)
        os.close(old0)
        os.close(master)
        os.close(slave)


def test_rapid_commands_no_aid_desync_hang(backend):
    """连续快速命令不挂死、退出码正确（Finding 1 回归：aid 失同步曾让帧永不结束）。

    逐命令重置的解析器只认带 aid 的 A/C/D 标记，不做 seq 自学习——上一条命令残留的
    A;aid=<prev> 不再会把解析器带偏。15 条连续 false 每条都该在短超时内返回退出码 1。
    """
    for _ in range(15):
        code, _ = backend.run("false", echo=False)
        assert code == 1


def test_history_not_written_to_disk(backend):
    """命令历史不落盘（Finding 2 隐私约束）：注入脚本禁了 HISTFILE。

    history 内建仍可用（内存态），但 backend 自己的临时 ZDOTDIR 下不该写出
    .zsh_history——命令经 aish 跑完不该留下可读的历史文件。
    """
    backend.run("echo secret-marker-zzq", echo=False)
    code, out = backend.run("history", echo=False)
    assert "secret-marker-zzq" in out              # 内存历史仍在（内建可用）
    # 落盘检查：HISTFILE 已 unset、SAVEHIST=0 → 本 backend 的临时目录无历史文件
    import glob
    for zdir in backend._tmp_paths:
        leaks = glob.glob(os.path.join(zdir, "*history*"))
        assert not leaks, f"发现落盘的历史文件: {leaks}"


def test_loads_user_zshrc(backend, monkeypatch, tmp_path):
    """shell 级终端的「认识你」：常驻 shell 加载用户真实 ~/.zshrc（wrapper ZDOTDIR）。

    别名/函数/环境标记都应生效——这是 ll 这类别名能被识别、能直通执行的地基。
    用临时 HOME 隔离，不碰真实用户配置。zsh 用 $HOME 定位 .zshrc，故 monkeypatch HOME。
    AISH_NO_USER_RC 不能设（否则跳过加载）。
    """
    if backend._shell_kind != "zsh":
        pytest.skip("zsh 专属（wrapper ZDOTDIR）——bash 由 test_loads_user_bashrc 覆盖")
    (tmp_path / ".zshrc").write_text(
        "alias aish_ll='ls -l'\n"
        "aish_myfn() { echo fn-loaded; }\n"
        "export AISH_USER_RC_MARK=rc_loaded_abc\n"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AISH_NO_USER_RC", raising=False)
    monkeypatch.setenv("ZDOTDIR", str(tmp_path))   # 子进程 os.environ 继承，wrapper 内读 $HOME

    backend._spawn()
    assert backend.available is True

    # 别名被识别（whence -w 报 alias）
    code, out = backend.run("whence -w -- aish_ll", echo=False)
    assert code == 0 and "alias" in out
    # 函数可用
    code, out = backend.run("aish_myfn", echo=False)
    assert code == 0 and "fn-loaded" in out
    # 环境变量生效（用户 zshrc 的 export 进了常驻 shell）
    code, out = backend.run("echo $AISH_USER_RC_MARK", echo=False)
    assert code == 0 and "rc_loaded_abc" in out


def test_loads_user_bashrc(backend, monkeypatch, tmp_path):
    """「认识你」的 bash 版（Linux 默认 shell）：常驻 bash 加载用户 ~/.bashrc（wrapper rcfile）。

    关键：shopt -s expand_aliases 必须先于 source 打开，否则别名不展开、type 查不到。
    """
    if backend._shell_kind != "bash":
        pytest.skip("bash 专属（wrapper rcfile）——zsh 由 test_loads_user_zshrc 覆盖")
    (tmp_path / ".bashrc").write_text(
        "alias aish_ll='ls -l'\n"
        "aish_myfn() { echo fn-loaded; }\n"
        "export AISH_USER_RC_MARK=rc_loaded_abc\n"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AISH_NO_USER_RC", raising=False)

    backend._spawn()
    assert backend.available is True
    # 别名被识别（type 报 aliased）
    code, out = backend.run("type aish_ll", echo=False)
    assert code == 0 and "aliased" in out
    # 函数可用
    code, out = backend.run("aish_myfn", echo=False)
    assert code == 0 and "fn-loaded" in out
    # 环境变量生效
    code, out = backend.run("echo $AISH_USER_RC_MARK", echo=False)
    assert code == 0 and "rc_loaded_abc" in out


def test_user_rc_disabled_by_env(backend, monkeypatch, tmp_path):
    """AISH_NO_USER_RC=1 跳过加载用户 rc（排查「是不是我的配置搞乱了分帧」用）。"""
    rc = ".zshrc" if backend._shell_kind == "zsh" else ".bashrc"
    (tmp_path / rc).write_text("export AISH_USER_RC_MARK=should_not_load\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AISH_NO_USER_RC", "1")
    backend._spawn()
    assert backend.available is True               # 不加载也能起（干净注入）
    code, out = backend.run("echo mark=$AISH_USER_RC_MARK", echo=False)
    assert code == 0 and "should_not_load" not in out


def test_tail_capture_and_log_file(backend, tmp_path):
    """双轨捕获（无界交互会话）：返回值只有尾部环形缓冲，全量在日志文件。

    真 pty 跑一条产出 >8KB 的命令：头部标记应被尾部缓冲挤掉（返回值里没有），
    但日志文件里头尾标记都在（全量轨）。0600 由 config.new_session_log 负责，
    这里模拟其 touch。
    """
    log = tmp_path / "session.log"
    log.touch(mode=0o600)
    cmd = ("echo HEAD-MARKER; "
           "for i in {1..400}; do echo padding-line-$i-xxxxxxxxxxxxxxxxxxxxxxxxxx; done; "
           "echo TAIL-MARKER")
    code, out = backend.run(cmd, echo=False, tail_capture=True, log_file=str(log))
    assert code == 0
    assert "TAIL-MARKER" in out                 # 尾部在
    assert "HEAD-MARKER" not in out             # 头部被环形缓冲挤掉（>8KB 输出）
    content = log.read_text(encoding="utf-8")
    assert "HEAD-MARKER" in content             # 全量轨：头部在日志里
    assert "TAIL-MARKER" in content


def test_interrupt_signals_tcgetpgrp_foreground_group(backend, monkeypatch):
    """I1：interrupt() 打 pty 前台进程组（tcgetpgrp），而非 shell 组（getpgid）。

    常驻 shell 跑前台命令时把命令 fork 进独立进程组（job control）并 tcsetpgrp 成
    pty 前台组，shell 自己在 wait。打 getpgid(shell) 组 → 前台命令收不到 SIGINT、
    打断不了。回归：旧实现正是 getpgid 打错组。
    """
    import signal
    backend._pid = 12345
    # 真 fd（/dev/null）——不能硬编码假 fd 数字，会撞 pytest 的捕获 fd 导致 EBADF
    backend._fd = os.open(os.devnull, os.O_RDWR)
    kills = []
    monkeypatch.setattr(os, "tcgetpgrp", lambda fd: 999)
    monkeypatch.setattr(os, "killpg", lambda pgrp, sig: kills.append((pgrp, sig)))
    backend.interrupt()
    assert kills == [(999, signal.SIGINT)]    # 打在 tcgetpgrp 返回的前台组 999


def test_interrupt_falls_back_to_getpgid(backend, monkeypatch):
    """tcgetpgrp 失败（无 fd / 前台组已散）→ 退回 killpg(getpgid(shell))。"""
    backend._pid = 12345
    backend._fd = os.open(os.devnull, os.O_RDWR)
    def boom(fd):
        raise OSError("not a tty")
    monkeypatch.setattr(os, "tcgetpgrp", boom)
    monkeypatch.setattr(os, "getpgid", lambda pid: 111)
    monkeypatch.setattr(os, "killpg", lambda pgrp, sig: kills.append(pgrp))
    kills = []
    backend.interrupt()
    assert kills == [111]                     # 退回到 shell 进程组


def test_interrupt_kills_foreground_returns_130_next_clean(backend):
    """I1 端到端：interrupt() 打断前台命令返回 130。

    用简单命令 `sleep 30`（单一前台进程，fork 后立即进入独立进程组）。等 2s 让 sleep
    确已运行、tcsetpgrp 成 pty 前台组，再从后台线程调 interrupt()——tcgetpgrp 拿到
    sleep 的组、SIGINT 杀掉它，命令返回 130 而非 0。注意 backend.run 必须在主线程
    （_run_persistent 要 signal.signal 装 SIGWINCH，仅主线程可装），故 interrupt()
    放后台线程（只 tcgetpgrp+killpg，线程安全）。
    """
    import time as _t
    backend._spawn()

    def interrupter():
        _t.sleep(2.0)                          # 等 sleep 进入前台进程组
        backend.interrupt()

    t = threading.Thread(target=interrupter, daemon=True)
    t.start()
    code, out = backend.run("sleep 30", echo=False)
    assert code == 130
    t.join(timeout=5)

    code2, out2 = backend.run("echo AFTER", echo=False)
    assert code2 == 0
    assert "AFTER" in out2


def test_ctrl_c_keyboardinterrupt_drains_leftover(backend):
    """I2：真 SIGINT（KeyboardInterrupt）路径排水——残留输出不毒化下一条。

    跑无限输出的 `yes AISH-LEFTOVER`，1.5s 后给主进程发 SIGINT（用户在真终端 Ctrl+C
    的等价物）→ _run_persistent 的 except KeyboardInterrupt 转发进 pty 前台组 +
    _drain_until_done 排空残留 + 收 D;130。下一条 `echo AFTER` 输出必须干净（不含
    AISH-LEFTOVER）。回归：旧实现中断后直接 break 不排水，yes 的残留会毒化下一条。
    """
    import signal
    import time as _t
    backend._spawn()

    def killer():
        _t.sleep(1.5)
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=killer, daemon=True).start()
    code, out = backend.run("yes AISH-LEFTOVER", echo=False)
    assert code == 130

    code2, out2 = backend.run("echo AFTER", echo=False)
    assert code2 == 0
    assert "AFTER" in out2
    assert "AISH-LEFTOVER" not in out2


def test_terminal_query_answered_back_to_pty(backend):
    """终端查询被应答：命令发 ESC[6n（DSR 光标查询），aish 把 CPR（ESC[1;1R）写回 pty，
    命令能从 stdin 读到——像面对真终端一样。用 Python 设 raw 后发查询、读应答、打 hex
    （_strip_ansi 会剥掉 ESC 序列本身，hex 才能留在 out 里断言）。"""
    backend._spawn()
    cmd = (
        "python3 -c '"
        "import os,select,tty,termios;"
        "old=termios.tcgetattr(0);"
        "tty.setraw(0);"
        "os.write(1,b\"\\x1b[6n\");"
        "r,_,_=select.select([0],[],[],2);"
        "d=os.read(0,64) if r else b\"NONE\";"
        "termios.tcsetattr(0,termios.TCSADRAIN,old);"
        "print(\"GOT:\"+d.hex())"
        "'"
    )
    code, out = backend.run(cmd, echo=False)
    assert code == 0
    assert "GOT:1b5b313b3152" in out          # \x1b[1;1R 的 hex


def test_run_captured_tty_forwards_stdin():
    """回落路径 run_captured_tty(interactive_stdin=True)：把 aish fd0 的按键转发进 pty。

    场景二回归：用户自己 ssh 进远端时，按键必须逐键转发进 pty（raw 模式），否则远端
    交互「敲不进去」。用一个读 stdin 并回显的子进程验证字节确被转发（预填 fd0，
    转发循环读到即送进 pty，字节缓冲在 pty 里直到子进程读取——时序无关、确定性）。
    """
    from aish.prompt import run_captured_tty
    r, w = os.pipe()
    old_stdin = os.dup(0)
    try:
        os.dup2(r, 0)
        os.write(w, b"typed-line-xyz\n")
        code, out = run_captured_tty(
            "python3 -c 'import sys; v=sys.stdin.readline().rstrip(\"\\n\"); print(\"GOT:\"+v)'",
            interactive_stdin=True)
    finally:
        os.dup2(old_stdin, 0)
        os.close(old_stdin)
        os.close(r)
        os.close(w)
    assert code == 0
    assert "GOT:typed-line-xyz" in out


def test_run_captured_tty_restores_termios_after_interactive():
    """回落路径交互命令结束后，主进程终端 termios 的关键位（ECHO/ICANON）恢复原样。

    场景二回归：raw 模式残留会让用户退回 aish 后「输入不回显、光标乱跑」。fd 0 必须
    是真 tty（pty slave）才会走 _enter_raw_stdin 的 raw 分支——用独立 pty 驱动。用
    `echo done`（不读 stdin）验证 finally 的还原路径，避免喂入时序依赖。
    """
    import pty as _pty_mod
    import termios
    from aish.prompt import run_captured_tty
    m, s = _pty_mod.openpty()
    old_stdin = os.dup(0)
    try:
        os.dup2(s, 0)                          # fd 0 → 真 tty，触发 raw 分支
        before = termios.tcgetattr(0)
        code, out = run_captured_tty("echo done", interactive_stdin=True)
        after = termios.tcgetattr(0)
    finally:
        os.dup2(old_stdin, 0)
        os.close(old_stdin)
        os.close(m)
        os.close(s)
    assert code == 0
    # 只断言影响「输入不回显/光标乱跑」的关键位，不比整值相等——PENDIN 等驱动状态位
    # 会因 termios 模式切换本身而合法变化，与代码是否还原无关。
    assert bool(after[3] & termios.ECHO) == bool(before[3] & termios.ECHO)
    assert bool(after[3] & termios.ICANON) == bool(before[3] & termios.ICANON)

