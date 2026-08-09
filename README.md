# aish — AI Shell

命令与自然语言无缝切换的终端助手。**输入命令直接执行，输入中文/自然语言交给 AI 翻译成命令再执行。**

> 对标阿里云 OS Copilot / ANOLISA 的核心交互，开源实现。MVP 版本。

## 核心闭环

```
输入
  │
  ▼
路由判断（router.py）
  ├─ 是 shell 命令 ──→ 直接执行
  └─ 是自然语言 ────→ LLM 翻译成命令 ──→ 风险分级 ──→ 确认 ──→ 执行
```

## 快速开始

```bash
# 1. 配置 API Key（默认用 DeepSeek，中文好且便宜）
export AISH_API_KEY="sk-你的key"
# 也可换其它 OpenAI 兼容服务：
# export AISH_BASE_URL="https://api.openai.com"
# export AISH_MODEL="gpt-4o-mini"

# 2. 安装（推荐 pipx：隔离、全局可用，不污染系统 Python）
brew install pipx        # 如未装 pipx
pipx ensurepath
cd aish
pipx install -e .        # 开发模式：改代码即时生效

# 3. 使用
aish                      # 进入交互模式
aish 查看当前目录磁盘占用    # 自然语言 → 命令
aish ls -la              # 直接当命令执行
```

不想安装也可以直接跑：`python -m aish 查看磁盘占用`

## shell 集成（回车自动判断）

把 aish 嵌进你的 zsh：**正常终端里直接敲，回车时自动判断**——命令照跑，自然语言自动翻译成命令填回命令行，你确认后再执行。

```bash
aish shell-install      # 自动写入 ~/.zshrc（带标记块，可精确卸载）
source ~/.zshrc         # 或重开终端
```

之后直接在终端敲：

```
$ 查看磁盘占用            ← 回车
  （自动变成）  df -h      ← 命令已填回命令行，你再回车执行
```

| 命令 | 作用 |
|------|------|
| `aish shell-install` | 写入 zsh 集成（幂等） |
| `aish shell-uninstall` | 从 ~/.zshrc 精确移除集成块 |
| `aish shell-init zsh` | 输出 init 脚本（手动方式：`eval "$(aish shell-init zsh)"`） |

设计：hook 是一层**薄壳**，只拦截回车、调 aish 翻译、把命令填回 BUFFER；所有判断/翻译/风险逻辑都在 Python 单一来源。不重绑已有按键、不替换 shell，可随时干净卸载。

手动方式（不自动改 .zshrc）：把下面这行自己加进 `~/.zshrc`：

```bash
eval "$(aish shell-init zsh)"
```

## 交互示例

```
aish> ls -la                      # 识别为命令 → 直接执行
（正常 ls 输出）

aish> 找出当前目录大于100M的文件    # 识别为自然语言 → AI 翻译
🤖 AI 理解中…
💡 建议命令 [只读] find . -type f -size +100M
（只读命令直接执行）

aish> 删除所有 .log 文件
🤖 AI 理解中…
💡 建议命令 [高危] rm -f *.log
⚠️  【高危命令】请仔细确认：
    rm -f *.log
确认执行？输入 yes 才会执行 [yes/N]:
```

## 环境变量

| 变量 | 默认 | 说明 |
|------|------|------|
| `AISH_API_KEY` | — | LLM API Key（也认 `DEEPSEEK_API_KEY` / `OPENAI_API_KEY`） |
| `AISH_BASE_URL` | `https://api.deepseek.com` | OpenAI 兼容接口地址 |
| `AISH_MODEL` | `deepseek-chat` | 模型名 |

## 模块

| 文件 | 职责 |
|------|------|
| `router.py` | 路由：启发式判断命令 / 自然语言 / 未安装命令（零 LLM 开销） |
| `llm.py` | LLM 调用：自然语言 → shell 命令（curl 作为 HTTP 客户端，多 provider） |
| `executor.py` | 执行：风险分级（只读/写入/高危）+ 确认 + 命令未安装两道防线 |
| `context.py` | 上下文注入：OS / shell / cwd / git 状态 / 已装工具（~50ms） |
| `discovery.py` | 三路探测可用 LLM 后端（环境变量 / 本地服务 / 已知工具痕迹） |
| `config.py` | 选中后端持久化到 `~/.config/aish/config.json`（Key 不落盘） |
| `shell.py` | zsh 集成：init 脚本生成 + install/uninstall |
| `cli.py` | 入口：REPL + 单条 + 子命令（route/translate/shell-*） |

## 能力细节

**上下文注入**：翻译时自动带上运行环境（操作系统、当前目录、git 分支与改动、已装工具），AI 由此优先选用已装工具、用相对路径、结合 git 状态生成更准的命令。

**命令未安装**：输入没装的命令（如 `ffmpeg`）不瞎跑也不白问 AI——路由预检（`is_installable` 查包管理器）直接给安装建议；执行兜底（捕获退出码 127）兜住 AI 生成命令里没装的工具，确认后安装并自动重跑。跨平台（brew/apt/dnf/yum/pacman/zypper/apk）。

**混合输入**：`ls 中文目录`、`git commit -m 修复` 这类「命令+中文参数」，首词是命令即整段直通，不会被误判成自然语言。

## 安全设计

- **只读命令**（`ls`/`cat`/`df`…）→ 直接执行，不打扰
- **写入命令** → 普通确认 `[Y/n]`
- **高危命令**（`rm -rf`、`dd`、`mkfs`、fork bomb…）→ 红色警告，必须输入 `yes` 才执行
- 风险分级只作用于 **AI 生成的命令**；你亲手敲的命令直通执行，aish 不越权拦截

## 路线图

- [x] MVP：命令/自然语言路由 + LLM 翻译 + 风险确认执行
- [x] 命令未安装：路由预检（is_installable）+ 执行兜底（127）两道防线
- [x] 上下文注入：cwd / OS / git 状态 / 已装工具
- [x] 混合输入路由：命令+中文参数直通
- [x] shell hook：zsh 回车自动判断（install/uninstall 可逆）
- [ ] 本地模型：Ollama 支持（路由小模型 / 离线生成）
- [ ] bash/fish hook
- [ ] 多轮对话 / 命令纠错（`?` 解释上一条为什么失败）
- [ ] 测试套件 + CI

## License

MIT
