# aish — AI Shell

命令与自然语言无缝切换的终端助手。**输入命令直接执行，输入中文/自然语言交给 AI。** AI 不只是翻译命令——它能先「看一眼」你的环境再作答，能记住这个会话里发生的事，失败了还会帮你分析原因。

## 核心闭环

```
输入
  │
  ▼
元命令分发（/config /status /clear /help）
  │ 不是元命令
  ▼
路由判断（router.py，零 LLM 开销）
  ├─ 是 shell 命令 ──→ 直接执行（含风险分级 + 未安装引导 + 失败可按 ? 诊断）
  └─ 是自然语言 ────→ agentic loop：
                        AI 可自主 LOOK（只读探查）收集上下文
                        → ANSWER 作答 / CMD 生成命令（风险分级 + 确认）→ 执行
                        全程带记忆，可「这个/刚才」指代追问
```

## 快速开始

```bash
# 1. 配置后端（首次运行会引导你选，也可先设环境变量）
export DEEPSEEK_API_KEY="sk-你的key"     # 默认推荐 DeepSeek，中文好且便宜

# 2. 安装（推荐 pipx：隔离、全局可用，不污染系统 Python）
brew install pipx && pipx ensurepath
pipx install -e .        # 开发模式：改代码即时生效

# 3. 使用
aish                      # 进入交互模式（REPL）
aish 查看当前目录磁盘占用    # 单条自然语言
aish ls -la              # 单条命令
```

不想安装也可以直接跑：`python -m aish 查看磁盘占用`

## 能力一览

**Agentic loop**：AI 回答前可自主执行**只读**命令「看一眼」（如 `ls`、`git status`、看日志），收集到上下文再作答或操作。只读探查自动进行（白名单 + 风险分级双闸把关），写操作仍需你确认。有动作上限防失控空转。

**记忆**：REPL 会话内记住「问→答→执行→结果」完整闭环，支持「这个/刚才那条为什么失败」这类指代追问。命令与输出整进整出、双阈值滚动、大输出本地 offload。`/clear` 清空。

**多配置后端**：保存多个命名后端，`/config use <名>` 秒切、无需重输 key（key 落盘 0600；env 来源的 key 不落盘）。

**命令未安装**：输入没装的命令，路由预检（`is_installable` 查包管理器）+ 执行兜底（退出码 127）两道防线，给安装建议、确认后装好自动重跑。跨 brew/apt/dnf/yum/pacman/zypper/apk。

**失败诊断**：命令失败后可按 `?`（全角 `？` 也行）让 AI 分析原因并给修复命令。

**上下文注入**：翻译时自动带上 OS / shell / cwd / git 状态 / 已装工具，生成的命令更贴合实际。

**风险分级**：只读命令直接跑不打扰；写入命令普通确认；高危命令（`rm -rf`、`dd`、`mkfs`、fork bomb…）红色警告、必须输 `yes`。分级只作用于 AI 生成的命令，你亲手敲的直通。

## 元命令

REPL 或单条 `aish /xxx` 均可用：

| 命令 | 作用 |
|------|------|
| `/config` | 交互式重选后端 |
| `/config list` | 列出所有已存后端（当前项高亮） |
| `/config use <名>` | 秒切到某个已存后端（不重输 key） |
| `/config add` | 交互式添加一个命名后端 |
| `/config del <名>` | 删除后端 |
| `/config model [模型]` | 查看 / 修改当前后端的模型 |
| `/status` | 查看状态（后端 / 记忆 / shell 集成），纯本地不联网 |
| `/clear` | 清空当前会话记忆 |
| `/help` | 显示帮助 |

未识别的 `/xxx` 会被拦截提示，绝不直通 shell；真实绝对路径（`/bin/ls`、`/etc/hosts`）照常执行。

## shell 集成（回车自动判断）

把 aish 嵌进 zsh：**正常终端里直接敲，回车时自动判断**——命令照跑，自然语言交给 aish 前台处理并输出。

```bash
aish shell-install      # 写入 ~/.zshrc（带标记块，可精确卸载）
source ~/.zshrc         # 或重开终端
```

| 命令 | 作用 |
|------|------|
| `aish shell-install` | 写入 zsh 集成（幂等） |
| `aish shell-uninstall` | 精确移除集成块 |
| `aish shell-init zsh` | 输出 init 脚本（手动方式：`eval "$(aish shell-init zsh)"`） |

设计：hook 是一层**薄壳**，只拦截回车、前台调 aish、不重绑按键不替换 shell，可随时干净卸载。

## 环境变量

| 变量 | 说明 |
|------|------|
| `DEEPSEEK_API_KEY` | DeepSeek（默认推荐） |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` | Anthropic 及兼容端点 / 本地代理 |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` | OpenAI 兼容服务 |
| `MOONSHOT_API_KEY` / `DASHSCOPE_API_KEY` / `OPENROUTER_API_KEY` | Kimi / 通义 / OpenRouter |
| `AISH_MODEL` | 覆盖默认模型名 |
| `AISH_CONFIG_DIR` | 覆盖配置目录（默认 `~/.config/aish`） |

启动时三路探测可用后端：环境变量 / 本地服务（Ollama、LM Studio）/ 本地代理（cc-switch、claude-code-router）。一个都没有时提供「仅命令模式」：命令照常，自然语言暂不可用。

## 模块架构

按职责单文件划分，单向依赖无环：

| 文件 | 职责 |
|------|------|
| `cli.py` | 瘦入口：REPL + 单条 + 子命令 + re-export |
| `agent.py` | 核心处理 + agentic loop（handle_input 及执行辅助） |
| `router.py` | 路由：启发式判断命令 / 自然语言 / 未安装（零 LLM） |
| `llm.py` | LLM 调用：interpret / 翻译 / 诊断（curl 作 HTTP 客户端，多 provider） |
| `executor.py` | 执行：风险分级 + 确认 + 包管理器 / 未安装检测 |
| `memory.py` | 记忆：闭环存储 + 滚动阈值 + 大输出压缩/offload |
| `meta.py` | 元命令体系：/config /status /clear /help 分发与 handler |
| `backend_ui.py` | 后端选择 / 录入交互（choose_backend） |
| `discovery.py` | 三路探测可用 LLM 后端 |
| `config.py` | 多配置持久化到 `~/.config/aish/config.json`（0600） |
| `context.py` | 上下文注入：OS / shell / cwd / git / 已装工具 |
| `shell.py` | zsh 集成：init 脚本 + install/uninstall |
| `ui.py` | 终端颜色常量 |

## 测试

```bash
pip install -e ".[dev]"
pytest          # 125 个测试，不联网、不真跑命令（外部交互全 mock）
```

CI：GitHub Actions 在 ubuntu / macOS × Python 3.9/3.11/3.13 上跑 pytest。

## 路线图

- [x] 命令/自然语言路由 + LLM 翻译 + 风险确认执行
- [x] 命令未安装两道防线 + 失败诊断（按 ? 分析）
- [x] 上下文注入 + 混合输入路由
- [x] shell hook（zsh 回车自动判断，可逆卸载）
- [x] agentic loop（自主只读探查）+ 会话记忆
- [x] 多配置后端（/config add/use/del/model）+ /status
- [x] 模块拆分（cli → agent/meta/backend_ui/ui）
- [ ] keymap：别名 / 快捷键直发常用指令
- [ ] bash/fish hook
- [ ] 本地小模型路由（Ollama 离线）

## License

MIT
