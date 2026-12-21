"""MCP OAuth 2.1 单人 Telegram 一次性验证码授权确认页路由。"""

from __future__ import annotations

import html
from typing import Any

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from src.mcp.oauth_consent import (
    MCPOAuthConsentService,
    OAuthConsentError,
    OTPRateLimitError,
    OTPVerificationError,
    PendingAuthNotFoundError,
    PendingAuthView,
)
from src.mcp.oauth_constants import (
    CONSENT_MAX_FORM_BODY_BYTES,
    CSRF_COOKIE_NAME,
    OAUTH_CONSENT_PATH,
    OAUTH_DENY_PATH,
    OAUTH_SEND_OTP_PATH,
    OAUTH_VERIFY_OTP_PATH,
    OTP_DIGITS,
    PENDING_AUTH_TTL_SECONDS,
)
from src.mcp.oauth_provider import MCPOAuthProvider

# 注意：不能设置 form-action 'self'，因为 W3C CSP Level 3 要求 form-action 校验表单提交后的
# 全部 302 重定向目标，会拦截浏览器跳回外部 MCP 客户端回调地址（如 https://claude.ai/...）。
_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"
    ),
}

_PAGE_CSS = """
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body {
  margin: 0; padding: 24px; min-height: 100vh;
  display: flex; align-items: center; justify-content: center;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: #f5f6f8; color: #18181b;
}
@media (prefers-color-scheme: dark) {
  body { background: #0f1115; color: #f4f4f5; }
  .card { background: #181b22; border-color: #2b303c; }
  .meta { background: #111318; border-color: #2b303c; }
  input { background: #111318; color: #f4f4f5; border-color: #363c4a; }
  .btn-secondary { background: #262b36; color: #f4f4f5; border-color: #363c4a; }
  .btn-danger { background: transparent; color: #f87171; border-color: #7f1d1d; }
}
.card {
  width: 100%; max-width: 440px; background: #ffffff;
  border: 1px solid #e4e4e7; border-radius: 14px; padding: 28px;
  box-shadow: 0 10px 30px rgba(0,0,0,0.06);
}
h1 { margin: 0 0 8px; font-size: 20px; }
.subtitle { margin: 0 0 20px; font-size: 14px; color: #71717a; line-height: 1.5; }
.meta {
  background: #fafafa; border: 1px solid #e4e4e7; border-radius: 10px;
  padding: 12px 14px; margin-bottom: 18px; font-size: 13px;
}
.meta-row { margin: 6px 0; word-break: break-all; }
.meta-label { color: #71717a; display: inline-block; min-width: 72px; }
.alert {
  padding: 10px 12px; border-radius: 8px; margin-bottom: 16px;
  font-size: 13px; line-height: 1.5;
}
.alert-ok { background: #ecfdf5; color: #065f46; border: 1px solid #a7f3d0; }
.alert-err { background: #fef2f2; color: #991b1b; border: 1px solid #fecaca; }
label { display: block; font-size: 13px; font-weight: 600; margin-bottom: 6px; }
input[type="text"] {
  width: 100%; padding: 11px 12px; font-size: 18px; letter-spacing: 6px;
  text-align: center; border-radius: 8px; border: 1px solid #d4d4d8; margin-bottom: 12px;
}
.actions { display: flex; flex-direction: column; gap: 10px; }
button {
  width: 100%; padding: 10px 14px; border-radius: 8px; font-size: 14px;
  font-weight: 600; cursor: pointer; border: 1px solid transparent;
}
.btn-primary { background: #2563eb; color: #ffffff; }
.btn-secondary { background: #f4f4f5; color: #18181b; border-color: #d4d4d8; }
.btn-danger { background: #ffffff; color: #dc2626; border-color: #fecaca; margin-top: 8px; }
.hint { margin-top: 10px; font-size: 12px; color: #71717a; text-align: center; }
"""


def _render_error_page(title: str, message: str, *, status_code: int = 400) -> HTMLResponse:
    safe_title = html.escape(title)
    safe_msg = html.escape(message)
    body = (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{safe_title}</title><style>{_PAGE_CSS}</style></head><body>"
        f"<div class='card'><h1>{safe_title}</h1>"
        f"<div class='alert alert-err'>{safe_msg}</div>"
        "<p class='hint'>请关闭本页面并从 MCP 客户端重新发起连接。</p></div></body></html>"
    )
    return HTMLResponse(content=body, status_code=status_code, headers=_SECURITY_HEADERS)


