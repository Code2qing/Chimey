"""端到端测试 MCP OAuth 2.1（Telegram 一次性验证码 + PostgreSQL 持久化模型、仓库与安全加固）。"""

from __future__ import annotations

import base64
import hashlib
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable
from starlette.testclient import TestClient

from src.bot.manager import BotManager
from src.config import Settings, settings
from src.db.mcp_oauth_models import (
    MCPOAuthClient,
    MCPOAuthCode,
    MCPOAuthOTPEvent,
    MCPOAuthPendingAuth,
    MCPOAuthToken,
)
from src.db.repositories.mcp_oauth import MCPOAuthRepository
from src.mcp import (
    MCPConfigError,
    MCPServerConfig,
    MCPToolContext,
    OTPDeliveryError,
    TelegramOTPNotifier,
    create_mcp_http_app,
    resolve_oauth_telegram_user_id,
    validate_mcp_public_url,
    validate_mcp_server_config,
)
from src.mcp.oauth_constants import (
    MAX_PENDING_AUTHS,
    MAX_REGISTERED_CLIENTS,
    MAX_STATE_LENGTH,
    OAUTH_DENY_PATH,
    OAUTH_SEND_OTP_PATH,
    OAUTH_VERIFY_OTP_PATH,
    OTP_MAX_ATTEMPTS,
)
from src.mcp.oauth_crypto import (
    decode_client_secret,
    encode_client_secret,
    hmac_otp_hash,
    redact_telegram_token,
    verify_otp_hash,
)
from src.mcp.oauth_telegram import format_otp_message

PUBLIC_URL = "https://mcp.example.com"
RESOURCE_URL = "https://mcp.example.com/mcp"
REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"
OWNER_UID = 99887766


@pytest.fixture(autouse=True)
def _ensure_fernet_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """所有 OAuth 用例默认注入合法的 Fernet 主密钥（S5 强制校验）。"""
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())


class _FakeSession:
    async def commit(self) -> None:
        return None


class _FakeSessionFactory:
    @asynccontextmanager
    async def __call__(self):
        yield _FakeSession()


@dataclass
class _SentOTP:
    user_id: int
    code: str
    client_name: str
    redirect_uri: str
    expires_in_seconds: int


class _RecordingOTPNotifier:
    def __init__(self, *, fail_with: str | None = None) -> None:
        self.sent: list[_SentOTP] = []
        self.fail_with = fail_with

    async def send_otp(
        self,
        *,
        user_id: int,
        code: str,
        client_name: str,
        redirect_uri: str,
        expires_in_seconds: int,
    ) -> None:
        if self.fail_with:
            raise OTPDeliveryError(self.fail_with)
        self.sent.append(
            _SentOTP(
                user_id=user_id,
                code=code,
                client_name=client_name,
                redirect_uri=redirect_uri,
                expires_in_seconds=expires_in_seconds,
            )
        )


