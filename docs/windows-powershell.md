# aish Windows / PowerShell 移植设计

> 状态：实施中（分支 `feat/windows-powershell`）
> 目标：完全对标 macOS/Ubuntu 的 PowerShell 版 aish（常驻真 shell「认识你」+ OSC 分帧 + 三层路由 + 安装引导 + 记忆 + 诊断 + 风险分级 + 全屏/密码遮罩）。

## 范围决策（已确认）

- 依赖：**引入 `pywinpty`**（Windows-only ConPTY 库，`sys_platform == "win32"` 条件依赖）。
- 节奏：**一步到位**做常驻 shell（不做 v1 无状态中间态）。
- PowerShell：**只支持 pwsh 7+**（PSReadLine 2.2+ 的 `AddToHistoryHandler` 可用）。

## 技术底座

| POSIX 现状 | Windows 等价物 |
|-----------|---------------|
| `pty.fork()` + `os.execvp(zsh/bash)` | `pywinpty.PtyProcess.spawn(["pwsh","-NoLogo","-NoExit",...], dimensions=(rows,cols))` |
| `termios`/`fcntl`（winsize）+ `SIGWINCH` | `pywinpty` 的 `setwinsize()` + 轮询 `os.get_terminal_size` |
| `select.select([fd])` | `pywinpty` 自带读接口（阻塞 read / 线程） |
| `stty -echo`（压命令回显） | 见「回显抑制」 |
| `os.killpg`/`waitpid` | `PtyProcess.terminate(force=True)` / `isalive()` |
| zsh/bash 注入脚本 + OSC 133 | PowerShell 临时 profile 注入 + `prompt`/`AddToHistoryHandler` |

## WindowsShellBackend 设计

### 常驻 pwsh 注入 profile（写在临时 `.ps1`，spawn 时 `-Command . '<tmp>'` 引导）

```powershell
# 1. 「认识你」：dot-source 用户真实 profile（先加载，注入在后压掉干扰）
foreach ($p in @($PROFILE.AllUsersAllHosts, $PROFILE.CurrentUserAllHosts, $PROFILE.CurrentUserCurrentHost)) {
    if (Test-Path $p) { . $p }
}

# 2. 压掉默认提示符 / 历史落盘
function global:prompt { "" }          # aish 自己画提示符
$global:__aish_seq = 0
$global:__aish_last_code = 0

# 3. 退出码收敛：PowerShell 无 POSIX 统一 $?。优先级 $LASTEXITCODE（原生 exe）→ $?（bool）→ 0
function global:__aish_exit_code {
    # 必须第一个语句就读 $?，否则被本函数内部语句重置
    if ($global:LASTEXITCODE -ne $null) { return [int]$global:LASTEXITCODE }
    if ($?) { return 0 } else { return 1 }
}

# 4. precmd 等价（命令结束后、打印提示符前）：D + OSC7 + A
function global:prompt {
    $code = __aish_exit_code
    Write-Host -NoNewline "`e]133;D;$code;aid=$global:__aish_seq`a"
    Write-Host -NoNewline "`e]7;file://$env:COMPUTERNAME$($PWD.Path)`a"
    Write-Host -NoNewline "`e]133;A;aid=$global:__aish_seq`a"
    return ""
}

# 5. preexec 等价（命令提交时、执行前）：C 标记。PSReadLine 2.2+ 的 AddToHistoryHandler
Set-PSReadLineOption -AddToHistoryHandler {
    param($line)
    $global:__aish_seq++
    Write-Host -NoNewline "`e]133;C;aid=$global:__aish_seq`a"
    return $true
}
```

### 回显抑制（实测修正）

POSIX 用 `stty -echo` 压掉命令回显。Windows 上 PSReadLine 会把 aish 写入 ConPTY 的字节
当按键、逐字符重绘回显（带光标移动 ANSI），夹在两次 `C` 标记之间（`AddToHistoryHandler`
首条命令会多触发一次）。

实测生效的解法：**OscParser 在 `C` 标记发 `output_start` 事件，Windows 端据此重置捕获**。
回显在第一次 C 之后被捕获，第二次 C 触发重置把它丢弃，真正的输出在最后一次 C 之后进捕获。
另配 `_drain_startup(wait_prompt=True)` 等首个 prompt 标记（A）出现才算启动完成，防初始
`D;aid=0` 漏进握手探测导致提前 `frame_done`。

### pywinpty 3.0 str API（实测修正）

`pywinpty>=3.0` 起 `write()` 收 `str`、`read()` 返回 `str`（非 bytes）。原来按 2.x 的
bytes 写法会抛 `TypeError`（非 OSError，未被捕获）→ spawn 静默失败降级 cmd.exe。
故 `write` 一律传 str，`read` 结果不再 `.decode()`。

### resolve_in_shell（三层路由第一层 =「认识你」核心）

zsh `whence -w` / bash `type` → PowerShell `Get-Command`：

```powershell
Get-Command <word> -ErrorAction SilentlyContinue |
    Select-Object -First 1 -ExpandProperty CommandType
