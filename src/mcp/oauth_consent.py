"""MCP OAuth 2.1 单人 Telegram 一次性验证码授权事务服务。"""

from __future__ import annotations

import hmac
import inspect
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from mcp.server.auth.provider import AuthorizationParams, AuthorizeError, construct_redirect_uri
from mcp.shared.auth import OAuthClientInformationFull
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.mcp_oauth_models import MCPOAuthPendingAuth
from src.db.repositories.mcp_oauth import MCPOAuthRepository, mcp_oauth_repo
from src.db.session import SessionFactory
from src.i18n import t
from src.mcp.oauth_constants import (
    AUTH_CODE_TTL_SECONDS,
    MAX_PENDING_AUTHS,
    MCP_OAUTH_SCOPES,
    OTP_ADVISORY_LOCK_KEY,
    OTP_COOLDOWN_SECONDS,
    OTP_DIGITS,
    OTP_GLOBAL_MAX_SENDS,
    OTP_GLOBAL_WINDOW_SECONDS,
    OTP_MAX_ATTEMPTS,
    OTP_MAX_SENDS_PER_TXN,
    OTP_TTL_SECONDS,
    PENDING_AUTH_ADVISORY_LOCK_KEY,
    PENDING_AUTH_TTL_SECONDS,
)
from src.mcp.oauth_crypto import (
    generate_numeric_otp,
    generate_random_token,
    hmac_otp_hash,
    sha256_hex,
    verify_otp_hash,
)
from src.mcp.oauth_telegram import OTPDeliveryError, OTPNotifier


class OAuthConsentError(ValueError):
    """授权确认页交互错误基类。"""


class PendingAuthNotFoundError(OAuthConsentError):
    """授权事务不存在或已过期。"""


