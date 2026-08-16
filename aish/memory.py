"""记忆模块：让 aish 成为一个有上下文的 agent，而不是无状态翻译器。

设计（与 2026 主流 agent 实践一致——分层防御 + 惰性降级）：
  - 一个数组 turns，元素是「完整闭环」的 Turn：问 → 答 → （执行 → 执行结果）。
    命令与其输出**整进整出**，绝不从中间切断（atomic pairing），否则 AI 会
    看到「有问题没数据」或「有数据没问题」的残肢，丢失指代。
  - 双阈值滚动：轮数 ≤ MAX_TURNS 且 总字符 ≤ MAX_TOTAL_CHARS。
    超阈值时从**最老整轮**开始降级/弹出，总量始终受控。
  - 大输出 offload：单条输出超 MAX_OUTPUT_CHARS 时，完整版留本地（不丢信息），
    上下文只放截断版 + 「共 N 行，完整版在本地」标注。需要时可取回本地完整版
    喂给 LLM 深读（懒触发，由调用方决定）。
  - 失败命令的输出是高价值信号（用户大概率追问「为什么」），降级时**最后**动它。

阈值是「默认值」非「死值」：基于计费模型 + 日常对话量的平衡起点，
将来按真实体验调大/调小，改顶部常量即可。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional

# ---- 阈值常量（默认值，按体验可调）----
MAX_TURNS = 20            # 轮数上限：保证「最近的对话」清晰，防轮数无限涨稀释上下文
MAX_TOTAL_CHARS = 16000   # 总字符上限（≈4K tokens）：控制每次请求的成本与延迟
MAX_OUTPUT_CHARS = 8000   # 单条输出物理上限：超过则 offload 完整版到本地，防一条撑爆

# 三档压缩的分界（作用于「发给 LLM 的那份」，本地始终留完整版）
_SMALL_LINES = 50         # ≤ 此行数：原样发给 LLM
_MID_LINES = 500          # ≤ 此行数：头+尾各留一段
_HEAD_KEEP = 25           # 中档：保留头部行数
_TAIL_KEEP = 25           # 中档：保留尾部行数

# 提炼大输出时抓取的错误关键词（大小写不敏感）：日志/编译里真正有价值的往往
# 是带这些词的行，而非全部。失败诊断时它们的密度最高。
_ERROR_KEYWORDS = (
    "error", "warn", "exception", "failed", "fatal",
    "denied", "not found", "traceback", "panic",
)


def _first_line(text: str, max_len: int = 60) -> str:
    """取第一段非空行并截断，用于摘要/提炼。"""
    for ln in (text or "").splitlines():
        if ln.strip():
            s = ln.strip()
            return s if len(s) <= max_len else s[:max_len] + "…"
    return ""


@dataclass
class Turn:
    """一轮完整闭环：用户的问 + AI 的答，以及（若执行了命令）执行与结果。

    操作轮（kind="command"）有 command/exit_code/output；
    纯对话轮（kind="answer"）这三个为空。两者都是一整个 Turn，滚动时同等待遇。
    """
    user_text: str                 # 用户这轮输入的原文
    ai_response: str               # AI 的回应：命令文本 或 自然语言回答（含其解释）
    kind: str                      # "command" | "answer"

    command: str = ""              # 实际执行的命令（仅操作轮）
    exit_code: Optional[int] = None
    output: str = ""               # 发给 LLM 的那份（可能已压缩/截断）
    full_output: str = ""          # 本地完整版（offload 用）；≤上限时与 output 相同
    output_offloaded: bool = False  # 是否发生了 offload（完整版 > 发给 LLM 版）
    timestamp: str = ""            # 命令执行时间 "YYYY-MM-DD HH:MM:SS"，仅操作轮有
    fullscreen: bool = False       # 全屏/交互直通执行（无文本输出可捕获，区别于真空输出）
    looks: List[str] = field(default_factory=list)  # 本轮 AI 自主探查结果（跨轮可见）
    pinned: bool = False           # 高价值标记：滚动时转成一行摘要保留，而非整轮丢弃

    @property
    def failed(self) -> bool:
        """命令执行失败（非零退出）是高价值信号，降级/滚动时优先保留。"""
        return self.exit_code is not None and self.exit_code != 0

    @property
    def significant(self) -> bool:
        """该轮是否「高价值」——滚动超阈值时值得留个摘要而非直接丢。

        判定（满足其一）：
          - pinned：用户/系统显式标记（如用户说「记住这个」、AI 纠错轮）
          - failed：命令执行失败（用户大概率追问「为什么」，是指代核心）
        """
        return self.pinned or self.failed

    def to_summary(self) -> str:
        """把一轮提炼成一行摘要（高价值轮滚动淘汰时的留存形态）。"""
        if self.kind == "command":
            mark = "✗" if self.failed else "✓"
            gist = _first_line(self.output)
            base = f"[早前] 你执行 `{self.command}` {mark}"
            if gist:
                base += f" → {gist}"
            return base
        # answer 轮：留用户问 + AI 答的要点
        q = _first_line(self.user_text)
        a = _first_line(self.ai_response)
        return f"[早前] 你问「{q}」→ {a}"

    def char_count(self) -> int:
        """该轮占用的总字符（用于总阈值判断）。"""
        return (
            len(self.user_text) + len(self.ai_response)
            + len(self.command) + len(self.output)
            + sum(len(x) for x in self.looks)
        )


def _extract_key_lines(lines: List[str], max_lines: int) -> List[str]:
    """从大输出里挑含错误关键词的行（带 1 行上下文），用于日志/编译的提炼。"""
    picked_idx = set()
    for i, line in enumerate(lines):
        low = line.lower()
        if any(k in low for k in _ERROR_KEYWORDS):
            for j in (i - 1, i):           # 关键词行 + 上一行上下文
                if 0 <= j < len(lines):
                    picked_idx.add(j)
        if len(picked_idx) >= max_lines:
            break
    return [lines[j] for j in sorted(picked_idx)]


def compress_output(text: str) -> str:
    """把一份输出压缩成「发给 LLM 的版本」。纯本地处理，零 LLM 调用。

    三档（按行数）：
      小（≤_SMALL_LINES） → 原样
      中（≤_MID_LINES）    → 头 _HEAD_KEEP 行 + …(省略 N 行)… + 尾 _TAIL_KEEP 行
      大（>_MID_LINES）    → 统计 + 错误关键词行（带上下文）+ 头尾各几行
    """
    if not text:
        return ""
    lines = text.splitlines()
    n = len(lines)

    if n <= _SMALL_LINES:
        return text.strip()

    if n <= _MID_LINES:
        head = lines[:_HEAD_KEEP]
        tail = lines[-_TAIL_KEEP:]
        omitted = n - _HEAD_KEEP - _TAIL_KEEP
        return "\n".join(
            head + [f"…(省略中间 {omitted} 行)…"] + tail
        ).strip()

    # 大输出：统计 + 关键错误行 + 头尾各几行
    key = _extract_key_lines(lines, max_lines=40)
    parts = [f"(共 {n} 行输出，已提炼关键部分)"]
    parts.append("--- 头部 ---")
    parts.extend(lines[:5])
    if key:
        parts.append("--- 含错误/警告的行 ---")
        parts.extend(key)
    parts.append("--- 尾部 ---")
    parts.extend(lines[-5:])
    return "\n".join(parts).strip()


class Memory:
    """对话 + 命令执行历史。单数组 turns，整轮滚动，双阈值受控。"""

    def __init__(self,
                 max_turns: int = MAX_TURNS,
                 max_total_chars: int = MAX_TOTAL_CHARS,
                 max_output_chars: int = MAX_OUTPUT_CHARS,
                 full_turns: int = 4,
                 archive_path=None):
        self.turns: List[Turn] = []
        self.summaries: List[str] = []   # 高价值轮滚动淘汰后的一行摘要（指代余迹）
        self.max_turns = max_turns
        self.max_total_chars = max_total_chars
        self.max_output_chars = max_output_chars
        # 新近度分层：最近 full_turns 轮给全量；更早的（即便还没被滚动淘汰）在
        # to_messages 里折叠成一行摘要——防旧历史淹没当前输入、诱导 AI 主动回顾。
        self.full_turns = full_turns
        # 冷层归档：完整对话逐轮 JSONL 落本地（永不自动上传）。热窗口滚动淘汰的轮，
        # 在这里仍有全量可查；AI 需要更早上下文时用 LOOK grep/tail 该文件按需拉回。
        self.archive_path = archive_path

    # ---- 写入 ----

    def record_execution(self, turn: Turn, command: str,
                         exit_code: int, raw_output: str) -> None:
        """把一次命令执行的结果登记到某一轮（闭环的最后一步）。

        在这里做 offload 决策：完整版永远留本地（full_output），
        发给 LLM 的 output 若超单条上限则替换为压缩版 + 标注。
        """
        turn.command = command
        turn.exit_code = exit_code
        turn.full_output = raw_output or ""
        turn.timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if len(turn.full_output) > self.max_output_chars:
            turn.output_offloaded = True
            compressed = compress_output(turn.full_output)
            turn.output = (
                f"{compressed}\n"
                f"[输出共 {len(turn.full_output)} 字符，已截断；完整版在本地，需要可深读]"
            )
        else:
            turn.output_offloaded = False
            # 小输出也可能已是多行，仍过一遍压缩（中档头尾）；≤小档则原样
            turn.output = compress_output(turn.full_output) or turn.full_output

    def add(self, turn: Turn) -> None:
        """新增一整轮：先归档全量到本地冷层，再做热窗口阈值收缩（整轮滚动+降级）。

        归档在收缩之前——被热窗口淘汰的轮，在归档里仍留有完整一份，不丢信息。
        """
        self._archive(turn)
        self.turns.append(turn)
        self._shrink_to_fit()

    def warm_from_archive(self, path, limit: Optional[int] = None) -> int:
        """从一份历史归档把「上一份会话的尾巴」预热进来（重启续上下文）。返回加载条数。

        关键设计：跨会话的轮**本质是「早前」，进摘要区（一行梗概），不当全量最近轮**。
        否则上次会话的 ssh 失败/长输出会以全量细节紧邻当前输入，诱导 AI 把旧话题当
        正在进行的事主动复述（nihao 惨案）。梗概里有「执行过什么+结果头一行」，足够
        支撑「那个/刚才」追问的指代；要细节 AI 用 LOOK grep 归档拉全量（分层召回）。
        归档损坏/缺字段的行跳过，绝不让一份脏归档阻碍启动。
        """
        import json
        from pathlib import Path
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except (OSError, TypeError):
            return 0
        records = []
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and (rec.get("user") or rec.get("ai")):
                records.append(rec)
        for rec in records[-(limit or self.max_turns):]:
            turn = Turn(user_text=rec.get("user", ""),
                        ai_response=rec.get("ai", ""),
                        kind=rec.get("kind", "answer"))
            if rec.get("command"):
                turn.command = rec["command"]
                turn.exit_code = rec.get("exit_code")
                turn.output = rec.get("output", "")    # to_summary 只取首行做梗概
            turn.timestamp = rec.get("ts", turn.timestamp)
            # 进摘要区（一行），不进全量 turns
            self.summaries.append(turn.to_summary())
        return len(records[-(limit or self.max_turns):])

    def _archive(self, turn: Turn) -> None:
        """把一整轮（问/答/命令/输出全量）追加进本地归档。仅在有 archive_path 时启用。

        命令/输出/LOOK 在写盘前过 redact() 脱敏——否则 `git push https://ghp_xxx@…`、
        `AWS_SECRET_ACCESS_KEY=…` 的明文落盘，下次 warm_from_archive 原样回灌 LLM。
        """
        if not self.archive_path:
            return
        from .config import append_history
        from .redact import redact
        record = {
            "ts": turn.timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "kind": turn.kind,
            "user": turn.user_text,
            "ai": turn.ai_response,
        }
        if turn.command:
            record["command"] = redact(turn.command)
            record["exit_code"] = turn.exit_code
            # 归档存全量（full_output），不是发给 LLM 的截断版；同样先脱敏
            record["output"] = redact(turn.full_output or turn.output)
        if turn.looks:
            record["looks"] = [redact(x) for x in turn.looks]
        append_history(self.archive_path, record)

    # ---- 收缩：先降字符（程序性降级），再控轮数 ----

    def _total_chars(self) -> int:
        return sum(t.char_count() for t in self.turns)

    def total_chars(self) -> int:
        """公开的当前总字符量（供 /status 等展示；与内部阈值判断同一口径）。"""
        return self._total_chars()

    def _shrink_to_fit(self) -> None:
        # 1) 总字符超限：从最老轮开始，把「尚未压缩的大输出」替换成摘要。
        #    失败命令的高价值输出最后动（反向跳过 failed）。
        if self._total_chars() > self.max_total_chars:
            self._degrade_outputs()

        # 2) 仍超限 或 轮数超限：处理最老整轮（整进整出）。
        #    但**永远保住最新一轮**：用户正在跟它交互，弹了它等于断掉当下——
        #    宁可让最新一轮自己超限，也不能把记忆清空（主流实践 preserve-last-turn）。
        #    高价值轮（failed/pinned）不直接丢：转成一行摘要存入 summaries 留存，
        #    让「刚才那条为什么失败」这类指代在滚动后仍有余迹可寻。
        while len(self.turns) > 1 and (
                len(self.turns) > self.max_turns
                or self._total_chars() > self.max_total_chars):
            victim = self.turns.pop(0)
            if victim.significant:
                self.summaries.append(victim.to_summary())

    def _degrade_outputs(self) -> None:
        """程序性降级：把每轮的 output 进一步压成摘要，释放字符。

        顺序：从最老到最新；同一轮里若已 offload 过，output 已是压缩版，
        再压一次 compress_output 幂等收敛。失败轮（failed）跳过不压——
        它的输出是用户最可能追问的高价值信息。
        """
        for turn in self.turns:
            if self._total_chars() <= self.max_total_chars:
                break
            if turn.failed:
                continue                      # 高价值，尽量不降级
            if turn.output and len(turn.output) > _SMALL_LINES:
                turn.output = compress_output(turn.output)

    # ---- 读出：摊平成发给 LLM 的 messages ----

    def to_messages(self) -> List[dict]:
        """把历史摊平成 messages 数组（不含当前轮输入——由调用方追加）。

        新近度分层：最近 full_turns 轮给全量（保多步任务线索）；更早的轮折叠成一行
        摘要，与滚动淘汰留下的 summaries 一起作为「早前摘要」放最前——让旧历史只留
        指代余迹，不整段占上下文、不诱导 AI 主动回顾。每轮全量映射为：
          user:      用户输入
          assistant: AI 回应（命令或回答）
          （操作轮追加）user: [执行结果] 命令 X，退出码 N，输出…
        执行结果以 user 角色喂回（标准的 tool-result 回喂），让 AI 看到现实反馈。
        """
        msgs: List[dict] = []
        # 新近度切分：前段（较早）折叠成摘要，后段（最近 full_turns 轮）给全量。
        n_full = max(1, self.full_turns)
        cutoff = max(0, len(self.turns) - n_full)
        old_turns, recent_turns = self.turns[:cutoff], self.turns[cutoff:]

        # 早前摘要 = 滚动淘汰的高价值轮摘要 + 本轮仍在但已折叠的较早轮摘要。
        # 作为一条 user 背景消息放最前（指代余迹），让 AI 知道「更早前发生过 X」。
        # 只在有内容时注入；与后续首条 user 相邻会被 _merge_adjacent_same_role 合并。
        background = list(self.summaries) + [t.to_summary() for t in old_turns]
        if background:
            msgs.append({"role": "user", "content":
                         "【早前摘要】这些发生在更早前（细节可按需查本地归档）：\n"
                         + "\n".join(background)})

        for t in recent_turns:
            # 时间维度：每轮标注发生时刻，让 AI 对「刚才/之前/那次」等时间指代有据可依。
            # 空间维度（当时所在目录）由 system prompt 的「当前目录」+ 执行结果的 cwd 提供。
            if t.user_text:
                content = t.user_text
                if t.timestamp:
                    content = f"[{t.timestamp}] " + content
                msgs.append({"role": "user", "content": content})
            if t.ai_response:
                msgs.append({"role": "assistant", "content": t.ai_response})
            # 本轮 AI 自主探查（LOOK）的结果：以 assistant 角色回放，跨轮可见——
            # 否则纯探查轮（只看不操作）查到的路径/状态不落记忆，下一轮指代就断。
            if t.looks:
                msgs.append({"role": "assistant", "content": "\n".join(t.looks)})
            if t.kind == "command" and t.command:
                result = f"[执行结果] 命令 `{t.command}`，退出码 {t.exit_code}。"
                if t.timestamp:
                    result += f"执行于 {t.timestamp}。"
                if t.output:
                    result += f"\n输出：\n{t.output}"
                elif t.fullscreen:
                    result += "（全屏交互执行，输出画在终端上，无文本可捕获）"
                else:
                    result += "（无输出）"
                msgs.append({"role": "user", "content": result})
        return _merge_adjacent_same_role(msgs)

    # ---- 维护 ----

    def clear(self) -> None:
        """清空记忆（/clear 或重新开始）：整轮与摘要都清。"""
        self.turns.clear()
        self.summaries.clear()

    def __len__(self) -> int:
        return len(self.turns)


def _merge_adjacent_same_role(msgs: List[dict]) -> List[dict]:
    """合并相邻的同角色消息（用换行连接内容）。

    为什么需要：连续的 command 轮会产生「上轮执行结果(user) + 下轮 user_text(user)」
    相邻两条 user。Anthropic /v1/messages 硬性要求 user/assistant 严格交替，
    连续 user 会返回 400。合并后角色严格交替，对 OpenAI 兼容路径也无害。
    """
    merged: List[dict] = []
    for m in msgs:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["content"] += "\n" + m["content"]
        else:
            merged.append({"role": m["role"], "content": m["content"]})
    return merged
