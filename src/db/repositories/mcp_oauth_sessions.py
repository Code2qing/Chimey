"""MCP OAuth 活跃授权会话查询与管理员主动吊销仓库（供 Telegram 超管控制台使用）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.mcp_oauth_models import MCPOAuthClient, MCPOAuthToken
from src.db.repositories.mcp_oauth_locks import family_advisory_lock_key, lock_advisory_xact


@dataclass(frozen=True, slots=True)
class MCPOAuthSessionSummary:
    """按 token family_id 聚合的活跃 MCP OAuth 授权会话摘要。"""

    family_id: str
    client_id: str
    client_name: str | None
    created_at: datetime
    last_activity_at: datetime
    expires_at: datetime
    active_token_count: int


class MCPOAuthSessionRepository:
    """面向超管控制台的只读会话列表与强制吊销操作。"""

    async def list_active_sessions(
        self,
        session: AsyncSession,
        now: datetime,
        *,
        limit: int = 200,
    ) -> list[MCPOAuthSessionSummary]:
        """按最近活跃时间倒序列出未吊销且未过期的 OAuth 授权会话家族（带上限保护）。"""
        stmt = (
            select(
                MCPOAuthToken.family_id,
                MCPOAuthToken.client_id,
                MCPOAuthClient.client_name,
                func.min(MCPOAuthToken.created_at).label("created_at"),
                func.max(MCPOAuthToken.created_at).label("last_activity_at"),
                func.max(MCPOAuthToken.expires_at).label("expires_at"),
                func.count(MCPOAuthToken.token_hash).label("active_token_count"),
            )
            .outerjoin(MCPOAuthClient, MCPOAuthClient.client_id == MCPOAuthToken.client_id)
            .where(
                MCPOAuthToken.revoked_at.is_(None),
                MCPOAuthToken.expires_at > now,
            )
            .group_by(
                MCPOAuthToken.family_id,
                MCPOAuthToken.client_id,
                MCPOAuthClient.client_name,
            )
            .order_by(func.max(MCPOAuthToken.created_at).desc())
            .limit(max(1, limit))
        )
        rows = (await session.execute(stmt)).all()
        return [
            MCPOAuthSessionSummary(
                family_id=row.family_id,
                client_id=row.client_id,
                client_name=row.client_name,
                created_at=row.created_at,
                last_activity_at=row.last_activity_at,
                expires_at=row.expires_at,
                active_token_count=int(row.active_token_count),
            )
            for row in rows
        ]

    async def revoke_session_family(
        self,
        session: AsyncSession,
        *,
        family_id: str,
        now: datetime,
    ) -> int:
        """加 per-family 建议锁后强制吊销指定 family_id 下的全部未吊销令牌（与轮换严格串行）。"""
        await lock_advisory_xact(session, family_advisory_lock_key(family_id))
        res = await session.execute(
            update(MCPOAuthToken)
            .where(
                MCPOAuthToken.family_id == family_id,
                MCPOAuthToken.revoked_at.is_(None),
                MCPOAuthToken.expires_at > now,
            )
            .values(revoked_at=now)
        )
        return int(res.rowcount or 0)

    async def revoke_all_active_sessions(
        self,
        session: AsyncSession,
        now: datetime,
        *,
        global_lock_key: int | None = None,
    ) -> int:
        """加全局排他建议锁后强制吊销全部活跃 MCP OAuth 令牌，杜绝与并发轮换竞态逃逸。"""
        if global_lock_key is not None:
            await lock_advisory_xact(session, global_lock_key)
        res = await session.execute(
            update(MCPOAuthToken)
            .where(
                MCPOAuthToken.revoked_at.is_(None),
                MCPOAuthToken.expires_at > now,
            )
            .values(revoked_at=now)
        )
        return int(res.rowcount or 0)


mcp_oauth_session_repo = MCPOAuthSessionRepository()
