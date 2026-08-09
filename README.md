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

# 2. 安装（开发模式，改代码即时生效）
cd aish
pip install -e .

# 3. 使用
aish                      # 进入交互模式
aish 查看当前目录磁盘占用    # 自然语言 → 命令
aish ls -la              # 直接当命令执行
```

不想安装也可以直接跑：`python -m aish 查看磁盘占用`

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
| `router.py` | 路由：启发式判断命令 vs 自然语言（零 LLM 开销） |
| `llm.py` | LLM 调用：自然语言 → shell 命令（标准库实现，零依赖） |
| `executor.py` | 执行：风险分级（只读/写入/高危）+ 确认 + 运行 |
| `cli.py` | 入口：交互 REPL + 单条模式 |

## 安全设计

- **只读命令**（`ls`/`cat`/`df`…）→ 直接执行，不打扰
- **写入命令** → 普通确认 `[Y/n]`
- **高危命令**（`rm -rf`、`dd`、`mkfs`、fork bomb…）→ 红色警告，必须输入 `yes` 才执行

## 路线图

- [x] MVP：命令/自然语言路由 + LLM 翻译 + 风险确认执行
- [ ] 路由增强：混合输入（`ls 中文目录`）、小模型分类器
- [ ] 上下文注入：cwd / OS / git 状态喂给 LLM，生成更准的命令
- [ ] shell hook：zsh/bash 回车自动拦截，更无感
- [ ] 本地模型：Ollama 支持，离线可用
- [ ] 多轮对话 / 命令纠错（`?` 解释上一条为什么失败）

## License

MIT
