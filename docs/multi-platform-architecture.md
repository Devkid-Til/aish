# aish 多平台架构重构方案

> 状态：方案（待评审）。目标：把「跑得通」升级为「工程化」，支撑 macOS / Ubuntu / Windows / 未来鸿蒙 / 国产 OS 多平台接入。
> 核心原则（用户定调）：**通用逻辑走基础设施层，平台特性走平台特性层。**

## 1. 现状诊断（本地调研）

平台耦合点扫描（`sys.platform` / `os.name` / `pty` / `termios` / `shutil.which` 等）：

| 文件 | 平台耦合 | 性质 |
|------|---------|------|
| `context.py` | 7 处 | OS/shell 识别分支、工具探测 |
| `shell_backend.py` | 6 处 | POSIX pty + OscParser + 底部分派器 |
| `executor.py` | 3 处 | 包管理器、风险模型、missing_command（POSIX/Windows 混） |
| `shell_backend_win.py` | 2 处 | Windows ConPTY（win32 专属文件） |
| `render.py` / `ui.py` | 各 1-2 处 | `/o` pager、VT 处理 |

**已做得好的**：`shell_backend_win.py`（Windows 后端独立文件）、`platform_windows.py`（Windows 命令集独立文件）、`osc.py` 待抽的 OscParser 是纯逻辑。

**问题**：平台差异散落在 `context.py` / `executor.py` / `router.py` 里，`if sys.platform` / `os.name` 散见各处，没有一个清晰的「平台边界」。每加一个平台，得在全代码库里找散落的耦合点。

## 2. 网络调研：行业标准 + 未来平台格局

### 2.1 平台抽象的标准做法

主流 Python 跨平台项目的通用模式是**单一仓库 + 平台抽象层（facade + backend）**：

