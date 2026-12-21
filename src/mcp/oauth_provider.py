"""基于 PostgreSQL 持久化的单人 MCP OAuth 2.1 Provider（协议层，授权确认事务委托给 MCPOAuthConsentService）。"""

from __future__ import annotations

import hmac
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl, ValidationError

from src.db.mcp_oauth_models import MCPOAuthClient
from src.db.repositories.mcp_oauth import MCPOAuthRepository, mcp_oauth_repo
from src.db.session import SessionFactory
from src.mcp.oauth_consent import MCPOAuthConsentService
from src.mcp.oauth_constants import (
    CLIENT_REG_ADVISORY_LOCK_KEY,
    DEFAULT_ACCESS_TOKEN_TTL_SECONDS,
    DEFAULT_REFRESH_TOKEN_TTL_SECONDS,
    MAX_REGISTERED_CLIENTS,
    MCP_OAUTH_SCOPES,
    OAUTH_CONSENT_PATH,
    OWNER_SUBJECT_PREFIX,
    STALE_CLIENT_TTL_SECONDS,
    STATIC_TOKEN_CLIENT_ID,
    TOKEN_GLOBAL_REVOKE_LOCK_KEY,
    UNUSED_CLIENT_GRACE_SECONDS,
)
from src.mcp.oauth_crypto import (
    decode_client_secret,
    encode_client_secret,
    generate_random_token,
    sha256_hex,
)
from src.mcp.oauth_telegram import OTPNotifier
from src.mcp.oauth_validators import validate_authorize_params, validate_client_registration
from src.utils.crypto import SecretDecryptError, SecretKeyConfigError

logger = logging.getLogger("chimey.mcp.oauth")


class ManagedRefreshToken(RefreshToken):
    """扩展 RefreshToken 携带家族标识与吊销状态，用于 OAuth 2.1 重放检测与幂等吊销。"""

    family_id: str
    is_revoked: bool = False


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _normalize_url(raw: str) -> str | None:
    try:
        return str(AnyHttpUrl(raw)).removesuffix("/")
    except ValidationError:
        return None


def _deserialize_client(row: MCPOAuthClient) -> OAuthClientInformationFull | None:
    try:
        secret = decode_client_secret(row.client_secret_enc)
    except (SecretDecryptError, SecretKeyConfigError) as exc:
        logger.error("MCP OAuth 客户端 %s 密钥解密失败（可能已更换加密主密钥）: %s", row.client_id, exc)
        return None
    payload: dict[str, Any] = dict(row.client_metadata)
    payload["client_id"] = row.client_id
    payload["client_secret"] = secret
    try:
        return OAuthClientInformationFull.model_validate(payload)
    except ValidationError as exc:
        logger.error("MCP OAuth 客户端 %s 元数据损坏: %s", row.client_id, exc)
        return None


class MCPOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """实现 MCP SDK OAuthAuthorizationServerProvider，并兼容静态 Bearer Token。"""

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        issuer_url: str,
        resource_server_url: str,
        owner_telegram_user_id: int,
        notifier: OTPNotifier,
        static_auth_token: str | None = None,
        access_token_ttl_seconds: int = DEFAULT_ACCESS_TOKEN_TTL_SECONDS,
        refresh_token_ttl_seconds: int = DEFAULT_REFRESH_TOKEN_TTL_SECONDS,
        scopes: tuple[str, ...] = MCP_OAUTH_SCOPES,
        repo: MCPOAuthRepository = mcp_oauth_repo,
    ) -> None:
        self._session_factory = session_factory
        self._issuer_url = issuer_url.rstrip("/")
        self._resource_server_url = resource_server_url.rstrip("/")
        self._owner_subject = f"{OWNER_SUBJECT_PREFIX}{owner_telegram_user_id}"
        self._static_token_bytes = (
            static_auth_token.strip().encode("utf-8")
            if static_auth_token and static_auth_token.strip()
            else None
        )
        self._access_token_ttl = access_token_ttl_seconds
        self._refresh_token_ttl = refresh_token_ttl_seconds
        self._scopes = scopes
        self._repo = repo
        self.consent = MCPOAuthConsentService(
            session_factory=session_factory,
            owner_telegram_user_id=owner_telegram_user_id,
            owner_subject=self._owner_subject,
            notifier=notifier,
            scopes=scopes,
            repo=repo,
        )

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        async with self._session_factory() as session:
            row = await self._repo.get_client(session, client_id)
            return _deserialize_client(row) if row is not None else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise RegistrationError("invalid_client_metadata", "client_id is required")

        metadata = client_info.model_dump(mode="json", exclude={"client_secret"})
        validate_client_registration(client_info, metadata)

        now = _utc_now()
        stale_cutoff = now - timedelta(seconds=STALE_CLIENT_TTL_SECONDS)
        secret_enc = encode_client_secret(client_info.client_secret)

        slot_exhausted = False
        grace_cutoff = now - timedelta(seconds=UNUSED_CLIENT_GRACE_SECONDS)
        async with self._session_factory() as session:
            await self._repo.lock_advisory(session, lock_key=CLIENT_REG_ADVISORY_LOCK_KEY)
            await self._repo.prune_stale_clients(session, stale_cutoff)
            existing = await self._repo.get_client(session, client_info.client_id)
            if existing is None:
                total = await self._repo.count_clients(session)
                if total >= MAX_REGISTERED_CLIENTS:
                    needed = total - MAX_REGISTERED_CLIENTS + 1
                    # 优先淘汰超过宽限期且无活跃待确认授权流程的未授权 DCR 客户端
                    evicted = await self._repo.evict_oldest_unused_clients(
                        session, limit=needed, older_than=grace_cutoff, active_pending_now=now
                    )
                    if evicted < needed:
                        evicted += await self._repo.evict_oldest_unused_clients(
                            session, limit=needed - evicted
                        )
                    if evicted < needed:
                        slot_exhausted = True
            if not slot_exhausted:
                await self._repo.save_client(
                    session,
                    client_id=client_info.client_id,
                    client_secret_enc=secret_enc,
                    client_name=client_info.client_name,
                    client_metadata=metadata,
                )
                await session.commit()
        if slot_exhausted:
            raise RegistrationError(
                "invalid_client_metadata",
                "Maximum number of authorized OAuth clients reached.",
            )

    def _resolve_target_resource(self, requested: str | None) -> str:
        if not requested:
            return self._resource_server_url
        norm_req = _normalize_url(requested)
        norm_expected = _normalize_url(self._resource_server_url)
        if norm_req is None or norm_expected is None or norm_req != norm_expected:
            raise AuthorizeError(
                "invalid_target",
                "Requested resource does not match this MCP server.",
            )
        return self._resource_server_url

    async def authorize(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
    ) -> str:
        if not client.client_id:
            raise AuthorizeError("invalid_request", "Missing client_id")
        validate_authorize_params(params.code_challenge, params.state)
        target_resource = self._resolve_target_resource(params.resource)
        txn_id = await self.consent.create_pending_auth(
            client=client,
            params=params,
            target_resource=target_resource,
        )
        return f"{self._issuer_url}{OAUTH_CONSENT_PATH}?{urlencode({'txn': txn_id})}"

    async def load_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: str,
    ) -> AuthorizationCode | None:
        if not client.client_id:
            return None
        async with self._session_factory() as session:
            row = await self._repo.get_valid_auth_code(
                session,
                code_hash=sha256_hex(authorization_code),
                client_id=client.client_id,
                now=_utc_now(),
            )
            if row is None:
                return None
            return AuthorizationCode(
                code=authorization_code,
                scopes=list(row.scopes),
                expires_at=row.expires_at.timestamp(),
                client_id=row.client_id,
                code_challenge=row.code_challenge,
                redirect_uri=AnyUrl(row.redirect_uri),
                redirect_uri_provided_explicitly=row.redirect_uri_provided_explicitly,
                resource=row.resource,
                subject=row.subject,
            )

    async def _issue_token_pair(
        self,
        session: Any,
        *,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        subject: str | None,
        now: datetime,
        family_id: str | None = None,
    ) -> OAuthToken:
        raw_access = generate_random_token(32)
        raw_refresh = generate_random_token(32)
        await self._repo.create_token_pair(
            session,
            family_id=family_id or generate_random_token(24),
            client_id=client_id,
            scopes=scopes,
            resource=resource or self._resource_server_url,
            subject=subject or self._owner_subject,
            access_token_hash=sha256_hex(raw_access),
            access_expires_at=now + timedelta(seconds=self._access_token_ttl),
            refresh_token_hash=sha256_hex(raw_refresh),
            refresh_expires_at=now + timedelta(seconds=self._refresh_token_ttl),
        )
        return OAuthToken(
            access_token=raw_access,
            token_type="Bearer",
            expires_in=self._access_token_ttl,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=raw_refresh,
        )

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        if not client.client_id:
            raise TokenError("invalid_client", "Missing client_id")
        now = _utc_now()
        token_resp: OAuthToken | None = None
        async with self._session_factory() as session:
            consumed = await self._repo.consume_auth_code(
                session,
                code_hash=sha256_hex(authorization_code.code),
                client_id=client.client_id,
                now=now,
            )
            if consumed is not None:
                await self._repo.prune_expired_tokens(session, now - timedelta(days=1))
                token_resp = await self._issue_token_pair(
                    session,
                    client_id=client.client_id,
                    scopes=list(consumed.scopes),
                    resource=consumed.resource,
                    subject=consumed.subject,
                    now=now,
                )
                await self._repo.touch_client(session, client.client_id, now)
                await session.commit()
        if token_resp is None:
            raise TokenError("invalid_grant", "Authorization code is invalid or already used.")
        return token_resp

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> RefreshToken | None:
        if not client.client_id:
            return None
        async with self._session_factory() as session:
            row = await self._repo.get_refresh_token_record(
                session,
                token_hash=sha256_hex(refresh_token),
                client_id=client.client_id,
                now=_utc_now(),
            )
            if row is None:
                return None
            return ManagedRefreshToken(
                token=refresh_token,
                client_id=row.client_id,
                scopes=list(row.scopes),
                expires_at=int(row.expires_at.timestamp()),
                resource=row.resource,
                subject=row.subject,
                family_id=row.family_id,
                is_revoked=row.revoked_at is not None,
            )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if not client.client_id:
            raise TokenError("invalid_client", "Missing client_id")
        now = _utc_now()
        token_hash = sha256_hex(refresh_token.token)
        token_resp: OAuthToken | None = None
        error_desc: str | None = None
        async with self._session_factory() as session:
            # 锁序：先取全局全量吊销共享锁，再取 per-family 排他锁，彻底消除吊销与轮换并发逃逸
            await self._repo.lock_advisory_shared(session, lock_key=TOKEN_GLOBAL_REVOKE_LOCK_KEY)
            if isinstance(refresh_token, ManagedRefreshToken):
                await self._repo.lock_family(session, family_id=refresh_token.family_id)

            # OAuth 2.1 §4.3.1 重放检测：已吊销/已轮换的 Refresh Token 再次提交时立即吊销整个家族
            if isinstance(refresh_token, ManagedRefreshToken) and refresh_token.is_revoked:
                await self._repo.revoke_family(session, family_id=refresh_token.family_id, now=now)
                await session.commit()
                logger.warning(
                    "检测到已轮换 Refresh Token 重放，已吊销令牌家族 (client_id=%s)",
                    client.client_id,
                )
                error_desc = "Refresh token has been revoked or reused."
            else:
                consumed = await self._repo.consume_refresh_token(
                    session,
                    token_hash=token_hash,
                    client_id=client.client_id,
                    now=now,
                )
                if consumed is None:
                    if isinstance(refresh_token, ManagedRefreshToken):
                        await self._repo.revoke_family(
                            session, family_id=refresh_token.family_id, now=now
                        )
                        await session.commit()
                    error_desc = "Refresh token is invalid, expired, or rotated."
                else:
                    await self._repo.prune_expired_tokens(session, now - timedelta(days=1))
                    token_resp = await self._issue_token_pair(
                        session,
                        client_id=client.client_id,
                        scopes=scopes or list(consumed.scopes),
                        resource=consumed.resource,
                        subject=consumed.subject,
                        now=now,
                        family_id=consumed.family_id,
                    )
                    await self._repo.touch_client(session, client.client_id, now)
                    await session.commit()

        if token_resp is None:
            raise TokenError("invalid_grant", error_desc or "Invalid refresh token.")
        return token_resp

    async def load_access_token(self, token: str) -> AccessToken | None:
        if not token:
            return None
        if self._static_token_bytes is not None and hmac.compare_digest(
            token.encode("utf-8"), self._static_token_bytes
        ):
            return AccessToken(
                token=token,
                client_id=STATIC_TOKEN_CLIENT_ID,
                scopes=list(self._scopes),
                expires_at=None,
                resource=self._resource_server_url,
                subject=self._owner_subject,
            )

        async with self._session_factory() as session:
            row = await self._repo.get_active_token(
                session,
                token_hash=sha256_hex(token),
                token_type="access",
                now=_utc_now(),
            )
            if row is None:
                return None
            return AccessToken(
                token=token,
                client_id=row.client_id,
                scopes=list(row.scopes),
                expires_at=int(row.expires_at.timestamp()),
                resource=row.resource,
                subject=row.subject,
            )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if token.client_id == STATIC_TOKEN_CLIENT_ID:
            return
        async with self._session_factory() as session:
            await self._repo.revoke_token(
                session,
                token_hash=sha256_hex(token.token),
                now=_utc_now(),
            )
            await session.commit()