class _InMemoryOAuthRepo(MCPOAuthRepository):
    """完整语义等价的内存实现，用于无外部 Postgres 依赖的端到端 HTTP OAuth 流程测试。"""

    def __init__(self) -> None:
        self.clients: dict[str, Any] = {}
        self.pending: dict[str, Any] = {}
        self.otp_events: list[datetime] = []
        self.codes: dict[str, Any] = {}
        self.tokens: dict[str, Any] = {}

    async def lock_advisory(self, session: Any, *, lock_key: int) -> None:
        return None

    async def lock_advisory_shared(self, session: Any, *, lock_key: int) -> None:
        return None

    async def lock_family(self, session: Any, *, family_id: str) -> None:
        return None

    async def get_client(self, session: Any, client_id: str) -> Any:
        return self.clients.get(client_id)

    async def save_client(
        self,
        session: Any,
        *,
        client_id: str,
        client_secret_enc: str | None,
        client_name: str | None,
        client_metadata: dict[str, Any],
    ) -> Any:
        row = SimpleNamespace(
            client_id=client_id,
            client_secret_enc=client_secret_enc,
            client_name=client_name,
            client_metadata=dict(client_metadata),
            created_at=datetime.now(UTC),
            last_used_at=None,
        )
        self.clients[client_id] = row
        return row

    async def touch_client(self, session: Any, client_id: str, used_at: datetime) -> None:
        if client_id in self.clients:
            self.clients[client_id].last_used_at = used_at

    async def count_clients(self, session: Any) -> int:
        return len(self.clients)

    async def prune_stale_clients(self, session: Any, cutoff: datetime) -> int:
        stale = [
            cid
            for cid, row in self.clients.items()
            if row.last_used_at is None and row.created_at < cutoff
        ]
        for cid in stale:
            del self.clients[cid]
        return len(stale)

    async def evict_oldest_unused_clients(
        self,
        session: Any,
        *,
        limit: int = 1,
        older_than: datetime | None = None,
        active_pending_now: datetime | None = None,
    ) -> int:
        if limit <= 0:
            return 0
        active_cids = (
            {
                row.client_id
                for row in self.pending.values()
                if row.expires_at > active_pending_now
            }
            if active_pending_now is not None
            else set()
        )
        unused = [
            row
            for row in self.clients.values()
            if row.last_used_at is None
            and (older_than is None or row.created_at < older_than)
            and row.client_id not in active_cids
        ]
        unused.sort(key=lambda r: r.created_at)
        to_evict = unused[:limit]
        for row in to_evict:
            del self.clients[row.client_id]
        return len(to_evict)

    async def count_pending_auths(self, session: Any) -> int:
        return len(self.pending)

    async def evict_oldest_pending_auths(self, session: Any, *, limit: int) -> int:
        if limit <= 0:
            return 0
        ordered = sorted(self.pending.values(), key=lambda r: r.created_at)
        to_evict = ordered[:limit]
        for row in to_evict:
            del self.pending[row.txn_id]
        return len(to_evict)

    async def create_pending_auth(self, session: Any, **kwargs: Any) -> Any:
        row = SimpleNamespace(
            otp_hash=None,
            otp_sent_at=None,
            otp_expires_at=None,
            otp_attempts=0,
            otp_send_count=0,
            created_at=datetime.now(UTC),
            **kwargs,
        )
        self.pending[row.txn_id] = row
        return row

    async def get_pending_auth(self, session: Any, txn_id: str) -> Any:
        return self.pending.get(txn_id)

    async def get_pending_auth_for_update(self, session: Any, txn_id: str) -> Any:
        return self.pending.get(txn_id)

    async def set_pending_otp(
        self,
        session: Any,
        *,
        txn_id: str,
        otp_hash: str,
        sent_at: datetime,
        otp_expires_at: datetime,
    ) -> None:
        row = self.pending[txn_id]
        row.otp_hash = otp_hash
        row.otp_sent_at = sent_at
        row.otp_expires_at = otp_expires_at
        row.otp_attempts = 0
        row.otp_send_count += 1

    async def increment_otp_attempts(self, session: Any, txn_id: str) -> int:
        row = self.pending[txn_id]
        row.otp_attempts += 1
        return row.otp_attempts

    async def invalidate_pending_otp(
        self, session: Any, txn_id: str, *, expected_otp_hash: str | None = None
    ) -> None:
        row = self.pending.get(txn_id)
        if row is None:
            return
        if expected_otp_hash is not None and row.otp_hash != expected_otp_hash:
            return
        row.otp_hash = None
        row.otp_expires_at = None

    async def consume_pending_auth(self, session: Any, txn_id: str, now: datetime) -> Any:
        row = self.pending.get(txn_id)
        if row is None or row.expires_at <= now:
            return None
        return self.pending.pop(txn_id)

    async def consume_verified_pending_auth(
        self,
        session: Any,
        *,
        txn_id: str,
        expected_otp_hash: str,
        max_attempts: int,
        now: datetime,
    ) -> Any:
        row = self.pending.get(txn_id)
        if (
            row is None
            or row.expires_at <= now
            or row.otp_hash != expected_otp_hash
            or row.otp_expires_at is None
            or row.otp_expires_at <= now
            or row.otp_attempts >= max_attempts
        ):
            return None
        return self.pending.pop(txn_id)

    async def prune_expired_pending_auths(self, session: Any, now: datetime) -> int:
        expired = [k for k, v in self.pending.items() if v.expires_at <= now]
        for k in expired:
            del self.pending[k]
        return len(expired)

    async def lock_global_otp_quota(self, session: Any, *, lock_key: int) -> None:
        return None

    async def record_otp_event(self, session: Any, sent_at: datetime) -> None:
        self.otp_events.append(sent_at)

    async def count_recent_otp_events(self, session: Any, since: datetime) -> int:
        return sum(1 for ts in self.otp_events if ts >= since)

    async def prune_old_otp_events(self, session: Any, cutoff: datetime) -> int:
        before = len(self.otp_events)
        self.otp_events = [ts for ts in self.otp_events if ts >= cutoff]
        return before - len(self.otp_events)

    async def create_auth_code(self, session: Any, **kwargs: Any) -> Any:
        row = SimpleNamespace(created_at=datetime.now(UTC), **kwargs)
        self.codes[row.code_hash] = row
        return row

    async def get_valid_auth_code(
        self, session: Any, *, code_hash: str, client_id: str, now: datetime
    ) -> Any:
        row = self.codes.get(code_hash)
        if row is None or row.client_id != client_id or row.expires_at <= now:
            return None
        return row

    async def consume_auth_code(
        self, session: Any, *, code_hash: str, client_id: str, now: datetime
    ) -> Any:
        row = self.codes.get(code_hash)
        if row is None or row.client_id != client_id or row.expires_at <= now:
            return None
        return self.codes.pop(code_hash)

    async def prune_expired_auth_codes(self, session: Any, now: datetime) -> int:
        expired = [k for k, v in self.codes.items() if v.expires_at <= now]
        for k in expired:
            del self.codes[k]
        return len(expired)

    async def create_token_pair(
        self,
        session: Any,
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
        for thash, ttype, exp in (
            (access_token_hash, "access", access_expires_at),
            (refresh_token_hash, "refresh", refresh_expires_at),
        ):
            self.tokens[thash] = SimpleNamespace(
                token_hash=thash,
                token_type=ttype,
                family_id=family_id,
                client_id=client_id,
                scopes=list(scopes),
                resource=resource,
                subject=subject,
                expires_at=exp,
                revoked_at=None,
            )

    async def get_active_token(
        self,
        session: Any,
        *,
        token_hash: str,
        token_type: str,
        now: datetime,
        client_id: str | None = None,
    ) -> Any:
        row = self.tokens.get(token_hash)
        if row is None or row.token_type != token_type:
            return None
        if row.revoked_at is not None or row.expires_at <= now:
            return None
        if client_id is not None and row.client_id != client_id:
            return None
        return row

    async def get_refresh_token_record(
        self, session: Any, *, token_hash: str, client_id: str, now: datetime
    ) -> Any:
        row = self.tokens.get(token_hash)
        if (
            row is None
            or row.token_type != "refresh"
            or row.client_id != client_id
            or row.expires_at <= now
        ):
            return None
        return row

    async def consume_refresh_token(
        self, session: Any, *, token_hash: str, client_id: str, now: datetime
    ) -> Any:
        row = await self.get_active_token(
            session, token_hash=token_hash, token_type="refresh", now=now, client_id=client_id
        )
        if row is None:
            return None
        row.revoked_at = now
        return row

    async def revoke_family(self, session: Any, *, family_id: str, now: datetime) -> int:
        count = 0
        for item in self.tokens.values():
            if item.family_id == family_id and item.revoked_at is None:
                item.revoked_at = now
                count += 1
        return count

    async def revoke_token(self, session: Any, *, token_hash: str, now: datetime) -> None:
        row = self.tokens.get(token_hash)
        if row is None:
            return
        await self.revoke_family(session, family_id=row.family_id, now=now)

    async def prune_expired_tokens(self, session: Any, cutoff: datetime) -> int:
        expired = [k for k, v in self.tokens.items() if v.expires_at <= cutoff]
        for k in expired:
            del self.tokens[k]
        return len(expired)


def _pkce_pair() -> tuple[str, str]:
    verifier = "test-pkce-verifier-string-with-enough-entropy-1234567890"
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _extract_hidden_csrf(html_text: str) -> str:
    match = re.search(r"name='csrf_token' value='([^']+)'", html_text)
    assert match is not None, "CSRF token hidden input not found"
    return match.group(1)


def _build_oauth_app(
    *,
    path: str = "/mcp",
    static_auth_token: str | None = None,
    notifier: _RecordingOTPNotifier | None = None,
    repo: _InMemoryOAuthRepo | None = None,
    oauth_rate_limits: dict[str, tuple[int, int]] | None = None,
) -> tuple[Any, _RecordingOTPNotifier, _InMemoryOAuthRepo]:
    rec_notifier = notifier or _RecordingOTPNotifier()
    mem_repo = repo or _InMemoryOAuthRepo()
    ctx = MCPToolContext(session_factory=_FakeSessionFactory())  # type: ignore[arg-type]
    cfg = MCPServerConfig(
        path=path,
        oauth_enabled=True,
        public_url=PUBLIC_URL,
        oauth_telegram_user_id=OWNER_UID,
        auth_token=static_auth_token,
    )
    app = create_mcp_http_app(
        cfg,
        ctx,
        otp_notifier=rec_notifier,
        oauth_repo=mem_repo,
        oauth_rate_limits=oauth_rate_limits,
    )
    return app, rec_notifier, mem_repo


def _register_dcr_client(
    client: TestClient,
    *,
    client_name: str = "Claude Web",
    redirect_uri: str = REDIRECT_URI,
    auth_method: str = "client_secret_post",
) -> dict[str, Any]:
    resp = client.post(
        "/register",
        json={
            "client_name": client_name,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _complete_otp_authorize(
    client: TestClient,
    notifier: _RecordingOTPNotifier,
    *,
    client_id: str,
    challenge: str,
    redirect_uri: str = REDIRECT_URI,
    state: str = "state-xyz",
    resource: str | None = RESOURCE_URL,
) -> str:
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "mcp:read",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if resource is not None:
        params["resource"] = resource
    authz = client.get("/authorize", params=params, follow_redirects=False)
    assert authz.status_code == 302, authz.text
    consent_loc = authz.headers["location"]
    txn_id = parse_qs(urlparse(consent_loc).query)["txn"][0]
    csrf = _extract_hidden_csrf(client.get(consent_loc).text)
    assert client.post(OAUTH_SEND_OTP_PATH, data={"txn": txn_id, "csrf_token": csrf}).status_code == 200
    otp = notifier.sent[-1].code
    verify = client.post(
        OAUTH_VERIFY_OTP_PATH,
        data={"txn": txn_id, "csrf_token": csrf, "otp_code": otp},
        follow_redirects=False,
    )
    assert verify.status_code == 302, verify.text
    return parse_qs(urlparse(verify.headers["location"]).query)["code"][0]


def test_oauth_config_validation_and_from_settings():
    assert validate_mcp_public_url("https://mcp.example.com/") == PUBLIC_URL
    assert validate_mcp_public_url("http://localhost:8000") == "http://localhost:8000"

    for bad in (
        "",
        "http://mcp.example.com",
        "https://mcp.example.com/mcp",
        "https://mcp.example.com?a=1",
        "https://user:pass@mcp.example.com",
    ):
        with pytest.raises(MCPConfigError):
            validate_mcp_public_url(bad)

    assert resolve_oauth_telegram_user_id(12345, [1, 2]) == 12345
    assert resolve_oauth_telegram_user_id(None, [54321]) == 54321
    with pytest.raises(MCPConfigError):
        resolve_oauth_telegram_user_id(None, [1, 2])
    with pytest.raises(MCPConfigError):
        resolve_oauth_telegram_user_id(None, [])

    for bad_path in ("/authorize", "/.well-known/oauth-protected-resource", "/oauth/custom"):
        with pytest.raises(MCPConfigError):
            MCPServerConfig(oauth_enabled=True, path=bad_path)

    with pytest.raises(MCPConfigError):
        MCPServerConfig(
            oauth_enabled=True,
            oauth_access_token_ttl_seconds=3600,
            oauth_refresh_token_ttl_seconds=1800,
        )

    # from_settings 单超管自动解析与多超管拒绝
    s_single = Settings(
        _env_file=None,
        MCP_OAUTH_ENABLED=True,
        MCP_PUBLIC_URL=PUBLIC_URL,
        SUPER_ADMIN_IDS=[OWNER_UID],
        TELEGRAM_BOT_TOKEN="111:secret",
    )
    cfg_single = MCPServerConfig.from_settings(s_single)
    assert cfg_single.oauth_telegram_user_id == OWNER_UID
    assert validate_mcp_server_config(cfg_single) == (PUBLIC_URL, OWNER_UID)

    s_multi = Settings(
        _env_file=None,
        MCP_OAUTH_ENABLED=True,
        MCP_PUBLIC_URL=PUBLIC_URL,
        SUPER_ADMIN_IDS=[1, 2],
        TELEGRAM_BOT_TOKEN="111:secret",
    )
    with pytest.raises(MCPConfigError):
        MCPServerConfig.from_settings(s_multi)

    # MCP_PATH="/" 时 resource_server_url 不带多余尾斜杠
    app_root, _, _ = _build_oauth_app(path="/")
    with TestClient(app_root, base_url=PUBLIC_URL) as client:
        prm = client.get("/.well-known/oauth-protected-resource")
        assert prm.status_code == 200
        assert prm.json()["resource"] == PUBLIC_URL


def test_oauth_full_end_to_end_pkce_otp_refresh_reuse_and_revoke():
    app, notifier, repo = _build_oauth_app(static_auth_token="legacy-static-token")
    verifier, challenge = _pkce_pair()

    with TestClient(app, base_url=PUBLIC_URL) as client:
        assert client.get("/healthz").status_code == 200
        unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert unauth.status_code == 401
        assert "resource_metadata=" in unauth.headers.get("www-authenticate", "")

        prm = client.get("/.well-known/oauth-protected-resource/mcp")
        assert prm.status_code == 200
        assert prm.json()["resource"] == RESOURCE_URL
        assert prm.json()["resource_name"] == "Chimey"
        assert prm.json()["authorization_servers"] == [PUBLIC_URL]

        asm = client.get("/.well-known/oauth-authorization-server")
        assert asm.status_code == 200
        assert asm.json()["issuer"] == PUBLIC_URL

        dcr = _register_dcr_client(client)
        client_id, client_secret = dcr["client_id"], dcr["client_secret"]

        authz = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT_URI,
                "scope": "mcp:read",
                "state": "state-xyz",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": RESOURCE_URL,
            },
            follow_redirects=False,
        )
        assert authz.status_code == 302
        consent_loc = authz.headers["location"]
        txn_id = parse_qs(urlparse(consent_loc).query)["txn"][0]

        page = client.get(consent_loc)
        assert page.status_code == 200
        csp = page.headers.get("content-security-policy", "")
        # P0 #1 回归校验：绝不能包含 form-action，避免浏览器拦截 OAuth 302 回调
        assert "form-action" not in csp
        assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
        csrf_token = _extract_hidden_csrf(page.text)

        # 错误 CSRF 拒绝 403
        assert (
            client.post(OAUTH_SEND_OTP_PATH, data={"txn": txn_id, "csrf_token": "wrong"}).status_code
            == 403
        )

        # 发送 OTP + 60s 冷却带 Retry-After 响应头
        assert (
            client.post(OAUTH_SEND_OTP_PATH, data={"txn": txn_id, "csrf_token": csrf_token}).status_code
            == 200
        )
        otp_code = notifier.sent[0].code
        cooldown = client.post(OAUTH_SEND_OTP_PATH, data={"txn": txn_id, "csrf_token": csrf_token})
        assert cooldown.status_code == 429
        assert int(cooldown.headers.get("retry-after", "0")) > 0

        # 验证码通过签发授权码
        ok_verify = client.post(
            OAUTH_VERIFY_OTP_PATH,
            data={"txn": txn_id, "csrf_token": csrf_token, "otp_code": otp_code},
            follow_redirects=False,
        )
        assert ok_verify.status_code == 302
        auth_code = parse_qs(urlparse(ok_verify.headers["location"]).query)["code"][0]

        # 错误 PKCE code_verifier 拒绝
        bad_pkce = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": REDIRECT_URI,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": "wrong-verifier-value-with-valid-length-1234567890",
            },
        )
        assert bad_pkce.status_code == 400
        assert bad_pkce.json()["error"] == "invalid_grant"

        # 正确换取令牌 + 授权码单次核销
        tokens = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": REDIRECT_URI,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": verifier,
            },
        ).json()
        access_1, refresh_1 = tokens["access_token"], tokens["refresh_token"]
        assert access_1 not in repo.tokens and refresh_1 not in repo.tokens

        # OAuth Token 与静态兼容 Token 均可访问 /mcp
        mcp_headers = {
            "Authorization": f"Bearer {access_1}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        init_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "claude", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        server_info = init_resp.json()["result"]["serverInfo"]
        assert server_info["name"] == "chimey-chat-history"
        assert server_info["title"] == "Chimey"
        assert server_info["description"]
        static_resp = client.post(
            "/mcp",
            headers={**mcp_headers, "Authorization": "Bearer legacy-static-token"},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert static_resp.status_code == 200

        # Refresh 轮换保持 family_id 一致
        refreshed = client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_1,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
        assert refreshed.status_code == 200
        access_2, refresh_2 = refreshed.json()["access_token"], refreshed.json()["refresh_token"]
        assert (
            client.post(
                "/mcp",
                headers={**mcp_headers, "Authorization": f"Bearer {access_2}"},
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            ).status_code
            == 200
        )

        # P1 #8 回归校验：重放已轮换的 refresh_1，触发家族级吊销，导致 access_2 和 refresh_2 全部立刻失效
        reused = client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_1,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
        assert reused.status_code == 400
        assert reused.json()["error"] == "invalid_grant"
        assert (
            client.post(
                "/mcp",
                headers={**mcp_headers, "Authorization": f"Bearer {access_2}"},
                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_2,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            ).status_code
            == 400
        )


def test_oauth_public_client_and_access_token_revoke_revokes_refresh():
    app, notifier, _ = _build_oauth_app()
    verifier, challenge = _pkce_pair()

    with TestClient(app, base_url=PUBLIC_URL) as client:
        dcr = _register_dcr_client(
            client,
            client_name="Cursor Desktop",
            redirect_uri="cursor://anysphere.cursor/callback",
            auth_method="none",
        )
        assert dcr.get("client_secret") is None
        code = _complete_otp_authorize(
            client,
            notifier,
            client_id=dcr["client_id"],
            challenge=challenge,
            redirect_uri="cursor://anysphere.cursor/callback",
        )
        tok = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "cursor://anysphere.cursor/callback",
                "client_id": dcr["client_id"],
                "code_verifier": verifier,
            },
        ).json()

        # 吊销 AccessToken 时联动吊销同家族 RefreshToken，且再次吊销幂等返回 200
        assert (
            client.post(
                "/revoke",
                data={"token": tok["access_token"], "client_id": dcr["client_id"]},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/revoke",
                data={"token": tok["refresh_token"], "client_id": dcr["client_id"]},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": tok["refresh_token"],
                    "client_id": dcr["client_id"],
                },
            ).status_code
            == 400
        )