```

归一化：`Alias`→alias，`Function`→function，`Cmdlet`→builtin（近似），`Application`/`ExternalScript`→command，`Filter`→function，无→none。常驻 shell 内往返（快，同 POSIX）。`rehash_shell` 对应清 PowerShell 命令发现缓存（或 no-op）。

### 全屏 / 密码遮罩

- 全屏（`FullscreenOverlay`/pyte）跨平台，但 Windows 全屏 TUI 极罕见；保留通路、真机按需降级直泼。
- 密码提示：POSIX 的 sudo/su/doas 在 Windows 无对应；`needs_password_prompt` 首词表保持（少数如 `RunAs` 可后续加），通路保留。

## executor.py 平台分支

### missing_command

POSIX：rc=127 + "command not found"。Windows PowerShell 对未知命令抛 `CommandNotFoundException`、rc=1（非 127）、输出形如 `The term 'xxx' is not recognized as the name of a cmdlet, function, script file, or operable program`。新增 Windows 分支识别 `is not recognized as` / `CommandNotFoundException`。

### 包管理器 `_PKG_MANAGERS` 三条（复用 `match` 输出正则机制）

| 管理器 | install | check（可装？） | installed（已装？） | provided（提供命令？） |
|--------|---------|----------------|--------------------|----------------------|
| winget | `winget install --id {pkg}` | `winget search --id {pkg}`（match 输出） | `winget list --id {pkg}`（match） | 无（id 不透明，靠 LLM） |
| choco | `choco install {pkg}` | `choco search {pkg} --exact`（rc） | `choco list --local-only {pkg}`（rc/match） | `choco list --local-only` + 包名 |
| scoop | `scoop install {pkg}` | `scoop search {pkg}`（match） | `scoop list`（match） | `scoop which {pkg}` / `~/scoop/shims` |

优先级：scoop（用户态、最像 Homebrew）→ winget（Win10/11 自带）→ choco（需管理员）。`detect_pkg_manager` 按 `shutil.which` 探测。

### 风险分级命令集

- `_SAFE_COMMANDS` / `_DANGEROUS_PATTERNS` 加 Windows 形态：`Remove-Item -Recurse -Force`、`del /s /q`、`format`、`diskpart`、`shutdown /s /r`、`Stop-Computer` 等。
- `_SHELL_BUILTINS`（router）+ `_BUILTINS`（completion）加 PowerShell 内建/别名：`dir`/`del`/`copy`/`type`/`move`/`ren`/`rd`/`md`/`Get-*`/`Set-*`/`Write-Output`/`Clear-Host` 等。

## 其它模块

- `context.py`：`collect()` 加 Windows OS（`platform.system()=="Windows"`）、shell 取 `$PSVersionTable`/ComSpec、工具清单加 Windows 项（`python`/`node`/`docker`/`winget`/`scoop`/`choco`）。
- `llm.py`：`_post` 现用 `curl`；Windows 需 curl 兜底（urllib 回退）。
- `config.py`：`os.chmod` 已在 try/except（Windows no-op）；配置目录可选切 `%LOCALAPPDATA%\aish`（暂保持 `~/.config/aish` 跨平台一致）。
- `prompt.py`：`run_captured_tty` 抽 `run_captured_platform` 分派；`_restore_tty` 的 `stty sane` 加 Windows 守卫。

## 安装 install.ps1

镜像 uv 官方 `install.ps1`：`iwr | iex` 装 uv → `uv tool install`（uv 跨平台）；处理 `Set-ExecutionPolicy -Scope Process Bypass` 与用户 PATH。

## CI 与测试

- GitHub Actions 加 `windows-latest` 矩阵。
- POSIX 专属测试（`test_shell_backend_pty.py` 等）加 `@pytest.mark.skipif(sys.platform=="win32")`。
- 新增 Windows 纯逻辑单测（`missing_command`/包管理器模板/风险模型/context），mock `pywinpty` 测 `WindowsShellBackend` 的状态机（不经真 ConPTY）。
- 真机端到端（ConPTY 常驻、回显抑制、全屏）需在 Windows 机器手动 smoke（CI 无 TTY）。

## 风险（按优先级）

1. **退出码语义缺口**：PowerShell 无统一 `$?` → D 标记退出码是「原生码 / 0 / 1」近似，影响 `?` 诊断与记忆标记精度。
2. **回显抑制**：PSReadLine 回显 vs OscParser IN_PROMPT 吞回显的配合，需真机验证（本设计最不确定处）。
3. **winget rc 不可靠**：`winget search/list` 无结果也可能 rc=0 → 靠 `match` 正则。
4. **`select` 不能选非 socket fd** → 换 pywinpty 读接口。
5. **curl 依赖**（`llm.py`）→ urllib 回退。
6. **包名≠命令名**：winget id 不透明，`package_provided_command` 能力受限，靠 LLM 兜底。
