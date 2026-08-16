<div align="center">

# aish — AI Shell

**一个完整的智能终端：跑在你现有的终端模拟器里，替代裸 shell，把命令执行与 AI 合为一体。**

输入命令直接执行，输入自然语言交给 AI。AI 能先「看一眼」你的环境再作答，
记得住这个会话里发生的事，命令失败了还会帮你分析原因。

[![CI](https://github.com/Devkid-Til/aish/actions/workflows/test.yml/badge.svg)](https://github.com/Devkid-Til/aish/actions/workflows/test.yml)
[![Python](https://img.shields.io/badge/python-%E2%89%A53.9-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-lightgrey)](#%E5%85%BC%E5%AE%B9%E6%80%A7)

</div>

---

## 为什么是 aish

普通终端里，命令归命令、AI 归 AI——你得自己把 AI 给的命令粘回来跑，跑挂了再自己查。
aish 把这两件事合进**一个终端**：

- 它在内部 pty 里常驻一个**加载了你真实 `~/.zshrc` / `~/.bashrc` 的真 shell**——
  你的别名、函数、conda/nvm 环境全部生效（「认识你」）。命令在这个真 shell 里跑，
  失败、输出、退出码 aish 全程可见。
- AI 不只是翻译命令。它先在常驻 shell 里**只读探查**你的环境再作答；
  命令失败按 `?` 让它分析原因给修复；多轮对话有记忆，能「这个 / 刚才那条」地追问。

和「shell 插件 / 拦截工具」有本质不同：aish 不依附于某个现有 shell 做增强，
它**本身就是一个完整的 shell**——内部 pty 常驻真 shell，命令在其中执行，
失败、输出、退出码全程可见，AI 的诊断与记忆因此接得上。

## 核心闭环

```
输入
  │
  ▼
元命令分发（/config /status /clear /help）
  │ 不是元命令
  ▼
路由判断（router.py，零 LLM 开销）——三层递进定性一个「词」
  ├─ L1 查常驻 shell（whence -w / type）：别名/函数/内建/命令 → 直接执行
  ├─ L2 查包管理器：可装但没装 → 安装引导，装好智能重跑
  └─ L3 哪都没有（非命令/别名/包）→ 如实告知「未定义」+ 建议，绝不瞎编

  是 shell 命令 ──→ 直接执行（风险分级 + 失败可按 ? 诊断）
  是自然语言 ────→ agentic loop：
                     AI 自主 LOOK（只读探查）收集上下文
                     → ANSWER 作答 / CMD 生成命令（风险分级 + 确认）→ 执行
                     全程带记忆，可「这个/刚才」指代追问
```

## 特性

- **认识你**：常驻 shell 加载你的真实 rc 文件，别名/函数/环境变量全生效，
  `ll`、`gs` 这类你自己的快捷方式直接可用（zsh 与 bash 都支持）。
- **三层递进的命令定性**：一个词先查常驻 shell、再查包管理器、最后才如实说「未定义」。
  绝不把没装的命令瞎编成一条 `brew install` 变体糊弄你。
- **智能安装引导**：检测到命令未安装 → 给安装命令 → 装完自动 `rehash` 让新命令本会话可用。
  包名≠命令名（装 `miniconda` 得 `conda`）时会如实告诉你真实命令名，而不是无脑重跑原始词。
- **Agentic loop**：AI 作答前可自主执行只读命令「看一眼」（`ls`/`git status`/看日志），
  白名单 + 风险分级双闸把关，写操作仍需你确认，有动作上限防失控。
- **会话记忆**：记住「问→答→执行→结果」完整闭环，支持指代追问；大输出本地 offload。
- **失败诊断**：命令失败按 `?`（全角 `？` 也行），AI 基于真实输出与已查证的事实分析原因给修复。
- **风险分级**：只读命令直接跑；写入命令普通确认；高危命令（`rm -rf`、`dd`、`mkfs`…）红色警告须输 `yes`。
- **宽度自适应**：终端窗口拖大拖小后，下一条命令的 `ls` 分列、全屏程序布局立即跟随新宽度。
- **多配置后端**：保存多个命名 LLM 后端，`/config use <名>` 秒切，key 落盘 0600。

## 兼容性

| 平台 | shell | 包管理器 | 状态 |
|------|-------|----------|------|
| macOS（Intel / Apple Silicon） | zsh | Homebrew | ✅ 实测 |
| Ubuntu / Debian | bash, zsh | apt | ✅ 实测（Ubuntu 26.04 / bash 5.3） |
| CentOS / RHEL / Rocky / Alma | bash, zsh | dnf / yum | ✅ 实测（Rocky 9 / bash 5.1） |
| Arch / openSUSE / Alpine | bash, zsh | pacman / zypper / apk | ✅ 支持（同一代码路径） |
| Windows 10/11 | PowerShell 7+（pwsh） | winget / scoop / choco | ✅ 实测（ConPTY + PowerShell 7.4） |

要求 **Python ≥ 3.9**；Windows 额外要求 **PowerShell 7+** 与 **Windows 10 1809+**（ConPTY）。
CI 在 ubuntu / macOS / windows × Python 3.9 / 3.11 / 3.13 上跑全量测试。

> Windows 已知近似：PowerShell 无 POSIX 统一退出码（`$LASTEXITCODE` 只覆盖原生 exe，
> `$?` 是 bool），分帧里的退出码为「0 / 1 / 原生码」近似——`?` 失败诊断与记忆标记的
> 退出码精度略低于 POSIX。

## 安装

### 一键安装（推荐，免 sudo）

```bash
curl -LsSf https://raw.githubusercontent.com/Devkid-Til/aish/main/install.sh | bash
```

脚本用 [uv](https://github.com/astral-sh/uv) 在用户目录（`~/.local/bin`）完成全部安装——
**不需要 sudo**，也不依赖系统自带的 python/pip（裸 Ubuntu 也能装）。卸载：`bash install.sh --uninstall`。

### Windows（PowerShell）

```powershell
# 远程安装（PowerShell 7+）
irm https://raw.githubusercontent.com/Devkid-Til/aish/main/install.ps1 | iex

# 或从仓库安装（已 clone 本仓库）
.\install.ps1
```

同一套 uv 路径，装到 `~\.local\bin`，免管理员。卸载：`.\install.ps1 -Uninstall`。

### 手动安装

```bash
# pipx（隔离、全局可用）
pipx install git+https://github.com/Devkid-Til/aish.git

# 或开发模式（改代码即时生效）
git clone https://github.com/Devkid-Til/aish.git && cd aish
pip install -e .
```

不想安装也可以直接跑：`python -m aish 查看磁盘占用`

## 快速上手

```bash
# 1. 配置 AI 后端（首次运行会引导，也可先设环境变量）
export DEEPSEEK_API_KEY="sk-你的key"     # 推荐 DeepSeek：中文好、便宜

# 2. 进入终端
aish
```

进去之后，就像用普通 shell 一样，但可以随时用自然语言：

```
herrshi@mac aish (main) ❯ ls -la                      # 命令：直接执行
herrshi@mac aish (main) ❯ 看看哪个文件最大             # 自然语言：交给 AI
herrshi@mac aish (main) ❯ tar 命令怎么用              # 问用法：AI 直接答
herrshi@mac aish (main) ❯ ffmpeg                      # 没装的命令：安装引导
herrshi@mac aish (main) ❯ ?                           # 解读/分析上一条命令
```

### 配置 AI 后端

aish 支持多种 LLM 后端，启动时自动探测（环境变量 / 本地 Ollama / 本地代理）。
一个都没有时进入「仅命令模式」——命令照常，自然语言暂不可用。

| 环境变量 | 后端 |
|----------|------|
| `DEEPSEEK_API_KEY` | DeepSeek（默认推荐） |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` | Anthropic 及兼容端点 |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` | OpenAI 兼容服务 |
| `MOONSHOT_API_KEY` / `DASHSCOPE_API_KEY` / `OPENROUTER_API_KEY` | Kimi / 通义 / OpenRouter |
| `AISH_MODEL` | 覆盖默认模型名 |
| `AISH_CONFIG_DIR` | 覆盖配置目录（默认 `~/.config/aish`） |
| `AISH_NO_USER_RC` | 设为 `1` 时不加载用户 rc（排查配置干扰用） |
| `AISH_NO_PERSISTENT_SHELL` | 设为 `1` 时禁用常驻 shell，退回独立 pty |

## 元命令

REPL 或单条 `aish /xxx` 均可用：

| 命令 | 作用 |
|------|------|
| `/config` | 交互式重选后端（`list` / `use <名>` / `add` / `del` / `model`） |
| `/status` | 查看状态（后端 / 记忆 / 常驻 shell），纯本地不联网 |
| `/clear` | 清空当前会话记忆 |
| `/o` | 回看最近一次 AI 执行命令的完整输出（分页） |
| `/help` | 显示帮助 |

未识别的 `/xxx` 会被拦截提示，绝不直通 shell；真实绝对路径（`/bin/ls`）照常执行。

## 架构

三层结构——**通用逻辑走基础设施层，平台特性走平台层**：

### 基础设施层（平台无关，零 `sys.platform` 判断）

| 文件 | 职责 |
|------|------|
| `cli.py` | 瘦入口：REPL + 单条 + 子命令 + re-export |
| `agent.py` | 核心处理 + agentic loop（handle_input 及执行辅助） |
| `router.py` | 路由：三层递进判断命令 / 自然语言 / 未安装 / 未定义（零 LLM） |
| `llm.py` | LLM 调用：interpret / 翻译 / 诊断（curl 作 HTTP 客户端，多 provider） |
| `executor.py` | 执行：风险分级 + 确认 + 包管理器查询流程（数据来自平台层） |
| `memory.py` | 记忆：闭环存储 + 滚动阈值 + 大输出 offload |
| `meta.py` | 元命令体系：/config /status /clear /help 分发 |
| `discovery.py` | 三路探测可用 LLM 后端 |
| `config.py` | 多配置持久化（0600） |
| `context.py` | 上下文注入：cwd / git / 已装工具（OS/shell 来自平台层） |
| `osc.py` | OSC 133/7 分帧纯逻辑 + whence 解析（两平台共用） |

### 平台层（`platform/`，按 `sys.platform` 分派）

| 模块 | 职责 |
|------|------|
| `platform/base.py` | 接口契约：ShellBackend / PackageManagers / CommandClassifier / PlatformContext |
| `platform/__init__.py` | 工厂：按平台选实现 + 暴露 facade |
| `platform/posix/` | macOS / Linux / 国产 Linux OS：`shell.py`（pty 后端）、`commands.py`（命令集）、`packages.py`（brew/apt/dnf/…）、`context.py` |
| `platform/windows/` | Windows：`shell.py`（ConPTY 后端）、`commands.py`（PowerShell 命令集）、`packages.py`（winget/scoop/choco）、`context.py`、`console.py`（VT） |

新增平台 = 在 `platform/<name>/` 实现 `base.py` 接口 + 注册。国产 Linux OS（UOS/麒麟）
是 POSIX，只需在 `posix/packages.py` 加一条包管理器数据。

关键技术：常驻 shell 用 **OSC 133** 分帧精确拿到每条命令的退出码与干净输出、
**OSC 7** 读回当前目录；全屏程序（vim/top/ssh）经 **pyte** 内存屏差量渲染；
密码提示（sudo）走遮罩通路，密码不在终端留痕。

## 测试

```bash
pip install -e ".[dev]"
pytest          # 255 个测试，不联网、不真跑命令（外部交互全 mock）
```

CI：GitHub Actions 在 ubuntu / macOS × Python 3.9 / 3.11 / 3.13 上跑全量测试，
另在真实 Ubuntu / Rocky 容器做过常驻 shell 后端的端到端验证。

## 路线图

- [x] 命令/自然语言三层递进路由 + 风险确认执行
- [x] 常驻真 shell 后端（认识你：加载 zshrc/bashrc）+ OSC 分帧
- [x] 智能安装引导（包名≠命令名识别）+ 失败诊断（按 ?）
- [x] agentic loop（自主只读探查）+ 会话记忆
- [x] 多配置后端 + 上下文注入
- [x] Linux/bash 兼容性（apt/dnf/yum）+ 一键安装脚本
- [ ] 把 aish 设为默认登录 shell（chsh 集成）
- [ ] fish shell 支持
- [ ] keymap：别名 / 快捷键直发常用指令
- [ ] 本地小模型路由（Ollama 离线）

## 贡献

欢迎 issue 与 PR。改动前请先跑 `pytest` 确认全绿；
涉及常驻 shell / 分帧的改动，建议同时在 zsh 与 bash 下验证。

## License

[MIT](LICENSE) © herrshi
