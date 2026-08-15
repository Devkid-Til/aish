"""命令历史脱敏门禁（redact）测试：常见密钥形状被替换，歧义形状不被误杀。

核心承诺：写盘前的 last line of defense——常见密钥（AWS key / GH token / Bearer /
Basic / URL 内嵌凭据 / -u user:pass / -p'…' / --password=… / KEY=VALUE）换占位符；
歧义形状（裸 -p 端口、-pthread 旗标）宁可漏不可误杀。
"""

from __future__ import annotations

from aish.redact import redact


def test_aws_access_key_redacted():
    assert redact("AKIA1234567890ABCDEF") == "[AWS_KEY]"


def test_github_token_redacted():
    tok = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    out = redact(f"git push https://{tok}@github.com/o/r.git")
    assert tok not in out
    assert "[GH_TOKEN]" in out


def test_github_fine_grained_pat_redacted():
    out = redact("curl -H 'Authorization: token github_pat_1234567890ABCDEFGHIJKLMNOPQRSTUVWXYZ' x")
    assert "github_pat_" not in out
    assert "[GH_TOKEN]" in out


def test_bearer_redacted():
    out = redact("curl -H 'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.def' https://x")
    assert "eyJhbGciOiJIUzI1NiJ9.abc.def" not in out
    assert "Bearer [REDACTED]" in out


def test_basic_auth_redacted():
    out = redact("curl -H 'Authorization: Basic dXNlcjpwYXNzd29yZA==' https://x")
    assert "dXNlcjpwYXNzd29yZA==" not in out
    assert "Basic [REDACTED]" in out


def test_url_embedded_creds_redacted():
    out = redact("git clone https://alice:hunter2@example.com/repo.git")
    assert "alice:hunter2" not in out
    assert "https://[REDACTED]@example.com/repo.git" in out


def test_curl_user_pass_redacted():
    out = redact("curl -u admin:secret123 https://x")
    assert "admin:secret123" not in out
    assert "-u [REDACTED]" in out


def test_mysql_quoted_password_redacted():
    assert redact("mysql -uroot -p'sekret' db") == "mysql -uroot -p[REDACTED] db"


def test_long_flag_password_and_token_redacted():
    out = redact("someapp --password=hunter2 --token abc123")
    assert "hunter2" not in out and "abc123" not in out
    assert "--password=[REDACTED]" in out and "--token [REDACTED]" in out


def test_env_secret_key_value_redacted():
    out = redact("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCY EXAMPLE")
    assert "wJalrXUtnFEMI" not in out
    assert "AWS_SECRET_ACCESS_KEY=[REDACTED]" in out
    assert " EXAMPLE" in out


def test_plain_command_unchanged():
    assert redact("git status") == "git status"
    assert redact("ls -la /tmp") == "ls -la /tmp"


def test_ambiguous_bare_dash_p_not_redacted():
    """裸 -p 与端口/旗标歧义：ssh -p 端口、gcc -pthread 都别误杀。"""
    assert redact("ssh -p 2222 host") == "ssh -p 2222 host"
    assert redact("gcc -pthread foo.c") == "gcc -pthread foo.c"
