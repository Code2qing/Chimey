"""通用 Fernet 对称加解密与密钥脱敏工具（供 LLM/TTS 供应商、Bot 凭据与全局配置共享）。"""

from cryptography.fernet import Fernet, InvalidToken

from src.config import settings
from src.i18n import t


class SecretKeyConfigError(ValueError):
    """未配置或非法配置 LLM_CONFIG_ENCRYPTION_KEY。"""


class SecretDecryptError(ValueError):
    """密文解密失败（密钥已更换或密文损坏）。"""


def _get_fernet() -> Fernet:
    key = (settings.LLM_CONFIG_ENCRYPTION_KEY or "").strip()
    if not key:
        raise SecretKeyConfigError(
            "未配置 LLM_CONFIG_ENCRYPTION_KEY，无法保存 API Key。"
            "请在 .env 中设置（生成：python3 -c \"import os, base64; "
            "print(base64.urlsafe_b64encode(os.urandom(32)).decode())\"）"
        )
    try:
        return Fernet(key.encode())
    except Exception as exc:
        raise SecretKeyConfigError(f"LLM_CONFIG_ENCRYPTION_KEY 非法：{exc}") from exc


def encrypt_secret(plain: str) -> str:
    """使用 Fernet 对称加密明文密钥。"""
    return _get_fernet().encrypt(plain.strip().encode()).decode()


def decrypt_secret(enc: str) -> str:
    """解密 Fernet 密文，缺失密钥或令牌无效时抛出明确异常。"""
    fernet = _get_fernet()
    try:
        return fernet.decrypt(enc.encode()).decode()
    except InvalidToken as exc:
        raise SecretDecryptError(
            "API Key 解密失败（加密密钥可能已更换），请联系超管重新配置密钥。"
        ) from exc


def mask_secret(
    plain: str | None,
    *,
    unset_label: str | None = None,
    locale: str | None = None,
) -> str:
    """将明文密钥脱敏为首尾掩码形式用于控制台展示。"""
    if not plain:
        return unset_label if unset_label is not None else t("common.status.unset", locale)
    if len(plain) <= 8:
        return "****"
    return f"{plain[:3]}…{plain[-4:]}"