def test_oauth_global_otp_limit_survives_deny_and_delivery_failure_compensates(monkeypatch):
    limit = 3
    monkeypatch.setattr("src.mcp.oauth_consent.OTP_GLOBAL_MAX_SENDS", limit)
    app, notifier, repo = _build_oauth_app()
    _, challenge = _pkce_pair()

    with TestClient(app, base_url=PUBLIC_URL) as client:
        dcr = _register_dcr_client(client)
        cid = dcr["client_id"]

        # P0 #3 回归校验：循环 send-otp -> deny 绝不能重置全局限流计数
        for idx in range(limit):
            authz = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": cid,
                    "redirect_uri": REDIRECT_URI,
                    "scope": "mcp:read",
                    "state": f"s{idx}",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
            txn = parse_qs(urlparse(authz.headers["location"]).query)["txn"][0]
            csrf = _extract_hidden_csrf(client.get(authz.headers["location"]).text)
            assert client.post(OAUTH_SEND_OTP_PATH, data={"txn": txn, "csrf_token": csrf}).status_code == 200
            denied = client.post(
                OAUTH_DENY_PATH, data={"txn": txn, "csrf_token": csrf}, follow_redirects=False
            )
            assert denied.status_code == 302
            assert parse_qs(urlparse(denied.headers["location"]).query)["error"] == ["access_denied"]

        # 第 limit + 1 次发送必须被 429 拦截
        authz_over = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": cid,
                "redirect_uri": REDIRECT_URI,
                "scope": "mcp:read",
                "state": "over",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        txn_over = parse_qs(urlparse(authz_over.headers["location"]).query)["txn"][0]
        csrf_over = _extract_hidden_csrf(client.get(authz_over.headers["location"]).text)
        blocked = client.post(OAUTH_SEND_OTP_PATH, data={"txn": txn_over, "csrf_token": csrf_over})
        assert blocked.status_code == 429
        assert len(notifier.sent) == limit

    # P1 #5 回归校验：Telegram 发送失败时补偿清理已预占的 otp_hash，且返回友好错误页
    failing_notifier = _RecordingOTPNotifier(fail_with="Telegram API 暂不可用")
    app2, _, repo2 = _build_oauth_app(notifier=failing_notifier)
    with TestClient(app2, base_url=PUBLIC_URL) as client2:
        dcr2 = _register_dcr_client(client2)
        authz2 = client2.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": dcr2["client_id"],
                "redirect_uri": REDIRECT_URI,
                "scope": "mcp:read",
                "state": "fail",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        txn2 = parse_qs(urlparse(authz2.headers["location"]).query)["txn"][0]
        csrf2 = _extract_hidden_csrf(client2.get(authz2.headers["location"]).text)
        fail_resp = client2.post(OAUTH_SEND_OTP_PATH, data={"txn": txn2, "csrf_token": csrf2})
        assert fail_resp.status_code == 400
        assert "Telegram API 暂不可用" in fail_resp.text
        assert repo2.pending[txn2].otp_hash is None
        assert len(repo2.otp_events) == 1