class OTPRateLimitError(OAuthConsentError):
    """触发验证码发送冷却或全局限流。"""

    def __init__(self, message: str, *, retry_after: int = 0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class OTPVerificationError(OAuthConsentError):
    """验证码校验失败（错误、过期或超限）。"""


@dataclass(frozen=True, slots=True)
class PendingAuthView:
    """渲染授权确认页所需的只读快照。"""

    txn_id: str
    client_id: str
    client_name: str
    redirect_uri: str
    scopes: tuple[str, ...]
    otp_sent: bool
    otp_send_count: int
    otp_max_sends: int
    cooldown_remaining: int
    expires_in_seconds: int


@dataclass(frozen=True, slots=True)
class _ReservedOTP:
    otp_code: str
    otp_hash: str
    client_name: str
    redirect_uri: str
    view: PendingAuthView


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _notifier_accepts_locale(notifier: OTPNotifier) -> bool:
    try:
        params = inspect.signature(notifier.send_otp).parameters
    except (TypeError, ValueError):
        return False
    return "locale" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _build_pending_view(row: MCPOAuthPendingAuth, now: datetime) -> PendingAuthView:
    cooldown_remaining = 0
    if row.otp_sent_at is not None:
        elapsed = (now - row.otp_sent_at).total_seconds()
        cooldown_remaining = max(0, int(OTP_COOLDOWN_SECONDS - elapsed))
    expires_in = max(0, int((row.expires_at - now).total_seconds()))
    return PendingAuthView(
        txn_id=row.txn_id,
        client_id=row.client_id,
        client_name=row.client_name or row.client_id,
        redirect_uri=row.redirect_uri,
        scopes=tuple(row.scopes or MCP_OAUTH_SCOPES),
        otp_sent=bool(row.otp_hash and row.otp_expires_at and row.otp_expires_at > now),
        otp_send_count=row.otp_send_count,
        otp_max_sends=OTP_MAX_SENDS_PER_TXN,
        cooldown_remaining=cooldown_remaining,
        expires_in_seconds=expires_in,
    )


class MCPOAuthConsentService:
    """管理 OAuth 授权确认页的事务生命周期、CSRF 绑定与 Telegram 一次性验证码核销。"""

    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        owner_telegram_user_id: int,
        owner_subject: str,
        notifier: OTPNotifier,
        scopes: tuple[str, ...] = MCP_OAUTH_SCOPES,
        repo: MCPOAuthRepository = mcp_oauth_repo,
    ) -> None:
        self._session_factory = session_factory
        self._owner_user_id = owner_telegram_user_id
        self._owner_subject = owner_subject
        self._notifier = notifier
        self._scopes = scopes
        self._repo = repo

    async def create_pending_auth(
        self,
        *,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
        target_resource: str,
    ) -> str:
        """创建待确认授权事务并返回事务 ID。"""
        if not client.client_id:
            raise AuthorizeError("invalid_request", "Missing client_id")
        txn_id = generate_random_token(32)
        csrf_token = generate_random_token(32)
        now = _utc_now()
        scopes = list(params.scopes) if params.scopes else list(self._scopes)

        async with self._session_factory() as session:
            await self._repo.lock_advisory(session, lock_key=PENDING_AUTH_ADVISORY_LOCK_KEY)
            await self._repo.prune_expired_pending_auths(session, now)
            total_pending = await self._repo.count_pending_auths(session)
            if total_pending >= MAX_PENDING_AUTHS:
                excess = total_pending - MAX_PENDING_AUTHS + 1
                await self._repo.evict_oldest_pending_auths(session, limit=excess)
            await self._repo.create_pending_auth(
                session,
                txn_id=txn_id,
                csrf_token_hash=sha256_hex(csrf_token),
                client_id=client.client_id,
                client_name=client.client_name,
                redirect_uri=str(params.redirect_uri),
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                state=params.state,
                scopes=scopes,
                code_challenge=params.code_challenge,
                resource=target_resource,
                expires_at=now + timedelta(seconds=PENDING_AUTH_TTL_SECONDS),
            )
            await session.commit()
        return txn_id

    async def prepare_consent_page(
        self,
        txn_id: str,
        *,
        existing_cookie_token: str | None = None,
        locale: str | None = None,
    ) -> tuple[PendingAuthView, str]:
        """加载授权确认页并签发或复用绑定到该事务的 CSRF 令牌。"""
        now = _utc_now()
        async with self._session_factory() as session:
            row = await self._repo.get_pending_auth_for_update(session, txn_id)
            if row is None or row.expires_at <= now:
                raise PendingAuthNotFoundError(t("mcp.consent.pending_not_found", locale))
            if existing_cookie_token and hmac.compare_digest(
                sha256_hex(existing_cookie_token), row.csrf_token_hash
            ):
                return _build_pending_view(row, now), existing_cookie_token
            csrf_token = generate_random_token(32)
            row.csrf_token_hash = sha256_hex(csrf_token)
            await session.commit()
            return _build_pending_view(row, now), csrf_token

    async def get_pending_view(self, txn_id: str, *, locale: str | None = None) -> PendingAuthView:
        now = _utc_now()
        async with self._session_factory() as session:
            row = await self._repo.get_pending_auth(session, txn_id)
            if row is None or row.expires_at <= now:
                raise PendingAuthNotFoundError(t("mcp.consent.pending_not_found", locale))
            return _build_pending_view(row, now)

    async def verify_csrf_token(
        self,
        txn_id: str,
        *,
        cookie_token: str | None,
        form_token: str | None,
    ) -> bool:
        if not cookie_token or not form_token:
            return False
        if not hmac.compare_digest(cookie_token, form_token):
            return False
        now = _utc_now()
        async with self._session_factory() as session:
            row = await self._repo.get_pending_auth(session, txn_id)
            if row is None or row.expires_at <= now:
                return False
            return hmac.compare_digest(sha256_hex(form_token), row.csrf_token_hash)

    @staticmethod
    def _validate_otp_send_limits(
        row: MCPOAuthPendingAuth,
        *,
        now: datetime,
        recent_global_sends: int,
        locale: str | None = None,
    ) -> None:
        if row.otp_send_count >= OTP_MAX_SENDS_PER_TXN:
            raise OTPRateLimitError(t("mcp.consent.max_sends", locale))
        if row.otp_sent_at is not None:
            elapsed = (now - row.otp_sent_at).total_seconds()
            if elapsed < OTP_COOLDOWN_SECONDS:
                wait_sec = max(1, int(OTP_COOLDOWN_SECONDS - elapsed))
                raise OTPRateLimitError(
                    t("mcp.consent.cooldown", locale, seconds=wait_sec),
                    retry_after=wait_sec,
                )
        if recent_global_sends >= OTP_GLOBAL_MAX_SENDS:
            raise OTPRateLimitError(
                t("mcp.consent.global_limit", locale),
                retry_after=OTP_COOLDOWN_SECONDS,
            )

    async def _reserve_otp_slot(
        self, txn_id: str, now: datetime, *, locale: str | None = None
    ) -> _ReservedOTP:
        """短事务原子预占：加全局建议锁与行锁校验限流、落库验证码哈希与事件后立即释放连接。"""
        async with self._session_factory() as session:
            await self._repo.lock_global_otp_quota(session, lock_key=OTP_ADVISORY_LOCK_KEY)
            row = await self._repo.get_pending_auth_for_update(session, txn_id)
            if row is None or row.expires_at <= now:
                raise PendingAuthNotFoundError(t("mcp.consent.pending_not_found", locale))

            window_start = now - timedelta(seconds=OTP_GLOBAL_WINDOW_SECONDS)
            await self._repo.prune_old_otp_events(session, window_start)
            recent_sends = await self._repo.count_recent_otp_events(session, window_start)
            self._validate_otp_send_limits(
                row, now=now, recent_global_sends=recent_sends, locale=locale
            )

            otp_code = generate_numeric_otp()
            otp_hash = hmac_otp_hash(txn_id, otp_code)
            await self._repo.set_pending_otp(
                session,
                txn_id=txn_id,
                otp_hash=otp_hash,
                sent_at=now,
                otp_expires_at=now + timedelta(seconds=OTP_TTL_SECONDS),
            )
            await self._repo.record_otp_event(session, now)
            await session.commit()

            refreshed = await self._repo.get_pending_auth(session, txn_id)
            if refreshed is None:
                raise PendingAuthNotFoundError(t("mcp.consent.pending_processed", locale))
            return _ReservedOTP(
                otp_code=otp_code,
                otp_hash=otp_hash,
                client_name=refreshed.client_name or refreshed.client_id,
                redirect_uri=refreshed.redirect_uri,
                view=_build_pending_view(refreshed, now),
            )

    async def send_otp(self, txn_id: str, *, locale: str | None = None) -> PendingAuthView:
        """两阶段发送验证码：先短事务锁定配额并释放数据库连接，再调用 Telegram API。"""
        now = _utc_now()
        reserved = await self._reserve_otp_slot(txn_id, now, locale=locale)
        send_kwargs: dict[str, object] = {
            "user_id": self._owner_user_id,
            "code": reserved.otp_code,
            "client_name": reserved.client_name,
            "redirect_uri": reserved.redirect_uri,
            "expires_in_seconds": OTP_TTL_SECONDS,
        }
        if _notifier_accepts_locale(self._notifier):
            send_kwargs["locale"] = locale
        try:
            await self._notifier.send_otp(**send_kwargs)  # type: ignore[arg-type]
        except OTPDeliveryError as exc:
            async with self._session_factory() as session:
                await self._repo.invalidate_pending_otp(
                    session, txn_id, expected_otp_hash=reserved.otp_hash
                )
                await session.commit()
            raise OAuthConsentError(str(exc)) from exc

        return reserved.view

    async def _validate_pending_otp_state(
        self,
        session: AsyncSession,
        row: MCPOAuthPendingAuth | None,
        txn_id: str,
        now: datetime,
        *,
        locale: str | None = None,
    ) -> tuple[MCPOAuthPendingAuth, str]:
        if row is None or row.expires_at <= now:
            raise PendingAuthNotFoundError(t("mcp.consent.pending_not_found", locale))
        if not row.otp_hash or row.otp_expires_at is None:
            raise OTPVerificationError(t("mcp.consent.need_send", locale))
        if row.otp_expires_at <= now:
            await self._repo.invalidate_pending_otp(session, txn_id)
            await session.commit()
            raise OTPVerificationError(t("mcp.consent.otp_expired", locale))
        if row.otp_attempts >= OTP_MAX_ATTEMPTS:
            await self._repo.invalidate_pending_otp(session, txn_id)
            await session.commit()
            raise OTPVerificationError(t("mcp.consent.otp_attempts_revoked", locale))
        return row, row.otp_hash

    async def verify_otp_and_issue_code(
        self, txn_id: str, submitted_code: str, *, locale: str | None = None
    ) -> str:
        """行锁串行校验一次性验证码，通过后原子核销事务并签发单次授权码。"""
        clean_code = (submitted_code or "").strip()
        if not clean_code:
            raise OTPVerificationError(t("mcp.consent.otp_empty", locale, digits=OTP_DIGITS))

        now = _utc_now()
        async with self._session_factory() as session:
            row, expected_hash = await self._validate_pending_otp_state(
                session,
                await self._repo.get_pending_auth_for_update(session, txn_id),
                txn_id,
                now,
                locale=locale,
            )
            if not verify_otp_hash(txn_id, clean_code, expected_hash):
                attempts = await self._repo.increment_otp_attempts(session, txn_id)
                remaining = max(0, OTP_MAX_ATTEMPTS - attempts)
                if remaining == 0:
                    await self._repo.invalidate_pending_otp(session, txn_id)
                await session.commit()
                if remaining == 0:
                    raise OTPVerificationError(t("mcp.consent.otp_wrong_revoked", locale))
                raise OTPVerificationError(
                    t("mcp.consent.otp_wrong_remaining", locale, remaining=remaining)
                )

            consumed = await self._repo.consume_verified_pending_auth(
                session,
                txn_id=txn_id,
                expected_otp_hash=expected_hash,
                max_attempts=OTP_MAX_ATTEMPTS,
                now=now,
            )
            if consumed is None:
                await session.commit()
                raise PendingAuthNotFoundError(t("mcp.consent.already_handled", locale))

            raw_code = generate_random_token(32)
            await self._repo.prune_expired_auth_codes(session, now)
            await self._repo.create_auth_code(
                session,
                code_hash=sha256_hex(raw_code),
                client_id=consumed.client_id,
                scopes=list(consumed.scopes),
                code_challenge=consumed.code_challenge,
                redirect_uri=consumed.redirect_uri,
                redirect_uri_provided_explicitly=consumed.redirect_uri_provided_explicitly,
                resource=consumed.resource,
                subject=self._owner_subject,
                expires_at=now + timedelta(seconds=AUTH_CODE_TTL_SECONDS),
            )
            await self._repo.touch_client(session, consumed.client_id, now)
            await session.commit()

        return construct_redirect_uri(consumed.redirect_uri, code=raw_code, state=consumed.state)

    async def deny_authorization(self, txn_id: str, *, locale: str | None = None) -> str:
        """拒绝本次授权，删除待确认事务并返回带 access_denied 错误的回调 URL。"""
        now = _utc_now()
        async with self._session_factory() as session:
            consumed = await self._repo.consume_pending_auth(session, txn_id, now)
            await session.commit()
        if consumed is None:
            raise PendingAuthNotFoundError(t("mcp.consent.pending_not_found", locale))
        return construct_redirect_uri(
            consumed.redirect_uri,
            error="access_denied",
            error_description="The resource owner denied the request.",
            state=consumed.state,
        )
