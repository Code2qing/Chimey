"""MCP OAuth 2.1 PostgreSQL 事务级建议锁工具（供协议仓库与超管会话仓库共享）。"""

from __future__ import annotations

import hashlib

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def family_advisory_lock_key(family_id: str) -> int:
    """将任意 family_id 确定性映射为 PostgreSQL 64 位有符号整型建议锁键。"""
    digest = hashlib.sha256(f"chimey:mcp_oauth:family:{family_id}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


async def lock_advisory_xact(session: AsyncSession, lock_key: int) -> None:
    """获取 PostgreSQL 事务级排他建议锁（事务提交或回滚时自动释放）。"""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:lock_key)"),
        {"lock_key": lock_key},
    )


async def lock_advisory_xact_shared(session: AsyncSession, lock_key: int) -> None:
    """获取 PostgreSQL 事务级共享建议锁（用于轮换与全局全量吊销的读写串行化）。"""
    await session.execute(
        text("SELECT pg_advisory_xact_lock_shared(:lock_key)"),
        {"lock_key": lock_key},
    )