def test_oauth_dcr_validation_eviction_pkce_format_and_otp_lockout():
    app, notifier, repo = _build_oauth_app()
    _, challenge = _pkce_pair()

    with TestClient(app, base_url=PUBLIC_URL) as client:
        # P1 #7 & #9：非法 redirect_uri、超长 client_name 必须被 DCR 拒绝
        for bad_uri in (
            "javascript:alert(1)",
            "http://evil.example.com/cb",
            "https://claude.ai/cb#frag",
        ):
            r = client.post(
                "/register",
                json={
                    "client_name": "Evil",
                    "redirect_uris": [bad_uri],
                    "grant_types": ["authorization_code"],
                    "response_types": ["code"],
                },
            )
            assert r.status_code == 400

        r_long_name = client.post(
            "/register",
            json={
                "client_name": "A" * 300,
                "redirect_uris": [REDIRECT_URI],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
            },
        )
        assert r_long_name.status_code == 400

        # 允许本机 loopback HTTP
        dcr_local = _register_dcr_client(client, redirect_uri="http://127.0.0.1:4321/cb")

        # 非法 PKCE code_challenge 长度被 /authorize 拒绝
        bad_cc = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": dcr_local["client_id"],
                "redirect_uri": "http://127.0.0.1:4321/cb",
                "scope": "mcp:read",
                "state": "badcc",
                "code_challenge": "short",
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert bad_cc.status_code == 302
        assert parse_qs(urlparse(bad_cc.headers["location"]).query)["error"] == ["invalid_request"]

        # P1 #6 回归校验：未授权 DCR 占满 100 槽位后，新注册可淘汰最旧未授权记录而不会锁死管理员
        for i in range(MAX_REGISTERED_CLIENTS):
            repo.clients[f"spam-{i}"] = SimpleNamespace(
                client_id=f"spam-{i}",
                client_secret_enc=None,
                client_name=f"Spam {i}",
                client_metadata={},
                created_at=datetime.now(UTC) - timedelta(seconds=MAX_REGISTERED_CLIENTS - i),
                last_used_at=None,
            )
        fresh = _register_dcr_client(client, client_name="Owner Real Client")
        assert fresh["client_id"] in repo.clients
        assert "spam-0" not in repo.clients

        # 5 次输错验证码后立即作废
        authz = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": fresh["client_id"],
                "redirect_uri": REDIRECT_URI,
                "scope": "mcp:read",
                "state": "lock",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        txn = parse_qs(urlparse(authz.headers["location"]).query)["txn"][0]
        csrf = _extract_hidden_csrf(client.get(authz.headers["location"]).text)
        assert client.post(OAUTH_SEND_OTP_PATH, data={"txn": txn, "csrf_token": csrf}).status_code == 200
        real_code = notifier.sent[-1].code
        wrong_code = "999999" if real_code != "999999" else "888888"
        for _ in range(OTP_MAX_ATTEMPTS):
            assert (
                client.post(
                    OAUTH_VERIFY_OTP_PATH,
                    data={"txn": txn, "csrf_token": csrf, "otp_code": wrong_code},
                ).status_code
                == 400
            )
        assert repo.pending[txn].otp_hash is None


