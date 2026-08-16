"""pytest 全局夹具。

is_pkg_installed / is_installable 是模块级会话缓存（同词同会话避免重复网络查询），
测试间会串扰——同一个词在不同测试里被 mock 成不同结果（真机：miniconda 在一个
测试里已装、另一个里无包管理器）。故每个测试前清空包查询缓存。
"""

import pytest


@pytest.fixture(autouse=True)
def _clear_pkg_caches():
    from aish.executor import _clear_pkg_caches
    _clear_pkg_caches()
    yield
