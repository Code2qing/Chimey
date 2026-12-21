"""MCP OAuth 2.1 动态客户端注册（DCR）与 PKCE 请求参数校验器。"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.provider import AuthorizeError, RegistrationError
from mcp.shared.auth import OAuthClientInformationFull

from src.mcp.oauth_constants import (
    CODE_CHALLENGE_MAX_LENGTH,
    CODE_CHALLENGE_MIN_LENGTH,
    DISALLOWED_REDIRECT_SCHEMES,
    LOOPBACK_HOSTS,
    MAX_CLIENT_METADATA_BYTES,
    MAX_CLIENT_NAME_LENGTH,
    MAX_REDIRECT_URI_LENGTH,
    MAX_STATE_LENGTH,
)
from src.mcp.oauth_crypto import contains_control_chars

_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$")
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def validate_redirect_uri(raw_uri: str) -> None:
    """按 OAuth 2.1 §2.3.1 / §7.1 与 RFC 8252 校验动态注册回调地址。"""
    if len(raw_uri) > MAX_REDIRECT_URI_LENGTH:
        raise RegistrationError("invalid_redirect_uri", "redirect_uri exceeds maximum length.")
    parsed = urlparse(raw_uri)
    if parsed.fragment:
        raise RegistrationError("invalid_redirect_uri", "redirect_uri must not contain a fragment.")
    scheme = (parsed.scheme or "").lower()
    if not scheme or not _SCHEME_RE.match(scheme) or scheme in DISALLOWED_REDIRECT_SCHEMES:
        raise RegistrationError(
            "invalid_redirect_uri", f"Unsupported redirect_uri scheme: {scheme!r}"
        )
    if scheme == "https":
        if not parsed.netloc:
            raise RegistrationError("invalid_redirect_uri", "https redirect_uri must include host.")
        return
    if scheme == "http":
        host = (parsed.hostname or "").lower()
        if host not in LOOPBACK_HOSTS:
            raise RegistrationError(
                "invalid_redirect_uri",
                "http redirect_uri is only allowed for loopback hosts (localhost/127.0.0.1/[::1]).",
            )


def validate_client_registration(
    client_info: OAuthClientInformationFull,
    metadata: dict[str, Any],
) -> None:
    """校验 DCR 客户端名称、元数据体积与全部 redirect_uris。"""
    if client_info.client_name:
        if len(client_info.client_name) > MAX_CLIENT_NAME_LENGTH:
            raise RegistrationError(
                "invalid_client_metadata",
                f"client_name must not exceed {MAX_CLIENT_NAME_LENGTH} characters.",
            )
        if contains_control_chars(client_info.client_name):
            raise RegistrationError(
                "invalid_client_metadata",
                "client_name must not contain newlines or control characters.",
            )
    if len(json.dumps(metadata, ensure_ascii=False).encode("utf-8")) > MAX_CLIENT_METADATA_BYTES:
        raise RegistrationError(
            "invalid_client_metadata",
            "Client metadata exceeds maximum allowed size.",
        )
    if not client_info.redirect_uris:
        raise RegistrationError("invalid_redirect_uri", "At least one redirect_uri is required.")
    for uri in client_info.redirect_uris:
        validate_redirect_uri(str(uri))


def validate_authorize_params(code_challenge: str, state: str | None) -> None:
    """校验授权请求中的 state 长度与 PKCE S256 code_challenge 格式。"""
    if state and len(state) > MAX_STATE_LENGTH:
        raise AuthorizeError(
            "invalid_request",
            f"state must not exceed {MAX_STATE_LENGTH} characters.",
        )
    if not (CODE_CHALLENGE_MIN_LENGTH <= len(code_challenge) <= CODE_CHALLENGE_MAX_LENGTH):
        raise AuthorizeError("invalid_request", "Invalid PKCE code_challenge length.")
    if not _PKCE_CHALLENGE_RE.match(code_challenge):
        raise AuthorizeError("invalid_request", "Invalid PKCE code_challenge format.")