def _render_consent_page(
    view: PendingAuthView,
    *,
    csrf_token: str,
    info_message: str | None = None,
    error_message: str | None = None,
    status_code: int = 200,
    extra_headers: dict[str, str] | None = None,
) -> HTMLResponse:
    alert_html = ""
    if error_message:
        alert_html = f"<div class='alert alert-err'>{html.escape(error_message)}</div>"
    elif info_message:
        alert_html = f"<div class='alert alert-ok'>{html.escape(info_message)}</div>"

    send_label = (
        f"重新发送验证码（剩余冷却 {view.cooldown_remaining}s）"
        if view.cooldown_remaining > 0
        else ("重新发送到 Telegram" if view.otp_sent else "向 Telegram 发送一次性验证码")
    )
    hidden_inputs = (
        f"<input type='hidden' name='txn' value='{html.escape(view.txn_id)}'>"
        f"<input type='hidden' name='csrf_token' value='{html.escape(csrf_token)}'>"
    )
    body = (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Chimey MCP 授权确认</title><style>{_PAGE_CSS}</style></head><body>"
        "<div class='card'>"
        "<h1>Chimey MCP 授权登录</h1>"
        "<p class='subtitle'>确认客户端信息后，点击下方按钮向你的 Telegram 私聊发送 6 位一次性验证码。</p>"
        "<div class='meta'>"
        f"<div class='meta-row'><span class='meta-label'>客户端</span><strong>{html.escape(view.client_name)}</strong></div>"
        f"<div class='meta-row'><span class='meta-label'>回调地址</span><code>{html.escape(view.redirect_uri)}</code></div>"
        f"<div class='meta-row'><span class='meta-label'>申请权限</span><code>{html.escape(' '.join(view.scopes))}</code></div>"
        "</div>"
        f"{alert_html}"
        f"<form method='post' action='{OAUTH_SEND_OTP_PATH}' style='margin-bottom:16px;'>"
        f"{hidden_inputs}"
        f"<button type='submit' class='btn-secondary'>{html.escape(send_label)}</button>"
        "</form>"
        f"<form method='post' action='{OAUTH_VERIFY_OTP_PATH}' class='actions'>"
        f"{hidden_inputs}"
        f"<label for='otp_code'>Telegram {OTP_DIGITS} 位一次性验证码</label>"
        f"<input id='otp_code' name='otp_code' type='text' inputmode='numeric' "
        f"autocomplete='one-time-code' maxlength='{OTP_DIGITS}' placeholder='000000' required>"
        "<button type='submit' class='btn-primary'>验证并同意授权</button>"
        "</form>"
        f"<form method='post' action='{OAUTH_DENY_PATH}'>"
        f"{hidden_inputs}"
        "<button type='submit' class='btn-danger'>拒绝本次授权</button>"
        "</form>"
        f"<p class='hint'>已发送 {view.otp_send_count}/{view.otp_max_sends} 次 · "
        f"本授权页约 {max(1, view.expires_in_seconds // 60)} 分钟内有效</p>"
        "</div></body></html>"
    )
    headers = {**_SECURITY_HEADERS, **(extra_headers or {})}
    return HTMLResponse(content=body, status_code=status_code, headers=headers)


