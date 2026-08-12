"""真人场景冒烟：驱动常驻 shell 后端走一遍典型用户操作，逐项断言。

这不是单测（不用 pytest fixture/隔离），而是贴近真实 REPL 后端行为的端到端冒烟：
cd 持久且提示符跟随、history 真实、颜色保留、全屏 stdin 转发、Ctrl+C、退出码、
CJK、错误命令。直接跑：.venv/bin/python scripts/realworld_smoke.py
退出码 0 = 全过；非 0 = 有失败项（打印详情）。
"""

from __future__ import annotations

import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aish.shell_backend as sb

PASS, FAIL = "✅", "❌"
_failures = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{PASS if ok else FAIL}  {name}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        _failures.append(name)


def main() -> int:
    b = sb.ShellBackend()
    try:
        b._spawn()
        check("后端握手 available", b.available, f"shell_kind={b._shell_kind}")

        # 1. 普通命令 + 退出码
        code, out = b.run("echo hello-smoke", echo=False)
        check("echo 输出", code == 0 and "hello-smoke" in out, f"code={code} out={out!r}")
        code, _ = b.run("false", echo=False)
        check("false→退出码1", code == 1, f"code={code}")
        code, _ = b.run("aish-no-such-cmd-zzz", echo=False)
        check("未装命令→127", code == 127, f"code={code}")

        # 2. cd 跨命令持久 + backend.cwd 经 OSC7 跟随
        b.run("cd /tmp", echo=False)
        code, out = b.run("pwd", echo=False)
        check("cd 跨命令持久", code == 0 and out.strip() == "/tmp", f"pwd={out!r}")
        b.run("true", echo=False)   # 再触发一次 precmd 让 OSC7 发出
        check("OSC7 读回 cwd", b.cwd == "/tmp", f"cwd={b.cwd!r}")

        # 3. history 是 shell 真实历史
        b.run("echo smoke-marker-123", echo=False)
        code, out = b.run("history", echo=False)
        check("history 真实", code == 0 and "smoke-marker-123" in out, f"out尾={out[-80:]!r}")

        # 4. 颜色：命令 isatty→上色（返回值剥 ANSI，但回显路径带色）。
        #    间接验证：printf 颜色码在捕获里被剥成纯文本。
        code, out = b.run("printf '\\033[31mRED\\033[0m\\n'", echo=False)
        check("输出剥 ANSI", code == 0 and out.strip() == "RED", f"out={out!r}")

        # 5. env/alias 跨命令持久
        b.run("export SMOKE_V=val9", echo=False)
        code, out = b.run("echo $SMOKE_V", echo=False)
        check("env 变量持久", code == 0 and "val9" in out, f"out={out!r}")

        # 6. CJK 输入/输出
        code, out = b.run("echo 中文目录测试", echo=False)
        check("CJK 输出", code == 0 and "中文目录测试" in out, f"out={out!r}")

        # 7. 全屏 stdin 转发：把一行「按键」经 aish fd0 → 转发线程 → pty，前台程序收到。
        #    用 python input() 模拟全屏程序等输入。就绪检测用 output_tap（复用主循环字节流，
        #    不另起线程读 pty——两个 reader 抢同一 master 会死锁）：tap 见 input() 的 prompt
        #    marker 就置事件，喂行线程等到事件再把行经 fd0 交给转发线程送进 pty。
        r, w = os.pipe()
        old_stdin = os.dup(0)
        ready = threading.Event()
        tap_buf = bytearray()
        def _tap(chunk: bytes):
            tap_buf.extend(chunk)
            if b"IN>" in tap_buf:
                ready.set()
        def _feeder():
            if ready.wait(timeout=10):       # 等 input() 真在等输入才喂
                try:
                    os.write(w, "smoke-按键行\n".encode())
                except OSError:
                    pass
        t = threading.Thread(target=_feeder, daemon=True)
        try:
            os.dup2(r, 0)
            t.start()
            code, out = b.run("python3 -c 'v=input(\"IN>\"); print(\"GOT:\"+v)'",
                              interactive_stdin=True, echo=False, output_tap=_tap)
        finally:
            os.dup2(old_stdin, 0)
            os.close(old_stdin); os.close(r); os.close(w)
        check("全屏 stdin 转发", code == 0 and "GOT:smoke-按键行" in out,
              f"code={code} out={out!r} ready={ready.is_set()}")

        # 8. 转发线程干净退出后，下一条命令不受影响
        code, out = b.run("echo after-fullscreen", echo=False)
        check("全屏后下条命令正常", code == 0 and "after-fullscreen" in out, f"out={out!r}")

        # 9. Ctrl+C(\x03) 中断长命令 → 退出码 130（经 pty line discipline→SIGINT→D;130）
        import signal as _sig
        def _send_intr():
            time.sleep(0.4)
            try:
                os.write(b._fd, b"\x03")
            except OSError:
                pass
        it = threading.Thread(target=_send_intr, daemon=True)
        it.start()
        code, _ = b.run("sleep 30", echo=False)
        check("Ctrl+C→130", code == 130, f"code={code}")

        # 10. Ctrl+C 后 shell 仍活着、能继续执行
        code, out = b.run("echo still-alive", echo=False)
        check("中断后 shell 仍可用", code == 0 and "still-alive" in out, f"out={out!r}")
    finally:
        b.close()

    print()
    if _failures:
        print(f"{FAIL} {len(_failures)} 项失败：{', '.join(_failures)}")
        return 1
    print(f"{PASS} 全部场景通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
