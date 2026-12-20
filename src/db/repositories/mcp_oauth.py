"""MCP OAuth 2.1 PostgreSQL 数据访问层（负责 ORM 读写、行锁串行化与原子核销）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.mcp_oauth_models import (
    MCPOAuthClient,
    MCPOAuthCode,
    MCPOAuthOTPEvent,
    MCPOAuthPendingAuth,
    MCPOAuthToken,
)


class MCPOAuthRepository:
    """封装 MCP OAuth 客户端、待确认授权事务、限流事件、授权码与令牌的 PostgreSQL 存取。"""

    # ---- Clients ----

    async def get_client(self, session: AsyncSession, client_id: str) -> MCPOAuthClient | None:
        return await session.get(MCPOAuthClient, client_id)

    async def save_client(
        self,
        session: AsyncSession,
        *,
        client_id: str,
        client_secret_enc: str | None,
        client_name: str | None,
        client_metadata: dict[str, Any],
    ) -> MCPOAuthClient:
        existing = await session.get(MCPOAuthClient, client_id)
        if existing is not None:
            existing.client_secret_enc = client_secret_enc
            existing.client_name = client_name
            existing.client_metadata = client_metadata
            await session.flush()
            return existing
        row = MCPOAuthClient(
            client_id=client_id,
            client_secret_enc=client_secret_enc,
            client_name=client_name,
            client_metadata=client_metadata,
        )
        session.add(row)
        await session.flush()
        return row

    async def touch_client(self, session: AsyncSession, client_id: str, used_at: datetime) -> None:
        await session.execute(
            update(MCPOAuthClient)
            .where(MCPOAuthClient.client_id == client_id)
            .values(last_used_at=used_at)
        )

    async def count_clients(self, session: AsyncSession) -> int:
        res = await session.execute(select(func.count()).select_from(MCPOAuthClient))
        return int(res.scalar_one())

    async def prune_stale_clients(self, session: AsyncSession, cutoff: datetime) -> int:
        res = await session.execute(
            delete(MCPOAuthClient).where(
                MCPOAuthClient.last_used_at.is_(None),
                MCPOAuthClient.created_at < cutoff,
            )
        )
        return int(res.rowcount or 0)

    async def evict_oldest_unused_client(self, session: AsyncSession) -> bool:
        """槽位已满时淘汰最早注册且从未完成授权的 DCR 客户端，防止未认证注册占坑 DoS。"""
        subq = (
            select(MCPOAuthClient.client_id)
            .where(MCPOAuthClient.last_used_at.is_(None))
            .order_by(MCPOAuthClient.created_at.asc())
            .limit(1)
            .scalar_subquery()
        )
        res = await session.execute(
            delete(MCPOAuthClient).where(MCPOAuthClient.client_id == subq)
        )
        return bool(res.rowcount)

    # ---- Pending Auths (OTP Consent Transactions) ----

    async def create_pending_auth(
        self,
        session: AsyncSession,
        *,
        txn_id: str,
        csrf_token_hash: str,
        client_id: str,
        client_name: str | None,
        redirect_uri: str,
        redirect_uri_provided_explicitly: bool,
        state: str | None,
        scopes: list[str],
        code_challenge: str,
        resource: str | None,
        expires_at: datetime,
    ) -> MCPOAuthPendingAuth:
        row = MCPOAuthPendingAuth(
            txn_id=txn_id,
            csrf_token_hash=csrf_token_hash,
            client_id=client_id,
            client_name=client_name,
            redirect_uri=redirect_uri,
            redirect_uri_provided_explicitly=redirect_uri_provided_explicitly,
            state=state,
            scopes=scopes,
            code_challenge=code_challenge,
            resource=resource,
            expires_at=expires_at,
        )
        session.add(row)
        await session.flush()
        return row

    async def get_pending_auth(
        self,
        session: AsyncSession,
        txn_id: str,
    ) -> MCPOAuthPendingAuth | None:
        return await session.get(MCPOAuthPendingAuth, txn_id)

    async def get_pending_auth_for_update(
        self,
        session: AsyncSession,
        txn_id: str,
    ) -> MCPOAuthPendingAuth | None:
        """加行级排他锁读取待确认事务，串行化同一事务上的并发验证码发送与校验。"""
        res = await session.execute(
            select(MCPOAuthPendingAuth)
            .where(MCPOAuthPendingAuth.txn_id == txn_id)
            .with_for_update()
        )
        return res.scalar_one_or_none()

    async def set_pending_otp(
        self,
        session: AsyncSession,
        *,
        txn_id: str,
        otp_hash: str,
        sent_at: datetime,
        otp_expires_at: datetime,
    ) -> None:
        await session.execute(
            update(MCPOAuthPendingAuth)
            .where(MCPOAuthPendingAuth.txn_id == txn_id)
            .values(
                otp_hash=otp_hash,
                otp_sent_at=sent_at,
                otp_expires_at=otp_expires_at,
                otp_attempts=0,
                otp_send_count=MCPOAuthPendingAuth.otp_send_count + 1,
            )
        )

    async def increment_otp_attempts(self, session: AsyncSession, txn_id: str) -> int:
        res = await session.execute(
            update(MCPOAuthPendingAuth)
            .where(MCPOAuthPendingAuth.txn_id == txn_id)
            .values(otp_attempts=MCPOAuthPendingAuth.otp_attempts + 1)
            .returning(MCPOAuthPendingAuth.otp_attempts)
        )
        val = res.scalar_one_or_none()
        return int(val or 0)

    async def invalidate_pending_otp(
        self,
        session: AsyncSession,
        txn_id: str,
        *,
        expected_otp_hash: str | None = None,
    ) -> None:
        stmt = update(MCPOAuthPendingAuth).where(MCPOAuthPendingAuth.txn_id == txn_id)
        if expected_otp_hash is not None:
            stmt = stmt.where(MCPOAuthPendingAuth.otp_hash == expected_otp_hash)
        await session.execute(stmt.values(otp_hash=None, otp_expires_at=None))

    async def consume_pending_auth(
        self,
        session: AsyncSession,
        txn_id: str,
        now: datetime,
    ) -> MCPOAuthPendingAuth | None:
        """原子删除并返回尚未过期的待确认授权事务（用于拒绝授权）。"""
        res = await session.execute(
            delete(MCPOAuthPendingAuth)
            .where(
                MCPOAuthPendingAuth.txn_id == txn_id,
                MCPOAuthPendingAuth.expires_at > now,
            )
            .returning(MCPOAuthPendingAuth)
        )
        return res.scalar_one_or_none()

    async def consume_verified_pending_auth(
        self,
        session: AsyncSession,
        *,
        txn_id: str,
        expected_otp_hash: str,
        max_attempts: int,
        now: datetime,
    ) -> MCPOAuthPendingAuth | None:
        """纵深防御原子核销：仅在事务未过期、OTP 匹配未过期且未达试错上限时删除并返回。"""
        res = await session.execute(
            delete(MCPOAuthPendingAuth)
            .where(
                MCPOAuthPendingAuth.txn_id == txn_id,
                MCPOAuthPendingAuth.expires_at > now,
                MCPOAuthPendingAuth.otp_hash == expected_otp_hash,
                MCPOAuthPendingAuth.otp_expires_at > now,
                MCPOAuthPendingAuth.otp_attempts < max_attempts,
            )
            .returning(MCPOAuthPendingAuth)
        )
        return res.scalar_one_or_none()

    async def prune_expired_pending_auths(self, session: AsyncSession, now: datetime) -> int:
        res = await session.execute(
            delete(MCPOAuthPendingAuth).where(MCPOAuthPendingAuth.expires_at <= now)
        )
        return int(res.rowcount or 0)

    # ---- Persistent Global OTP Rate-Limit Events ----

    async def lock_global_otp_quota(self, session: AsyncSession, *, lock_key: int) -> None:
        """获取 PostgreSQL 事务级建议锁，串行化全局验证码配额预占，杜绝并发 TOCTOU 绕过。"""
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": lock_key},
        )

    async def record_otp_event(self, session: AsyncSession, sent_at: datetime) -> None:
        session.add(MCPOAuthOTPEvent(sent_at=sent_at))
        await session.flush()

    async def count_recent_otp_events(self, session: AsyncSession, since: datetime) -> int:
        res = await session.execute(
            select(func.count())
            .select_from(MCPOAuthOTPEvent)
            .where(MCPOAuthOTPEvent.sent_at >= since)
        )
        return int(res.scalar_one())

    async def prune_old_otp_events(self, session: AsyncSession, cutoff: datetime) -> int:
        res = await session.execute(
            delete(MCPOAuthOTPEvent).where(MCPOAuthOTPEvent.sent_at < cutoff)
        )
        return int(res.rowcount or 0)

    # ---- Authorization Codes ----

    async def create_auth_code(
        self,
        session: AsyncSession,
        *,
        code_hash: str,
        client_id: str,
        scopes: list[str],
        code_challenge: str,
        redirect_uri: str,
        redirect_uri_provided_explicitly: bool,
        resource: str | None,
        subject: str | None,
        expires_at: datetime,
    ) -> MCPOAuthCode:
        row = MCPOAuthCode(
            code_hash=code_hash,
            client_id=client_id,
            scopes=scopes,
            code_challenge=code_challenge,
            redirect_uri=redirect_uri,
            redirect_uri_provided_explicitly=redirect_uri_provided_explicitly,
            resource=resource,
            subject=subject,
            expires_at=expires_at,
        )
        session.add(row)
        await session.flush()
        return row

    async def get_valid_auth_code(
        self,
        session: AsyncSession,
        *,
        code_hash: str,
        client_id: str,
        now: datetime,
    ) -> MCPOAuthCode | None:
        res = await session.execute(
            select(MCPOAuthCode).where(
                MCPOAuthCode.code_hash == code_hash,
                MCPOAuthCode.client_id == client_id,
                MCPOAuthCode.expires_at > now,
            )
        )
        return res.scalar_one_or_none()

    async def consume_auth_code(
        self,
        session: AsyncSession,
        *,
        code_hash: str,
        client_id: str,
        now: datetime,
    ) -> MCPOAuthCode | None:
        """原子删除并返回有效的授权码，确保授权码严格单次使用。"""
        res = await session.execute(
            delete(MCPOAuthCode)
            .where(
                MCPOAuthCode.code_hash == code_hash,
                MCPOAuthCode.client_id == client_id,
                MCPOAuthCode.expires_at > now,
            )
            .returning(MCPOAuthCode)
        )
        return res.scalar_one_or_none()

    async def prune_expired_auth_codes(self, session: AsyncSession, now: datetime) -> int:
        res = await session.execute(delete(MCPOAuthCode).where(MCPOAuthCode.expires_at <= now))
        return int(res.rowcount or 0)

    # ---- Access & Refresh Tokens ----

    async def create_token_pair(
        self,
        session: AsyncSession,
        *,
        family_id: str,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        subject: str | None,
        access_token_hash: str,
        access_expires_at: datetime,
        refresh_token_hash: str,
        refresh_expires_at: datetime,
    ) -> None:
        session.add_all(
            [
                MCPOAuthToken(
                    token_hash=access_token_hash,
                    token_type="access",
                    family_id=family_id,
                    client_id=client_id,
                    scopes=scopes,
                    resource=resource,
                    subject=subject,
                    expires_at=access_expires_at,
                ),
                MCPOAuthToken(
                    token_hash=refresh_token_hash,
                    token_type="refresh",
                    family_id=family_id,
                    client_id=client_id,
                    scopes=scopes,
                    resource=resource,
                    subject=subject,
                    expires_at=refresh_expires_at,
                ),
            ]
        )
        await session.flush()

    async def get_active_token(
        self,
        session: AsyncSession,
        *,
        token_hash: str,
        token_type: str,
        now: datetime,
        client_id: str | None = None,
    ) -> MCPOAuthToken | None:
        stmt = select(MCPOAuthToken).where(
            MCPOAuthToken.token_hash == token_hash,
            MCPOAuthToken.token_type == token_type,
            MCPOAuthToken.revoked_at.is_(None),
            MCPOAuthToken.expires_at > now,
        )
        if client_id is not None:
            stmt = stmt.where(MCPOAuthToken.client_id == client_id)
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_refresh_token_record(
        self,
        session: AsyncSession,
        *,
        token_hash: str,
        client_id: str,
        now: datetime,
    ) -> MCPOAuthToken | None:
        """读取未过期的 Refresh Token（含已吊销记录），供轮换重放检测与幂等吊销使用。"""
        res = await session.execute(
            select(MCPOAuthToken).where(
                MCPOAuthToken.token_hash == token_hash,
                MCPOAuthToken.token_type == "refresh",
                MCPOAuthToken.client_id == client_id,
                MCPOAuthToken.expires_at > now,
            )
        )
        return res.scalar_one_or_none()

    async def consume_refresh_token(
        self,
        session: AsyncSession,
        *,
        token_hash: str,
        client_id: str,
        now: datetime,
    ) -> MCPOAuthToken | None:
        """原子吊销并返回有效的 Refresh Token，用于安全的 Refresh Token 轮换。"""
        res = await session.execute(
            update(MCPOAuthToken)
            .where(
                MCPOAuthToken.token_hash == token_hash,
                MCPOAuthToken.token_type == "refresh",
                MCPOAuthToken.client_id == client_id,
                MCPOAuthToken.revoked_at.is_(None),
                MCPOAuthToken.expires_at > now,
            )
            .values(revoked_at=now)
            .returning(MCPOAuthToken)
        )
        return res.scalar_one_or_none()

    async def revoke_family(
        self,
        session: AsyncSession,
        *,
        family_id: str,
        now: datetime,
    ) -> int:
        res = await session.execute(
            update(MCPOAuthToken)
            .where(
                MCPOAuthToken.family_id == family_id,
                MCPOAuthToken.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        return int(res.rowcount or 0)

    async def revoke_token(
        self,
        session: AsyncSession,
        *,
        token_hash: str,
        now: datetime,
    ) -> None:
        """吊销指定令牌及其同 family_id 关联令牌（Access 与 Refresh 双向联动）。"""
        row = await session.get(MCPOAuthToken, token_hash)
        if row is None:
            return
        await self.revoke_family(session, family_id=row.family_id, now=now)

    async def prune_expired_tokens(self, session: AsyncSession, cutoff: datetime) -> int:
        """仅清理已过期的令牌记录，保留未过期的已吊销 Refresh Token 以支持重放检测。"""
        res = await session.execute(delete(MCPOAuthToken).where(MCPOAuthToken.expires_at <= cutoff))
        return int(res.rowcount or 0)


mcp_oauth_repo = MCPOAuthRepository()
