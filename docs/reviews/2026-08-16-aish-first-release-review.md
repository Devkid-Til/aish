# aish 首次发行前对抗式评审报告 — r1

**评审日期**：2026-08-16
**评审范围**：整个项目（8429 行 Python + 平台层 + 文档），HEAD `d8d6977`
**评审方式**：adversarial-review skill（4 路独立冷启动 subagent：架构分层 / 包管理与路由 / shell 后端与终端 / AI 编排与持久化），主会话逐条核对 file:line 与命令输出

## Executive Summary

方向是对的——单行为 ABC、纯逻辑 OscParser、数据驱动的包管理器、有界的 agentic loop、补全缓存自愈，这些都经核实无误。但存在 **5 个 Critical + 一批 Important**，且已剔除 1 个误报（shell 后端 bytes/str 为类型注解误导、非运行时 bug）。**结论：不通过，修完 Critical 再进 r2，暂不打 v0.1.0。**

## Strengths

- **[S1] 数据驱动的包管理器** — `executor.py` 无 `sys.platform` 泄漏，winget/brew/apt 差异全在 `packages.py` 的 `argv`+`match` 数据里。
- **[S2] 0 字节 alias 机制级判断** — `appexec.py` 读 reparse point 判 Redirector，正确区分真 winget 与 Store 桩，无需白名单。
- **[S3] search-first 重排序布尔语义等价** — 先 search 后 list 与旧序产出相同，且 `agent.py` 三处 `is_pkg_installed` 兜底。
- **[S4] OscParser 纯逻辑分层清晰** — 字节拆分与帧语义分离、跨 read 边界有专门处理，POSIX/Windows 共用。
- **[S5] agentic loop 有界可证无死循环** — `max_actions` 硬上限 + 失败重试刹车（逐字同串 + 换旗标变体）。
- **[S6] `_post` HTTP 层工程到位** — 显式 utf-8、状态码分离、双重超时、错误统一转 `LLMError`。
- **[S7] 补全缓存失效+自愈、Ctrl+C 三层状态机、`remove_last_history` 对 prompt_toolkit 内部结构逆向正确**。

## Issues

### Critical (Must Fix)

- **[C1] 枚举失败把 `None` 落盘并被跨会话永久信任，打穿「已装检测」层** — `executor.py:668/629/680-682/728`
  - **表现**：`_enumerate_installed` 超时/OSError 时 `_INSTALLED_ENUM_CACHE[key]=None` → `_save` 落盘 `{key:null}` → `_load` 读回 `{key:None}`（保留）→ `init_installed_cache` 见非空 dict 就 trust 不再重枚举 → `is_pkg_installed` 的 `out=None` 被跳过 → **永远 False**。
  - **为什么 Critical**：一次 `winget list` 超时就把「已装检测」整层打穿且跨会话持久（磁盘文件不因 `_clear_pkg_caches` 删除）。已装的 ffmpeg 被判「可装」→ 重复弹安装。已实测复现。
  - **修复方向**：`None` 语义是「枚举失败」非「空结果」——读/写盘丢弃 None，让下次重枚举。

- **[C2] 历史归档明文存命令+输出、重启回灌 LLM（密钥通路）** — `memory.py:257-275`、`config.py:462-471`、`input.py:81`
  - **表现**：全仓 `redact(` 只在 `input.py:81`（命令历史 ↑）一处；而 `_archive` 把 `turn.command` + `full_output` **未脱敏**直写 `history-*.jsonl`，重启 `warm_from_archive` 原样回灌 LLM。
  - **为什么 Critical**：`git push https://ghp_xxx@…`、`AWS_SECRET_ACCESS_KEY=…` 的明文落盘且跨会话喂给模型。安全漏洞。
  - **修复方向**：`_archive`/`append_history` 写盘前过 `redact()`。

- **[C3] 单条模式 `aish <cmd>` 从不传递退出码，失败也返回 0** — `cli.py:198`、`agent.py:607-608`
  - **表现**：`handle_input` 声明 `-> None`，`main` 丢弃返回值；全仓仅 `cli.py:194/204` 有 `sys.exit`。`aish nonexistent_cmd` 打印错误但退出码 0。
  - **为什么 Critical**：shell 工具契约级 bug——脚本 `aish make && echo ok` 永远走 `echo ok`，CI 步骤永远「成功」。
  - **修复方向**：`handle_input` 返回退出码，`main` 单条分支 `sys.exit(code)`。

- **[C4] 非 UTF-8 / 截断的 `cmd_index.json` 让补全永久崩溃且不自愈** — `completion.py:156-157`
  - **表现**：`read_text(utf-8)` 抛 `UnicodeDecodeError`（`ValueError` 子类），而 `except (OSError, json.JSONDecodeError)` 接不住它 → 每次 Tab 都抛，走不到「回退真扫」。写侧 `ensure_ascii=False` 非原子直写，非 ASCII 命令名 + 写入中断即可制造坏缓存。
  - **为什么 Critical**：崩溃且不自愈，用户只能手动删 `~/.config/aish/cmd_index.json`。
  - **修复方向**：读侧 `except (OSError, ValueError)`，写侧同源 `except (OSError, UnicodeError)` + 原子化。