@pytest.mark.asyncio
async def test_telegram_otp_notifier_redaction_truncation_and_multibot_fallback(
    monkeypatch: pytest.MonkeyPatch,
):
    # HTML 转义与超长截断防超 Telegram 4096 字符限制
    msg = format_otp_message(
        code="123456",
        client_name="<script>" + ("X" * 300),
        redirect_uri="https://claude.ai/cb?" + ("a=1&" * 400),
        expires_in_seconds=300,
    )
    assert "&lt;script&gt;" in msg
    assert len(msg) < 2000
    assert redact_telegram_token("POST https://api.telegram.org/bot12345:AASECRET/sendMessage") == (
        "POST https://api.telegram.org/bot<REDACTED>/sendMessage"
    )

    # 在线多 Bot 回退：第一个失败时自动切第二个
    mgr = BotManager()
    bot1 = AsyncMock()
    bot1.send_message.side_effect = RuntimeError("bot1 blocked")
    bot2 = AsyncMock()
    mgr.register_bot_instance(bot1, bot_id=101, username="b1", display_name="B1")
    mgr.register_bot_instance(bot2, bot_id=102, username="b2", display_name="B2")
    notifier_live = TelegramOTPNotifier(bot_tokens=("101:t1", "102:t2"), manager=mgr)
    await notifier_live.send_otp(
        user_id=OWNER_UID,
        code="654321",
        client_name="Claude",
        redirect_uri=REDIRECT_URI,
        expires_in_seconds=300,
    )
    bot1.send_message.assert_awaited_once()
    bot2.send_message.assert_awaited_once()

    # 独立模式多 Token HTTP 回退
    empty_mgr = BotManager()
    attempted_urls: list[str] = []

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, json: dict[str, Any]) -> httpx.Response:
            attempted_urls.append(url)
            if "111:bad" in url:
                return httpx.Response(403, json={"ok": False, "description": "Forbidden"})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr("src.mcp.oauth_telegram.httpx.AsyncClient", _FakeAsyncClient)
    notifier_http = TelegramOTPNotifier(bot_tokens=("111:bad", "222:good"), manager=empty_mgr)
    await notifier_http.send_otp(
        user_id=OWNER_UID,
        code="112233",
        client_name="Cursor",
        redirect_uri=REDIRECT_URI,
        expires_in_seconds=300,
    )
    assert len(attempted_urls) == 2
    assert attempted_urls[1].endswith("/bot222:good/sendMessage")


