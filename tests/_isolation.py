"""测试期 PostgreSQL / async_session_factory 全局隔离工具。"""

import inspect
import sys
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

import src.db.session as db_session

_ORIG_ASYNC_SESSION_FACTORY = db_session.async_session_factory


class _FakeNestedContext:
    """兼容 async with session.begin_nested() 的异步空上下文。"""

    async def __aenter__(self) -> "_FakeNestedContext":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


def build_empty_db_session() -> AsyncMock:
    """构建默认返回空查询结果的离线模拟 AsyncSession，防止漏传 session_factory 时触发 Truthy Mock 误判。"""
    session = AsyncMock()
    empty_res = MagicMock()
    empty_res.scalar_one_or_none.return_value = None
    empty_res.scalar.return_value = None
    empty_res.scalars.return_value.all.return_value = []
    empty_res.all.return_value = []
    session.execute = AsyncMock(return_value=empty_res)
    session.begin_nested = MagicMock(return_value=_FakeNestedContext())
    return session


class FallbackSessionFactoryProxy:
    """稳定的兜底 SessionFactory 代理，将调用与统计转发给当前测试用例的离线工厂。"""

    def __init__(self, getter: Callable[[], Any]) -> None:
        self._getter = getter

    def __call__(self) -> Any:
        return self._getter()()

    def begin(self) -> Any:
        return self._getter().begin()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._getter(), name)


async def forbid_real_postgres_connect(*args: Any, **kwargs: Any) -> Any:
    """测试期间硬拦截任何真实 asyncpg 连接，防止误写本地或远端 PostgreSQL。"""
    host = kwargs.get("host") or (args[0] if args else "?")
    port = kwargs.get("port", "?")
    raise AssertionError(
        f"测试期间禁止连接真实 PostgreSQL ({host}:{port})，请注入 fake_session_factory 或 Mock"
    )


def _replace_default_arg_refs(
    obj: Any, orig: Any, replacement: Any, visited: set[int]
) -> None:
    """将已导入函数或类方法中预先绑定的默认参数 orig 替换为 replacement。"""
    if obj is None or id(obj) in visited:
        return
    visited.add(id(obj))

    if inspect.isfunction(obj):
        defaults = getattr(obj, "__defaults__", None)
        if defaults and any(d is orig for d in defaults):
            obj.__defaults__ = tuple(replacement if d is orig else d for d in defaults)
        kwdefaults = getattr(obj, "__kwdefaults__", None)
        if isinstance(kwdefaults, dict):
            for k, v in list(kwdefaults.items()):
                if v is orig:
                    kwdefaults[k] = replacement
    elif inspect.isclass(obj) and getattr(obj, "__module__", "").startswith(("src.", "scripts.", "tests.")):
        for attr in vars(obj).values():
            target = attr.__func__ if isinstance(attr, (staticmethod, classmethod)) else attr
            if inspect.isfunction(target):
                _replace_default_arg_refs(target, orig, replacement, visited)


def patch_db_references(
    mp: pytest.MonkeyPatch,
    fallback_proxy: FallbackSessionFactoryProxy,
) -> None:
    """屏蔽测试期真实 PostgreSQL 连接，并将默认 async_session_factory 全部切换到离线代理。"""
    mp.setattr(asyncpg, "connect", forbid_real_postgres_connect)
    mp.setattr(db_session, "async_session_factory", fallback_proxy)

    visited: set[int] = set()
    for mod in list(sys.modules.values()):
        mod_name = getattr(mod, "__name__", "")
        mod_dict = getattr(mod, "__dict__", None)
        if not mod_name.startswith(("src.", "scripts.", "tests.")) or not isinstance(mod_dict, dict):
            continue
        if mod_dict.get("async_session_factory") is _ORIG_ASYNC_SESSION_FACTORY:
            mp.setattr(mod, "async_session_factory", fallback_proxy)
        for member in list(mod_dict.values()):
            _replace_default_arg_refs(
                member, _ORIG_ASYNC_SESSION_FACTORY, fallback_proxy, visited
            )