- [kivy/plyer](https://deepwiki.com/kivy/plyer/2-core-architecture) —— Python 平台抽象的事实标准：一个统一 facade，背后是 Android/iOS/Windows/macOS/Linux 各平台的 backend。
- 六边形架构（ports & adapters）/ 桥接模式 —— 接口 + 多实现。
- 结论：**不用平台分支**，用「接口层 + 平台实现包」。（前面已论证：长命平台分支 = 分支漂移 + 双份维护 + 合并地狱。）

### 2.2 未来平台格局（关键发现）

| 平台 | 底层 | 对 aish 的意义 |
|------|------|---------------|
| 统信 UOS / 银河麒麟 / 中标麒麟 | **Linux（Debian/Ubuntu 系或自研内核）** | **走 POSIX 路径**，只需加包管理器（UOS V25 有「玲珑 Linyaps」沙箱包管理） |
| HarmonyOS NEXT（鸿蒙） | **非 Linux**（OpenHarmony 微内核） | **需独立平台层**；是否有传统终端/shell 生态尚不确定 |

**核心结论：POSIX 是天然的平台边界。** macOS + Ubuntu + 国产 OS（UOS/麒麟/中标麒麟）+ Arch/CentOS… 全是 POSIX，**一个 `posix` 实现就能覆盖 90% 的未来平台**；它们之间只有「包管理器 / shell 口味」这类**数据级差异**。Windows 是第二平台（ConPTY）。鸿蒙 NEXT 是未来的第三平台（非 POSIX，需独立实现）。

## 3. 目标架构：三层

```
┌─────────────────────────────────────────────────────────┐
│  基础设施层（平台无关，零 sys.platform/os.name 检查）        │
│  agent / memory / llm / router(逻辑) / config / render /  │
│  completion / redact / recorder / osc / input / discovery │
└───────────────────────────┬─────────────────────────────┘
                            │ 只依赖接口（import platform 的抽象）
┌───────────────────────────▼─────────────────────────────┐
│  平台抽象层（platform/base.py 定义接口）                    │
│  ShellBackend / PackageManagers / CommandClassifier /     │
│  PlatformContext / Console                                │
└──────────┬───────────────────────────────┬──────────────┘
           │                               │
   ┌───────▼────────┐              ┌───────▼────────┐
   │ platform/posix │              │ platform/win   │   （未来 platform/harmonyos）
   │ macOS+Linux+国产│              │ ConPTY+pwsh    │
   └────────────────┘              └────────────────┘
```

## 4. 目录结构（目标）

```
aish/
  # —— 基础设施层（平台无关）——
  agent.py  memory.py  llm.py  router.py  config.py  render.py
  completion.py  redact.py  recorder.py  osc.py  input.py  discovery.py
  ui.py（去掉 enable_vt_processing，下放 platform/win）

  # —— 平台层 ——
  platform/
    __init__.py      # 注册表 + 工厂：启动时按 sys.platform 选一次实现
    base.py          # 接口（抽象基类）
    posix/
      __init__.py
      shell.py       # PosixShellBackend（pty）+ zsh/bash 注入脚本
      packages.py    # brew/apt/dnf/yum/pacman/zypper/apk（数据）
      commands.py    # POSIX 安全/高危命令、内建、前缀
      resolve.py     # whence -w / type 解析
      context.py     # macOS/Linux OS/shell/tools 检测
      console.py     # termios raw / SIGWINCH / winsize
    windows/
      __init__.py
      shell.py       # WindowsShellBackend（ConPTY）+ pwsh 注入脚本
      packages.py    # winget/scoop/choco（数据）
      commands.py    # PowerShell 安全/高危命令、内建、前缀
      resolve.py     # Get-Command 解析
      context.py     # Windows OS/shell/tools 检测
      console.py     # VT 处理（enable_vt_processing）
  # —— 安装脚本（各平台一份，本就平台相关）——
  install.sh  install.ps1
```

## 5. 核心接口定义（platform/base.py）

```python
class ShellBackend(ABC):
    """常驻真 shell：起 shell、执行、读 cwd、解析命令身份。"""
    available: bool
    cwd: str
    def run(self, command, *, capture, interactive_stdin, echo, ...) -> tuple[int, str]: ...
    def resolve(self, word) -> str: ...   # alias/function/builtin/command/none
    def rehash(self) -> None: ...
    def interrupt(self) -> None: ...
    def close(self) -> None: ...

class PackageManagers(ABC):
    """包管理器：检测 + 安装/可装/已装/提供命令查询。"""
    def detect(self) -> Optional[dict]: ...
    def install_command(self, pkg) -> Optional[str]: ...
    def is_installable(self, pkg) -> bool: ...
    def is_installed(self, pkg) -> bool: ...
    def provided_command(self, pkg) -> Optional[str]: ...

class CommandClassifier(ABC):
    """命令分类：风险分级 + 命令缺失识别 + 内建/前缀。"""
    def assess_risk(self, command) -> Risk: ...
    def missing_command(self, returncode, output) -> Optional[str]: ...
    @property
    def builtins(self) -> set: ...
    @property
    def prefixes(self) -> tuple: ...

class PlatformContext(ABC):
    """平台上下文：OS/shell 描述 + 已装工具。"""
    def describe(self) -> str: ...
    def shell_desc(self) -> str: ...
    def available_tools(self) -> str: ...
```

关键设计：**`ShellBackend` 已基本成型**（Posix/Windows 两实现已存在），其余接口把现在散在 executor/context/router 里的逻辑按平台归位。**包管理器 / 命令集 / 注入脚本是「数据」不是「行为」**，放在平台包的数据文件里即可，新增平台主要就是「加数据」。

## 6. 分阶段实施

### Phase 1：搭平台层骨架（接口 + 工厂，不动现有行为）
- 新建 `aish/platform/{__init__.py, base.py}`。
- `__init__.py` 提供 `get_backend() / get_package_managers() / get_command_classifier() / get_context()`，按 `sys.platform` 选实现。
- 现有 `shell_backend.py` / `shell_backend_win.py` 保持可 import（兼容期），逐步替换调用点。

### Phase 2：后端迁入平台层
- `OscParser` 抽到 `osc.py`（纯逻辑，基础设施层）。
- `shell_backend.py` → `platform/posix/shell.py`；`shell_backend_win.py` → `platform/windows/shell.py`。
- `platform_windows.py` 的命令集 → `platform/windows/commands.py` + `packages.py`。
- executor/router/context 改用 `platform.get_*()`。

### Phase 3：包管理器 / 命令分类迁入
- `executor.py` 的 `_PKG_MANAGERS`（POSIX+Windows）拆到 `platform/{posix,windows}/packages.py`。
- `_SAFE_COMMANDS` / `_DANGEROUS_PATTERNS` / 内建 / 前缀拆到 `commands.py`。
- `missing_command` 的 POSIX/Windows 分支拆到 `CommandClassifier` 两实现。

### Phase 4：上下文 / 终端控制迁入
- `context.py` 的 OS/shell/tools 检测 → `platform/{posix,windows}/context.py`，`context.py` 变成薄 facade。
- `enable_vt_processing`（ui.py）→ `platform/windows/console.py`；termios raw / winsize（shell_backend）→ `platform/posix/console.py`。

### Phase 5：收尾
- 全量测试（macOS + CI windows-latest）绿。
- README 加「架构」一节；`docs/multi-platform-architecture.md` 作为长期参考。
- 新增平台 = 在 `platform/<name>/` 建包 + 实现 `base.py` 接口 + 在 `__init__.py` 注册。

## 7. 未来平台接入指南

- **国产 OS（UOS / 麒麟 / 中标麒麟）**：Linux → 复用 `platform/posix/`，只需在 `posix/packages.py` 加一条包管理器（如 UOS V25 的 [玲珑 Linyaps](https://github.com/OpenAtom-Linyaps/linyaps)），十几行数据，无需新平台实现。
- **HarmonyOS NEXT（鸿蒙）**：非 POSIX，需新建 `platform/harmonyos/`，实现 `base.py` 五个接口（若有终端/shell 生态；否则先给「不支持」的明确降级提示）。

## 8. 决策记录（ADR 摘要）

1. **单分支 + 平台抽象层**，不用平台分支（长命分支 = 漂移/双维护/合并地狱，见 trunk-based development 共识）。
2. **POSIX 是天然平台边界**：一个 `posix` 实现覆盖 macOS+Linux+国产 OS；包管理器/命令集是数据级差异。
3. **包管理器/注入脚本是数据不是行为**：放平台层数据文件，新增平台主要是加数据。
4. **工厂/注册表替代散落 `if sys.platform`**：平台选择集中在 `platform/__init__.py`，基础设施层零平台判断。
