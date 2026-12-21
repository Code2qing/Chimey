"""MCP OAuth Telegram Bot 一次性验证码发送器（支持内嵌 BotManager 多 Bot 回退与独立 HTTP API 回退）。"""

from __future__ import annotations

import html
import logging
from collections.abc import Sequence
from typing import Protocol

import httpx

from src.bot.manager import BotManager, bot_manager
from src.mcp.oauth_crypto import redact_telegram_token, sanitize_single_line

logger = logging.getLogger("chimey.mcp.oauth.telegram")

TELEGRAM_API_BASE = "https://api.telegram.org"
TELEGRAM_SEND_TIMEOUT_SECONDS = 10.0
_MAX_DISPLAY_CLIENT_NAME = 128
_MAX_DISPLAY_REDIRECT_URI = 512


class OTPDeliveryError(RuntimeError):
    """Telegram 一次性验证码发送失败时抛出的业务异常。"""


class OTPNotifier(Protocol):
    """一次性验证码发送通道协议（便于测试注入桩实现）。"""

    async def send_otp(
        self,
        *,
        user_id: int,
        code: str,
        client_name: str,
        redirect_uri: str,
        expires_in_seconds: int,
    ) -> None: ...


def _truncate(value: str, max_len: int) -> str:
    if len(value) <= max_len:
        return value
    return f"{value[: max_len - 1]}…"


def format_otp_message(
    *,
    code: str,
    client_name: str,
    redirect_uri: str,
    expires_in_seconds: int,
) -> str:
    """构造带单行控制符清洗、HTML 转义与长度截断的 Telegram 私聊验证码消息。"""
    safe_code = html.escape(sanitize_single_line(code))
    clean_client = sanitize_single_line(client_name or "") or "未知 MCP 客户端"
    clean_redirect = sanitize_single_line(redirect_uri or "")
    safe_client = html.escape(_truncate(clean_client, _MAX_DISPLAY_CLIENT_NAME))
    safe_redirect = html.escape(_truncate(clean_redirect, _MAX_DISPLAY_REDIRECT_URI))
    ttl_minutes = max(1, (expires_in_seconds + 59) // 60)
    return (
        "<b>🔐 Chimey MCP OAuth 授权验证码</b>\n\n"
        f"验证码：<code>{safe_code}</code>（{ttl_minutes} 分钟内有效）\n"
        f"客户端：<b>{safe_client}</b>\n"
        f"回调地址：<code>{safe_redirect}</code>\n\n"
        "如非本人正在连接 MCP 客户端，请直接忽略此消息。"
    )


class TelegramOTPNotifier:
    """优先复用在线 aiogram Bot（支持多 Bot 依次回退），独立模式回退直连 Telegram Bot API。"""

    def __init__(
        self,
        *,
        bot_tokens: Sequence[str] = (),
        manager: BotManager = bot_manager,
        api_base: str = TELEGRAM_API_BASE,
        timeout: float = TELEGRAM_SEND_TIMEOUT_SECONDS,
    ) -> None:
        self._bot_tokens = tuple(t.strip() for t in bot_tokens if t and t.strip())
        self._manager = manager
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout
        # 禁止 httpx/httpcore 在 INFO 级别打印包含 /bot<TOKEN>/ 的完整请求 URL
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)

    async def send_otp(
        self,
        *,
        user_id: int,
        code: str,
        client_name: str,
        redirect_uri: str,
        expires_in_seconds: int,
    ) -> None:
        text = format_otp_message(
            code=code,
            client_name=client_name,
            redirect_uri=redirect_uri,
            expires_in_seconds=expires_in_seconds,
        )
        live_bots = self._manager.get_all_bots()
        if live_bots:
            await self._send_via_live_bots(live_bots=live_bots, user_id=user_id, text=text)
            return

        await self._send_via_http_api(user_id=user_id, text=text)

    async def _send_via_live_bots(
        self, *, live_bots: Sequence[object], user_id: int, text: str
    ) -> None:
        last_exc: Exception | None = None
        for bot in live_bots:
            try:
                await bot.send_message(chat_id=user_id, text=text, parse_mode="HTML")  # type: ignore[attr-defined]
                return
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "通过在线 Bot 发送 MCP OAuth 验证码失败: %s",
                    redact_telegram_token(str(exc)),
                )
        raise OTPDeliveryError(
            "Telegram 验证码发送失败，请确认已向 Bot 私聊发送过 /start 且服务网络正常。"
        ) from last_exc

    async def _send_via_http_api(self, *, user_id: int, text: str) -> None:
        if not self._bot_tokens:
            raise OTPDeliveryError("未配置可用的 Telegram Bot Token，无法发送验证码。")

        last_err = "未知错误"
        payload = {"chat_id": user_id, "text": text, "parse_mode": "HTML"}
        for token in self._bot_tokens:
            url = f"{self._api_base}/bot{token}/sendMessage"
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.post(url, json=payload)
                data = resp.json() if resp.content else {}
            except Exception as exc:
                last_err = type(exc).__name__
                logger.warning(
                    "独立模式直连 Telegram Bot API 发送验证码异常 (%s): %s",
                    type(exc).__name__,
                    redact_telegram_token(str(exc)),
                )
                continue

            if resp.status_code == 200 and data.get("ok"):
                return
            last_err = redact_telegram_token(str(data.get("description") or f"HTTP {resp.status_code}"))
            logger.warning("Telegram Bot API 拒绝发送验证码: %s", last_err)

        logger.warning("MCP OAuth 全部 Bot Token 发送验证码均失败（末次错误: %s）", last_err)
        raise OTPDeliveryError(
            "Telegram 验证码发送失败，请确认已向 Bot 私聊发送 /start 并查看服务端日志。"
        )