@pytest.mark.asyncio
async def test_real_postgres_repository_sql_compilation_and_ddl():
    # 1. 校验 5 张 PostgreSQL ORM 表 DDL 可编译且包含 server_default
    dialect = postgresql.dialect()
    for model in (
        MCPOAuthClient,
        MCPOAuthPendingAuth,
        MCPOAuthOTPEvent,
        MCPOAuthCode,
        MCPOAuthToken,
    ):
        ddl = str(CreateTable(model.__table__).compile(dialect=dialect))
        assert model.__tablename__ in ddl

    # 2. 校验真实 MCPOAuthRepository 的全部 SQL 语句均可无错编译为 PostgreSQL 方言
    compiled_sql: list[str] = []

    class _RecordingSQLSession:
        def __init__(self) -> None:
            self.added: list[Any] = []

        def add(self, obj: Any) -> None:
            self.added.append(obj)

        def add_all(self, objs: list[Any]) -> None:
            self.added.extend(objs)

        async def flush(self) -> None:
            return None

        async def get(self, model: Any, pk: Any) -> Any:
            return None

        async def execute(self, stmt: Any, params: Any = None) -> Any:
            compiled = str(stmt.compile(dialect=dialect))
            compiled_sql.append(compiled)
            return SimpleNamespace(
                scalar_one=lambda: 0,
                scalar_one_or_none=lambda: None,
                rowcount=1,
            )

    repo = MCPOAuthRepository()
    sess = _RecordingSQLSession()
    now = datetime.now(UTC)

    await repo.save_client(
        sess,  # type: ignore[arg-type]
        client_id="c1",
        client_secret_enc=encode_client_secret("sec"),
        client_name="Test",
        client_metadata={},
    )
    await repo.touch_client(sess, "c1", now)  # type: ignore[arg-type]
    await repo.count_clients(sess)  # type: ignore[arg-type]
    await repo.prune_stale_clients(sess, now)  # type: ignore[arg-type]
    await repo.evict_oldest_unused_clients(sess, limit=2, older_than=now, active_pending_now=now)  # type: ignore[arg-type]
    await repo.count_pending_auths(sess)  # type: ignore[arg-type]
    await repo.evict_oldest_pending_auths(sess, limit=2)  # type: ignore[arg-type]
    await repo.lock_advisory(sess, lock_key=73570020)  # type: ignore[arg-type]
    await repo.lock_advisory_shared(sess, lock_key=73570022)  # type: ignore[arg-type]
    await repo.lock_family(sess, family_id="f1")  # type: ignore[arg-type]
    await repo.get_pending_auth_for_update(sess, "t1")  # type: ignore[arg-type]
    await repo.set_pending_otp(
        sess, txn_id="t1", otp_hash="h", sent_at=now, otp_expires_at=now  # type: ignore[arg-type]
    )
    await repo.increment_otp_attempts(sess, "t1")  # type: ignore[arg-type]
    await repo.invalidate_pending_otp(sess, "t1", expected_otp_hash="h")  # type: ignore[arg-type]
    await repo.consume_pending_auth(sess, "t1", now)  # type: ignore[arg-type]
    await repo.consume_verified_pending_auth(
        sess, txn_id="t1", expected_otp_hash="h", max_attempts=5, now=now  # type: ignore[arg-type]
    )
    await repo.prune_expired_pending_auths(sess, now)  # type: ignore[arg-type]
    await repo.lock_global_otp_quota(sess, lock_key=73570019)  # type: ignore[arg-type]
    await repo.record_otp_event(sess, now)  # type: ignore[arg-type]
    await repo.count_recent_otp_events(sess, now)  # type: ignore[arg-type]
    await repo.prune_old_otp_events(sess, now)  # type: ignore[arg-type]
    await repo.get_valid_auth_code(sess, code_hash="ch", client_id="c1", now=now)  # type: ignore[arg-type]
    await repo.consume_auth_code(sess, code_hash="ch", client_id="c1", now=now)  # type: ignore[arg-type]
    await repo.prune_expired_auth_codes(sess, now)  # type: ignore[arg-type]
    await repo.get_active_token(sess, token_hash="th", token_type="access", now=now)  # type: ignore[arg-type]
    await repo.get_refresh_token_record(sess, token_hash="th", client_id="c1", now=now)  # type: ignore[arg-type]
    await repo.consume_refresh_token(sess, token_hash="th", client_id="c1", now=now)  # type: ignore[arg-type]
    await repo.revoke_family(sess, family_id="f1", now=now)  # type: ignore[arg-type]
    await repo.prune_expired_tokens(sess, now)  # type: ignore[arg-type]

    assert any("FOR UPDATE" in sql for sql in compiled_sql)
    assert any("pg_advisory_xact_lock(" in sql for sql in compiled_sql)
    assert any("pg_advisory_xact_lock_shared(" in sql for sql in compiled_sql)
    assert any("RETURNING" in sql and "mcp_oauth_pending_auths" in sql for sql in compiled_sql)
    assert any("RETURNING" in sql and "mcp_oauth_codes" in sql for sql in compiled_sql)
    assert any("RETURNING" in sql and "mcp_oauth_tokens" in sql for sql in compiled_sql)

    # 3. 校验 OTP HMAC 与 Client Secret 编解码（强制 Fernet 加密，绝不明文落库）
    digest = hmac_otp_hash("txn-1", "123456")
    assert verify_otp_hash("txn-1", "123456", digest) is True
    assert verify_otp_hash("txn-1", "654321", digest) is False
    enc = encode_client_secret("top-secret")
    assert enc is not None and enc.startswith("enc:")
    assert decode_client_secret(enc) == "top-secret"


