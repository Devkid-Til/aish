"""命令历史脱敏门禁（secret redaction）：写盘前把常见密钥形状换成占位符。

为什么需要：命令历史要落盘（跨会话 ↑ / 补全频次），但命令行参数里常夹密钥——
`git push https://ghp_xxx@…`、`AWS_SECRET_ACCESS_KEY=…`、`curl -H "Authorization:
Bearer …"`、`mysql -p'…'`。本模块在「写盘」那一刻把这些形状替换成占位符；
内存里保留原文（同会话 ↑ 仍翻得出完整命令），只有跨会话重读才是脱敏版。

定位：**启发式挡常见失误，不是零泄漏保证**。密钥形状无限，正则只覆盖最常见的
几类；漏掉的自定义形状仍在盘上——它降低、而非消除风险，别把它当硬边界。

刻意保守：宁可漏，不可误杀。误杀会让 ↑ 翻出的命令直接坏掉（例如把 `ssh -p 2222`
的端口、`gcc -pthread` 的编译旗标当密码吞了），所以裸 `-p`（带空格/无引号，与
端口/旗标歧义）不捕，只捕 `-p'…'`/`-p"…"`（带引号，几乎必是 mysql/psql 密码）。

纯函数、无副作用、独立可测。规则按「先命中先替换」顺序应用。
"""

from __future__ import annotations

import re
from typing import List, Tuple

# (编译正则, 替换模板)，按顺序应用。
_PATTERNS: List[Tuple[re.Pattern, str]] = [
    # AWS access key id：AKIA + 16 位大写/数字
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[AWS_KEY]"),
    # GitHub fine-grained PAT（github_pat_…）
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[GH_TOKEN]"),
    # GitHub 经典 token（ghp_/gho_/ghu_/ghs_/ghr_）
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[GH_TOKEN]"),
    # Authorization: Bearer <jwt/token>
    (re.compile(r"\bBearer\s+[A-Za-z0-9._\-]+", re.IGNORECASE), "Bearer [REDACTED]"),
    # Authorization: Basic <base64>
    (re.compile(r"\bBasic\s+[A-Za-z0-9+/=]{6,}", re.IGNORECASE), "Basic [REDACTED]"),
    # URL 内嵌凭据 scheme://user:pass@host
    (re.compile(r"(://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
    # curl -u user:pass
    (re.compile(r"(-u)\s+[^\s:]+:[^\s]+", re.IGNORECASE), r"\1 [REDACTED]"),
    # mysql/psql 风格 -p'…' / -p"…"（带引号才捕——裸 -p 与端口/旗标歧义，不捕）
    (re.compile(r"(-p)(['\"])[^'\"]*\2", re.IGNORECASE), r"\1[REDACTED]"),
    # 长参数 --password=… / --token … / --api-key=…（长旗名无歧义，= 与空格两种都捕）
    (re.compile(r"--(password|passwd|token|secret|api-key|apikey)\b(\s*=\s*|\s+)[^\s'\"]+",
                re.IGNORECASE),
     r"--\1\2[REDACTED]"),
    # KEY=VALUE：key 含 SECRET/TOKEN/PASSWORD/API_KEY/ACCESS_KEY 等（含 AWS_SECRET_ACCESS_KEY=）
    (re.compile(
        r"\b([A-Za-z_][A-Za-z0-9_]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY"
        r"|ACCESS_?KEY|PRIVATE_?KEY)[A-Za-z0-9_]*)\s*=\s*([^\s'\"]+)",
        re.IGNORECASE),
     r"\1=[REDACTED]"),
]


def redact(line: str) -> str:
    """把 line 里的常见密钥形状替换成占位符，返回脱敏后的字符串。无密钥则原样返回。"""
    out = line
    for pat, repl in _PATTERNS:
        out = pat.sub(repl, out)
    return out