- **[C5] agentic loop 每轮重注入原始 text，与 history 末尾构成连续 user 消息** — `llm.py:320`、`agent.py:802/894`
  - **表现**：`_translate_anthropic` 组装 `messages=[*(history), {"role":"user","content":text}]`；loop 里每次 `interpret(text, history=history)`，LOOK 后 history 末尾恒为 user → 连续两条 user。
  - **为什么 Critical**：代码自己的注释写明 Anthropic `/v1/messages` 要求 user/assistant 严格交替，连续 user 返回 400；`_merge_adjacent_same_role` 只在 `to_messages()` 内生效、不覆盖 live history 边界。即便 API 放宽，原始问题也每轮动作后重复回灌、token 浪费。
  - **修复方向**：进 loop 前把 text 并入 history，之后 interpret 只传 history；或 `_chat` 内统一过 `_merge_adjacent_same_role`。

### Important (Should Fix)

- **[I1] POSIX Ctrl+C 返回 0 且 `interrupt()` 打错进程组** — `posix/shell.py:562-577/688-698`
  - 中断返回 `exit_code or 0`（=0，Windows 已返回 130）；`killpg(getpgid(self._pid))` 拿到的是 shell 组而非前台命令组（job control 下命令在独立进程组）→ SIGINT 发给后台 shell、前台命令收不到。应 `tcgetpgrp(self._fd)`。
- **[I2] 中断/deadline 路径不排空 pty，残留输出毒化下一条** — `posix/shell.py:558-564`（**用户已实测**：`gh` 被 Ctrl+C 打断后，敲 `tar` 却显示 `gh` 的 usage）。
- **[I3] winget/scoop `check` 无锚点子串匹配，命中表头/「No package found」文案 → 把不存在的词误判「仓库里有」** — `executor.py:798-800`、`packages.py:20`。
- **[I4] 基础设施绕过 facade 直接 import 平台子模块** — `executor.py:20-30`、`router.py:20-27`、`cli.py:27`。含 `missing_command_windows` 在 POSIX 上也无条件先跑。违反「新增平台=注册 facade」承诺。
- **[I5] 单次模式 `aish <cmd>` 不初始化已装缓存** — `cli.py:92-93` 只在 `repl()` 调 `init_installed_cache`，单次路径 `is_pkg_installed` 读空缓存恒 False（与 C1 同根）。
- **[I6] `mask_output` 只遮显示不遮捕获** — 密码字节仍进 `events["output"]` 喂给模型。
- **[I7] `aid` 解析却从不校验** — `osc.py:218-226` 只做 presence 检查，`_seq` 死变量；命令输出里的伪造 `D;0;aid=1` 会提前关帧。
- **[I8] `run_captured` 回落链可能二次执行命令** — `executor.py:514-520` 任一 `except Exception: pass` 后重跑同一条；命令副作用发生后若后处理抛异常被吞 → `rm -rf`/`git commit` 再执行一遍。
- **[I9] api_key 经 curl argv 传递，进程列表可见** — `llm.py:168-176`。
- **[I10] `detect_pkg_manager` 用裸 `shutil.which`（非 `which_real`），0 字节 alias 加固不对称** — `executor.py:578`。
- **[I11] 其余**：deadline 中断返回 0、Windows `_forward_stdin` 阻塞读线程泄漏、补全指纹漏 `chmod +x`/读进程 PATH、手动 Ollama 每次启动丢失、退出「再见 👋」非 UTF-8 崩、历史文件无上限、连续两次 Ctrl+C 清不掉半截输入、LOOK 输出无截断回喂、config 非原子写、测试假 pass（`test_installable_false_when_pkg_installed_but_cmd_not_on_path` 未 mock `detect_pkg_manager`）。

### 用户新增（review 期间实测报出，一并修）

- **[U1] `^[[28;1R` 仍显示** — 之前的 DSR 修复加在 osc.py（pty 输出流），但该响应来自 prompt_toolkit 光标查询（真终端 stdin/stdout），修错了层。
- **[U2] `tar` 显示 `gh` 输出** — 即 I2 的实测表现。

### Minor (Nice to Have)

类型注解 drift（`_read -> bytes` 实为 str、ABC `run` 签名漏 `output_tap`）、`_text_cache` 永不失效、`_INSTALLABLE_CACHE` 瞬态失败无 TTL、三个缓存 dict 无锁、`provided` 数据缺口（apk/Windows 无）、macOS brew bindirs 硬编码、`detect_pkg_manager` 只返回首个、OSC7 UNC 路径得空、Windows `_reader_loop` 无背压、文档与实现不一致（base.py 仍描述五 ABC、context.py 描述 Get-AppxPackage 实为 Redirector 子串）。

## Recommendations

1. **修复顺序**：C1 → C2（安全）→ C3 → C4 → C5 → I1/I2（中断链路，用户已踩）→ I3 → 其余 Important。
2. C1 与 I5 同根（缓存初始化/失败语义），一起理顺；C4 读写两侧同根，一起改。
3. 修完 Critical 后进 **r2 回归**：重点验「枚举失败后二次启动正确重枚举」「多步 agentic 不再连续 user」「归档脱敏」「单条模式退出码」「非 UTF-8 缓存重建」。

## Assessment

**结论：不通过（需修 5 项 Critical 后进 r2）**

核心架构与正常路径是扎实的，但存在 5 个实锤缺陷（含 1 个安全漏洞 C2、1 个 shell 契约级 bug C3、1 个跨会话缓存穿透 C1、1 个不自愈崩溃 C4、1 个 prompt 组装结构性缺陷 C5），以及一个用户已实测踩中的中断链路问题（I1+I2）。**当前不满足发行条件。**

**下一步**：
- [ ] 修复 Critical C1-C5
- [ ] 修复 Important I1-I3（优先）
- [ ] 回归验证后进 r2 评审

---
_Report generated by adversarial-review skill_
