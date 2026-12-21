"""MCP OAuth 密钥、授权码、令牌与一次性验证码的哈希、脱敏、清洗及对称加解密工具。"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import unicodedata

from src.config import settings
from src.mcp.oauth_constants import (
    OTP_DIGITS,
    SECRET_PREFIX_ENCRYPTED,
    SECRET_PREFIX_PLAIN,
)
from src.utils.crypto import decrypt_secret, encrypt_secret

_BOT_TOKEN_URL_RE = re.compile(r"/bot[^/\s]+/")
_WHITESPACE_RUN_RE = re.compile(r"\s+")


def generate_random_token(nbytes: int = 32) -> str:
    """生成密码学安全的 URL-safe 随机令牌。"""
    return secrets.token_urlsafe(nbytes)


def generate_numeric_otp(digits: int = OTP_DIGITS) -> str:
    """生成固定长度的密码学安全数字一次性验证码。"""
    upper = 10**digits
    return f"{secrets.randbelow(upper):0{digits}d}"


def sha256_hex(raw: str) -> str:
    """对原始令牌或授权码计算 SHA-256 十六进制摘要（数据库不落明文）。"""
    return hashlib.sha256(raw.encode()).hexdigest()


def hmac_otp_hash(txn_id: str, otp_code: str) -> str:
    """以服务端 Pepper + 事务 ID 为密钥计算一次性验证码的 HMAC-SHA256 摘要。"""
    pepper = (settings.LLM_CONFIG_ENCRYPTION_KEY or "").strip()
    key = f"{pepper}:{txn_id}".encode()
    return hmac.new(key, otp_code.strip().encode(), hashlib.sha256).hexdigest()


def verify_otp_hash(txn_id: str, submitted_code: str, expected_hash: str) -> bool:
    """常量时间比对提交的验证码与已存摘要。"""
    candidate = hmac_otp_hash(txn_id, submitted_code)
    return hmac.compare_digest(candidate, expected_hash)


def redact_telegram_token(text: str) -> str:
    """脱敏可能包含 Telegram Bot Token 的 URL 或异常文本，防止密钥落入日志。"""
    return _BOT_TOKEN_URL_RE.sub("/bot<REDACTED>/", text)


def contains_control_chars(value: str) -> bool:
    """检测字符串是否包含换行、制表符或其他 Unicode 控制字符（防止消息伪造注入）。"""
    return any(unicodedata.category(ch).startswith("C") for ch in value)


def sanitize_single_line(value: str) -> str:
    """将任意换行、控制字符与连续空白折叠为单行安全文本。"""
    cleaned = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in value)
    return _WHITESPACE_RUN_RE.sub(" ", cleaned).strip()


def encode_client_secret(plain_secret: str | None) -> str | None:
    """持久化前强制使用 Fernet 加密动态客户端密钥（禁止静默降级明文落库）。"""
    if plain_secret is None:
        return None
    return f"{SECRET_PREFIX_ENCRYPTED}{encrypt_secret(plain_secret)}"


def decode_client_secret(stored_secret: str | None) -> str | None:
    """读取动态注册客户端密钥时自动还原 Fernet 密文（兼容读取历史 plain: 前缀）。"""
    if stored_secret is None:
        return None
    if stored_secret.startswith(SECRET_PREFIX_ENCRYPTED):
        return decrypt_secret(stored_secret[len(SECRET_PREFIX_ENCRYPTED) :])
    if stored_secret.startswith(SECRET_PREFIX_PLAIN):
        return stored_secret[len(SECRET_PREFIX_PLAIN) :]
    return stored_secret
