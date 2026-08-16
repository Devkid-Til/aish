"""pytest 全局夹具。

is_pkg_installed / is_installable 是模块级会话缓存，测试间会串扰——同一个词在不同
测试里被 mock 成不同结果。故每个测试前清空内存缓存；另把配置目录指到临时目录、
每个测试前删磁盘缓存（installed_packages.json），既不污染真实 ~/.config/aish、
也不跨测试串扰。
"""

import os
import tempfile

# 测试用临时配置目录（须在 aish.config 首次 import 前设置，CONFIG_DIR 在 import 时定格）。
os.environ["AISH_CONFIG_DIR"] = tempfile.mkdtemp(prefix="aish-test-")

import pytest


@pytest.fixture(autouse=True)
def _clear_pkg_caches():
    from aish.executor import _clear_pkg_caches, _installed_cache_file
    _clear_pkg_caches()
    try:
        _installed_cache_file().unlink(missing_ok=True)   # 删磁盘缓存，防跨测试串扰
    except OSError:
        pass
    yield