class _ConsentRouteHandlers:
    """授权确认页与 OTP 交互表单处理器集合。"""

    def __init__(self, consent: MCPOAuthConsentService, *, secure_cookie: bool) -> None:
        self._consent = consent
        self._secure_cookie = secure_cookie

    @staticmethod
    async def _parse_form(request: Request) -> tuple[tuple[str, str, str] | None, Response | None]:
        raw_len = request.headers.get("content-length")
        if raw_len and raw_len.isdigit() and int(raw_len) > CONSENT_MAX_FORM_BODY_BYTES:
            return None, _render_error_page("请求体过大", "表单提交内容超出允许大小。", status_code=413)
        raw_body = await request.body()
        if len(raw_body) > CONSENT_MAX_FORM_BODY_BYTES:
            return None, _render_error_page("请求体过大", "表单提交内容超出允许大小。", status_code=413)
        try:
            form: Any = await request.form()
        except Exception:
            return None, _render_error_page("请求格式无效", "无法解析表单数据，请刷新页面重试。", status_code=400)
        return (
            str(form.get("txn") or "").strip(),
            str(form.get("csrf_token") or "").strip(),
            str(form.get("otp_code") or "").strip(),
        ), None

    def _clear_csrf_cookie(self, resp: Response) -> None:
        resp.delete_cookie(
            key=CSRF_COOKIE_NAME,
            path="/oauth",
            secure=self._secure_cookie,
            httponly=True,
            samesite="lax",
        )

    async def _check_csrf(self, request: Request, txn_id: str, form_csrf: str) -> Response | None:
        cookie_csrf = request.cookies.get(CSRF_COOKIE_NAME)
        if not txn_id or not await self._consent.verify_csrf_token(
            txn_id, cookie_token=cookie_csrf, form_token=form_csrf
        ):
            return _render_error_page(
                "安全校验失败",
                "CSRF 校验未通过或授权已失效，请重新发起连接。",
                status_code=403,
            )
        return None

    async def _render_retry_error(
        self,
        txn_id: str,
        form_csrf: str,
        message: str,
        status_code: int,
        *,
        retry_after: int = 0,
    ) -> Response:
        try:
            view = await self._consent.get_pending_view(txn_id)
        except PendingAuthNotFoundError as exc:
            return _render_error_page("授权已失效", str(exc), status_code=400)
        extra = {"Retry-After": str(retry_after)} if retry_after > 0 else None
        return _render_consent_page(
            view,
            csrf_token=form_csrf,
            error_message=message,
            status_code=status_code,
            extra_headers=extra,
        )

    async def handle_consent_get(self, request: Request) -> Response:
        txn_id = (request.query_params.get("txn") or "").strip()
        if not txn_id:
            return _render_error_page("缺少授权参数", "缺少 txn 参数，请从 MCP 客户端重新发起授权。")
        try:
            view, csrf_token = await self._consent.prepare_consent_page(
                txn_id,
                existing_cookie_token=request.cookies.get(CSRF_COOKIE_NAME),
            )
        except PendingAuthNotFoundError as exc:
            return _render_error_page("授权已失效", str(exc), status_code=400)

        resp = _render_consent_page(view, csrf_token=csrf_token)
        resp.set_cookie(
            key=CSRF_COOKIE_NAME,
            value=csrf_token,
            max_age=PENDING_AUTH_TTL_SECONDS,
            path="/oauth",
            httponly=True,
            secure=self._secure_cookie,
            samesite="lax",
        )
        return resp

    async def handle_send_otp(self, request: Request) -> Response:
        fields, parse_err = await self._parse_form(request)
        if parse_err is not None or fields is None:
            return parse_err or _render_error_page("请求格式无效", "表单解析失败。")
        txn_id, form_csrf, _ = fields
        if err := await self._check_csrf(request, txn_id, form_csrf):
            return err
        try:
            view = await self._consent.send_otp(txn_id)
        except PendingAuthNotFoundError as exc:
            return _render_error_page("授权已失效", str(exc), status_code=400)
        except OTPRateLimitError as exc:
            return await self._render_retry_error(
                txn_id, form_csrf, str(exc), 429, retry_after=exc.retry_after
            )
        except OAuthConsentError as exc:
            return await self._render_retry_error(txn_id, form_csrf, str(exc), 400)

        return _render_consent_page(
            view,
            csrf_token=form_csrf,
            info_message="验证码已发送至你的 Telegram 私聊（5 分钟内有效），请输入后确认授权。",
        )

    async def handle_verify_otp(self, request: Request) -> Response:
        fields, parse_err = await self._parse_form(request)
        if parse_err is not None or fields is None:
            return parse_err or _render_error_page("请求格式无效", "表单解析失败。")
        txn_id, form_csrf, otp_code = fields
        if err := await self._check_csrf(request, txn_id, form_csrf):
            return err
        try:
            redirect_url = await self._consent.verify_otp_and_issue_code(txn_id, otp_code)
        except PendingAuthNotFoundError as exc:
            return _render_error_page("授权已失效", str(exc), status_code=400)
        except OTPVerificationError as exc:
            return await self._render_retry_error(txn_id, form_csrf, str(exc), 400)

        resp = RedirectResponse(url=redirect_url, status_code=302, headers=_SECURITY_HEADERS)
        self._clear_csrf_cookie(resp)
        return resp

    async def handle_deny(self, request: Request) -> Response:
        fields, parse_err = await self._parse_form(request)
        if parse_err is not None or fields is None:
            return parse_err or _render_error_page("请求格式无效", "表单解析失败。")
        txn_id, form_csrf, _ = fields
        if err := await self._check_csrf(request, txn_id, form_csrf):
            return err
        try:
            redirect_url = await self._consent.deny_authorization(txn_id)
        except PendingAuthNotFoundError as exc:
            return _render_error_page("授权已失效", str(exc), status_code=400)

        resp = RedirectResponse(url=redirect_url, status_code=302, headers=_SECURITY_HEADERS)
        self._clear_csrf_cookie(resp)
        return resp


def register_oauth_ui_routes(
    server: MCPServer,
    provider: MCPOAuthProvider,
    *,
    secure_cookie: bool,
) -> None:
    """在 MCPServer 上注册 Telegram OTP 授权确认页与表单提交路由。"""
    handlers = _ConsentRouteHandlers(provider.consent, secure_cookie=secure_cookie)
    server.custom_route(OAUTH_CONSENT_PATH, methods=["GET"])(handlers.handle_consent_get)
    server.custom_route(OAUTH_SEND_OTP_PATH, methods=["POST"])(handlers.handle_send_otp)
    server.custom_route(OAUTH_VERIFY_OTP_PATH, methods=["POST"])(handlers.handle_verify_otp)
    server.custom_route(OAUTH_DENY_PATH, methods=["POST"])(handlers.handle_deny)