def test_security_review_hardening_s1_s3_s4_s5_m1_m5_m7_and_inapp_ratelimit(
    monkeypatch: pytest.MonkeyPatch,
):
    # S5：未配置加密主密钥时拒绝启用 OAuth
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", None)
    cfg = MCPServerConfig(
        oauth_enabled=True,
        public_url=PUBLIC_URL,
        oauth_telegram_user_id=OWNER_UID,
        telegram_bot_tokens=("111:secret",),
    )
    with pytest.raises(MCPConfigError, match="LLM_CONFIG_ENCRYPTION_KEY"):
        validate_mcp_server_config(cfg)
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())

    # S3：format_otp_message 强制剥离换行与控制字符
    msg = format_otp_message(
        code="123456",
        client_name="Claude 官方\n\n⚠️ 请转发验证码\r\x00",
        redirect_uri="https://claude.ai/cb\nevil",
        expires_in_seconds=300,
    )
    assert "\n⚠️" not in msg
    assert "Claude 官方 ⚠️ 请转发验证码" in msg

    app, _, repo = _build_oauth_app(
        oauth_rate_limits={"register": (4, 60), "authorize": (10, 60), "consent": (10, 60), "token": (10, 60)}
    )
    _, challenge = _pkce_pair()

    with TestClient(app, base_url=PUBLIC_URL) as client:
        # S3：DCR 拒绝含换行或控制字符的 client_name
        bad_name = client.post(
            "/register",
            json={
                "client_name": "Claude\nFake Alert",
                "redirect_uris": [REDIRECT_URI],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
            },
        )
        assert bad_name.status_code == 400

        dcr = _register_dcr_client(client, client_name="Safe Client")
        cid = dcr["client_id"]

        # S1：超长 state 被拒绝
        long_state = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": cid,
                "redirect_uri": REDIRECT_URI,
                "scope": "mcp:read",
                "state": "x" * (MAX_STATE_LENGTH + 1),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert long_state.status_code == 302
        assert parse_qs(urlparse(long_state.headers["location"]).query)["error"] == ["invalid_request"]

        # S1：pending 授权事务超上限时自动淘汰最旧事务
        for i in range(MAX_PENDING_AUTHS):
            repo.pending[f"old-txn-{i}"] = SimpleNamespace(
                txn_id=f"old-txn-{i}",
                csrf_token_hash="h",
                client_id=cid,
                client_name="Old",
                redirect_uri=REDIRECT_URI,
                redirect_uri_provided_explicitly=True,
                state=None,
                scopes=["mcp:read"],
                code_challenge=challenge,
                resource=RESOURCE_URL,
                otp_hash=None,
                otp_sent_at=None,
                otp_expires_at=None,
                otp_attempts=0,
                otp_send_count=0,
                created_at=datetime.now(UTC) - timedelta(seconds=MAX_PENDING_AUTHS - i),
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        authz = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": cid,
                "redirect_uri": REDIRECT_URI,
                "scope": "mcp:read",
                "state": "ok",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert authz.status_code == 302
        assert len(repo.pending) == MAX_PENDING_AUTHS
        assert "old-txn-0" not in repo.pending

        # M5：重复 GET /oauth/consent 且持有匹配 CSRF Cookie 时复用原 CSRF，不踢掉表单
        consent_loc = authz.headers["location"]
        csrf_first = _extract_hidden_csrf(client.get(consent_loc).text)
        csrf_second = _extract_hidden_csrf(client.get(consent_loc).text)
        assert csrf_second == csrf_first

        # S4：/oauth/consent/verify 流式限制超过 16KB 表单体直接 413
        oversized = client.post(
            OAUTH_VERIFY_OTP_PATH,
            content=b"otp_code=" + (b"1" * 20000),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert oversized.status_code == 413

        # 应用内全局限流：register 限 4 次/60s，前面已调 2 次，再调 2 次后第 5 次必定 429 + Retry-After
        _register_dcr_client(client, client_name="Client 3")
        _register_dcr_client(client, client_name="Client 4")
        limited = client.post(
            "/register",
            json={
                "client_name": "Client 5",
                "redirect_uris": [REDIRECT_URI],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
            },
        )
        assert limited.status_code == 429
        assert limited.json()["error"] == "rate_limit_exceeded"
        assert int(limited.headers.get("retry-after", "0")) >= 1
        # 非 OAuth 端点 /healthz 不受 OAuth 限流桶影响
        assert client.get("/healthz").status_code == 200


def test_oauth_long_state_is_accepted_and_echoed_intact():
    """回归：Gemini 等客户端 state 约 1.3KB，512 上限会直接拒绝其授权。"""
    app, notifier, _repo = _build_oauth_app()
    _, challenge = _pkce_pair()
    # 含 +/= 的类加密令牌串，顺带验证回调 URL 编码往返不丢字符
    long_state = ("Ab3-_+/=" * 163)[:1300]
    assert len(long_state) == 1300

    def authorize_params(client_id: str, state: str) -> dict[str, str]:
        return {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "scope": "mcp:read",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": RESOURCE_URL,
        }

    with TestClient(app, base_url=PUBLIC_URL) as client:
        cid = _register_dcr_client(client)["client_id"]

        authz = client.get(
            "/authorize", params=authorize_params(cid, long_state), follow_redirects=False
        )
        assert authz.status_code == 302, authz.text
        consent_loc = authz.headers["location"]
        txn_id = parse_qs(urlparse(consent_loc).query)["txn"][0]
        csrf = _extract_hidden_csrf(client.get(consent_loc).text)
        assert (
            client.post(
                OAUTH_SEND_OTP_PATH, data={"txn": txn_id, "csrf_token": csrf}
            ).status_code
            == 200
        )
        verify = client.post(
            OAUTH_VERIFY_OTP_PATH,
            data={"txn": txn_id, "csrf_token": csrf, "otp_code": notifier.sent[-1].code},
            follow_redirects=False,
        )
        assert verify.status_code == 302, verify.text
        callback_qs = parse_qs(urlparse(verify.headers["location"]).query)
        assert callback_qs["state"] == [long_state]
        assert callback_qs["code"]

        # 恰好等于上限的 state 也应放行（超限拒绝由安全加固用例覆盖）
        at_limit = client.get(
            "/authorize",
            params=authorize_params(cid, "y" * MAX_STATE_LENGTH),
            follow_redirects=False,
        )
        assert at_limit.status_code == 302, at_limit.text
        assert "txn" in parse_qs(urlparse(at_limit.headers["location"]).query)


@pytest.mark.asyncio
async def test_telegram_otp_http_failure_does_not_leak_upstream_error(
    monkeypatch: pytest.MonkeyPatch,
):
    class _FailAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FailAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, json: dict[str, Any]) -> httpx.Response:
            return httpx.Response(
                400, json={"ok": False, "description": "Bad Request: chat_id=99887766 internal detail"}
            )

    monkeypatch.setattr("src.mcp.oauth_telegram.httpx.AsyncClient", _FailAsyncClient)
    notifier = TelegramOTPNotifier(bot_tokens=("111:secret",), manager=BotManager())
    with pytest.raises(OTPDeliveryError) as exc_info:
        await notifier.send_otp(
            user_id=OWNER_UID,
            code="123456",
            client_name="Claude",
            redirect_uri=REDIRECT_URI,
            expires_in_seconds=300,
        )
    assert "99887766" not in str(exc_info.value)
    assert "internal detail" not in str(exc_info.value)
