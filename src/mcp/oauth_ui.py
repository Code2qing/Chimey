"""MCP OAuth 2.1 单人 Telegram 一次性验证码授权确认页路由。"""

from __future__ import annotations

import html
from typing import Any
from urllib.parse import urlencode

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from src.i18n import LOCALE_EN, LOCALE_ZH_CN, normalize_locale, resolve_http_locale, t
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
    LANG_COOKIE_NAME,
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
  .lang-switch { color: #a1a1aa; border-color: #363c4a; }
}
.card {
  width: 100%; max-width: 440px; background: #ffffff;
  border: 1px solid #e4e4e7; border-radius: 14px; padding: 28px;
  box-shadow: 0 10px 30px rgba(0,0,0,0.06);
}
.card-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.lang-switch {
  flex-shrink: 0; font-size: 12px; color: #52525b; text-decoration: none;
  border: 1px solid #d4d4d8; border-radius: 6px; padding: 4px 8px;
}
h1 { margin: 0 0 8px; font-size: 20px; }
.subtitle { margin: 0 0 20px; font-size: 14px; color: #71717a; line-height: 1.5; }
.meta {
  background: #fafafa; border: 1px solid #e4e4e7; border-radius: 10px;
  padding: 12px 14px; margin-bottom: 18px; font-size: 13px;
}
.meta-row { margin: 6px 0; word-break: break-all; }
.meta-label { color: #71717a; display: inline-block; min-width: 82px; }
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


def _resolve_request_locale(request: Request) -> str:
    return resolve_http_locale(
        query_lang=request.query_params.get("lang"),
        cookie_lang=request.cookies.get(LANG_COOKIE_NAME),
        accept_language=request.headers.get("accept-language"),
    )


def _render_error_page(
    title: str,
    message: str,
    *,
    status_code: int = 400,
    locale: str = LOCALE_ZH_CN,
) -> HTMLResponse:
    safe_title = html.escape(title)
    safe_msg = html.escape(message)
    footer = html.escape(t("mcp.ui.err_footer", locale))
    body = (
        f"<!DOCTYPE html><html lang='{html.escape(locale)}'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{safe_title}</title><style>{_PAGE_CSS}</style></head><body>"
        f"<div class='card'><h1>{safe_title}</h1>"
        f"<div class='alert alert-err'>{safe_msg}</div>"
        f"<p class='hint'>{footer}</p></div></body></html>"
    )
    return HTMLResponse(content=body, status_code=status_code, headers=_SECURITY_HEADERS)


def _build_lang_toggle_link(txn_id: str, locale: str) -> str:
    target_lang = "zh-CN" if locale == LOCALE_EN else "en"
    label = "简体中文" if locale == LOCALE_EN else "English"
    href = f"{OAUTH_CONSENT_PATH}?{urlencode({'txn': txn_id, 'lang': target_lang})}"
    return f"<a class='lang-switch' href='{html.escape(href)}'>{html.escape(label)}</a>"


def _render_consent_page(
    view: PendingAuthView,
    *,
    csrf_token: str,
    locale: str = LOCALE_ZH_CN,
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

    if view.cooldown_remaining > 0:
        send_label = t("mcp.ui.btn_cooldown", locale, seconds=view.cooldown_remaining)
    elif view.otp_sent:
        send_label = t("mcp.ui.btn_resend", locale)
    else:
        send_label = t("mcp.ui.btn_send", locale)

    hidden_inputs = (
        f"<input type='hidden' name='txn' value='{html.escape(view.txn_id)}'>"
        f"<input type='hidden' name='csrf_token' value='{html.escape(csrf_token)}'>"
    )
    page_title = html.escape(t("mcp.ui.page_title", locale))
    heading = html.escape(t("mcp.ui.heading", locale))
    subtitle = html.escape(t("mcp.ui.subtitle", locale, digits=OTP_DIGITS))
    label_client = html.escape(t("mcp.ui.label_client", locale))
    label_redirect = html.escape(t("mcp.ui.label_redirect", locale))
    label_scopes = html.escape(t("mcp.ui.label_scopes", locale))
    otp_label = html.escape(t("mcp.ui.otp_label", locale, digits=OTP_DIGITS))
    btn_verify = html.escape(t("mcp.ui.btn_verify", locale))
    btn_deny = html.escape(t("mcp.ui.btn_deny", locale))
    hint_footer = html.escape(
        t(
            "mcp.ui.hint_footer",
            locale,
            sent=view.otp_send_count,
            max_sends=view.otp_max_sends,
            minutes=max(1, view.expires_in_seconds // 60),
        )
    )
    lang_link = _build_lang_toggle_link(view.txn_id, locale)
    body = (
        f"<!DOCTYPE html><html lang='{html.escape(locale)}'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{page_title}</title><style>{_PAGE_CSS}</style></head><body>"
        "<div class='card'>"
        f"<div class='card-header'><h1>{heading}</h1>{lang_link}</div>"
        f"<p class='subtitle'>{subtitle}</p>"
        "<div class='meta'>"
        f"<div class='meta-row'><span class='meta-label'>{label_client}</span><strong>{html.escape(view.client_name)}</strong></div>"
        f"<div class='meta-row'><span class='meta-label'>{label_redirect}</span><code>{html.escape(view.redirect_uri)}</code></div>"
        f"<div class='meta-row'><span class='meta-label'>{label_scopes}</span><code>{html.escape(' '.join(view.scopes))}</code></div>"
        "</div>"
        f"{alert_html}"
        f"<form method='post' action='{OAUTH_SEND_OTP_PATH}' style='margin-bottom:16px;'>"
        f"{hidden_inputs}"
        f"<button type='submit' class='btn-secondary'>{html.escape(send_label)}</button>"
        "</form>"
        f"<form method='post' action='{OAUTH_VERIFY_OTP_PATH}' class='actions'>"
        f"{hidden_inputs}"
        f"<label for='otp_code'>{otp_label}</label>"
        f"<input id='otp_code' name='otp_code' type='text' inputmode='numeric' "
        f"autocomplete='one-time-code' maxlength='{OTP_DIGITS}' placeholder='000000' required>"
        f"<button type='submit' class='btn-primary'>{btn_verify}</button>"
        "</form>"
        f"<form method='post' action='{OAUTH_DENY_PATH}'>"
        f"{hidden_inputs}"
        f"<button type='submit' class='btn-danger'>{btn_deny}</button>"
        "</form>"
        f"<p class='hint'>{hint_footer}</p>"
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
    async def _parse_form(
        request: Request, locale: str
    ) -> tuple[tuple[str, str, str] | None, Response | None]:
        raw_len = request.headers.get("content-length")
        if raw_len and raw_len.isdigit() and int(raw_len) > CONSENT_MAX_FORM_BODY_BYTES:
            return None, _render_error_page(
                t("mcp.ui.err_body_title", locale),
                t("mcp.ui.err_body_msg", locale),
                status_code=413,
                locale=locale,
            )
        raw_body = await request.body()
        if len(raw_body) > CONSENT_MAX_FORM_BODY_BYTES:
            return None, _render_error_page(
                t("mcp.ui.err_body_title", locale),
                t("mcp.ui.err_body_msg", locale),
                status_code=413,
                locale=locale,
            )
        try:
            form: Any = await request.form()
        except Exception:
            return None, _render_error_page(
                t("mcp.ui.err_form_title", locale),
                t("mcp.ui.err_form_msg", locale),
                status_code=400,
                locale=locale,
            )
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

    async def _check_csrf(
        self, request: Request, txn_id: str, form_csrf: str, locale: str
    ) -> Response | None:
        cookie_csrf = request.cookies.get(CSRF_COOKIE_NAME)
        if not txn_id or not await self._consent.verify_csrf_token(
            txn_id, cookie_token=cookie_csrf, form_token=form_csrf
        ):
            return _render_error_page(
                t("mcp.ui.err_csrf_title", locale),
                t("mcp.ui.err_csrf_msg", locale),
                status_code=403,
                locale=locale,
            )
        return None

    async def _render_retry_error(
        self,
        txn_id: str,
        form_csrf: str,
        message: str,
        status_code: int,
        *,
        locale: str,
        retry_after: int = 0,
    ) -> Response:
        try:
            view = await self._consent.get_pending_view(txn_id, locale=locale)
        except PendingAuthNotFoundError as exc:
            return _render_error_page(
                t("mcp.ui.err_expired_title", locale), str(exc), status_code=400, locale=locale
            )
        extra = {"Retry-After": str(retry_after)} if retry_after > 0 else None
        return _render_consent_page(
            view,
            csrf_token=form_csrf,
            locale=locale,
            error_message=message,
            status_code=status_code,
            extra_headers=extra,
        )

    async def handle_consent_get(self, request: Request) -> Response:
        locale = _resolve_request_locale(request)
        txn_id = (request.query_params.get("txn") or "").strip()
        if not txn_id:
            return _render_error_page(
                t("mcp.ui.err_missing_txn_title", locale),
                t("mcp.ui.err_missing_txn_msg", locale),
                locale=locale,
            )
        try:
            view, csrf_token = await self._consent.prepare_consent_page(
                txn_id,
                existing_cookie_token=request.cookies.get(CSRF_COOKIE_NAME),
                locale=locale,
            )
        except PendingAuthNotFoundError as exc:
            return _render_error_page(
                t("mcp.ui.err_expired_title", locale), str(exc), status_code=400, locale=locale
            )

        resp = _render_consent_page(view, csrf_token=csrf_token, locale=locale)
        resp.set_cookie(
            key=CSRF_COOKIE_NAME,
            value=csrf_token,
            max_age=PENDING_AUTH_TTL_SECONDS,
            path="/oauth",
            httponly=True,
            secure=self._secure_cookie,
            samesite="lax",
        )
        explicit_lang = normalize_locale(request.query_params.get("lang"))
        if explicit_lang is not None:
            resp.set_cookie(
                key=LANG_COOKIE_NAME,
                value=explicit_lang,
                max_age=PENDING_AUTH_TTL_SECONDS,
                path="/oauth",
                httponly=True,
                secure=self._secure_cookie,
                samesite="lax",
            )
        return resp

    async def handle_send_otp(self, request: Request) -> Response:
        locale = _resolve_request_locale(request)
        fields, parse_err = await self._parse_form(request, locale)
        if parse_err is not None or fields is None:
            return parse_err or _render_error_page(
                t("mcp.ui.err_form_title", locale), t("mcp.ui.err_form_fail", locale), locale=locale
            )
        txn_id, form_csrf, _ = fields
        if err := await self._check_csrf(request, txn_id, form_csrf, locale):
            return err
        try:
            view = await self._consent.send_otp(txn_id, locale=locale)
        except PendingAuthNotFoundError as exc:
            return _render_error_page(
                t("mcp.ui.err_expired_title", locale), str(exc), status_code=400, locale=locale
            )
        except OTPRateLimitError as exc:
            return await self._render_retry_error(
                txn_id, form_csrf, str(exc), 429, locale=locale, retry_after=exc.retry_after
            )
        except OAuthConsentError as exc:
            return await self._render_retry_error(txn_id, form_csrf, str(exc), 400, locale=locale)

        return _render_consent_page(
            view,
            csrf_token=form_csrf,
            locale=locale,
            info_message=t("mcp.ui.otp_sent_info", locale),
        )

    async def handle_verify_otp(self, request: Request) -> Response:
        locale = _resolve_request_locale(request)
        fields, parse_err = await self._parse_form(request, locale)
        if parse_err is not None or fields is None:
            return parse_err or _render_error_page(
                t("mcp.ui.err_form_title", locale), t("mcp.ui.err_form_fail", locale), locale=locale
            )
        txn_id, form_csrf, otp_code = fields
        if err := await self._check_csrf(request, txn_id, form_csrf, locale):
            return err
        try:
            redirect_url = await self._consent.verify_otp_and_issue_code(
                txn_id, otp_code, locale=locale
            )
        except PendingAuthNotFoundError as exc:
            return _render_error_page(
                t("mcp.ui.err_expired_title", locale), str(exc), status_code=400, locale=locale
            )
        except OTPVerificationError as exc:
            return await self._render_retry_error(txn_id, form_csrf, str(exc), 400, locale=locale)

        resp = RedirectResponse(url=redirect_url, status_code=302, headers=_SECURITY_HEADERS)
        self._clear_csrf_cookie(resp)
        return resp

    async def handle_deny(self, request: Request) -> Response:
        locale = _resolve_request_locale(request)
        fields, parse_err = await self._parse_form(request, locale)
        if parse_err is not None or fields is None:
            return parse_err or _render_error_page(
                t("mcp.ui.err_form_title", locale), t("mcp.ui.err_form_fail", locale), locale=locale
            )
        txn_id, form_csrf, _ = fields
        if err := await self._check_csrf(request, txn_id, form_csrf, locale):
            return err
        try:
            redirect_url = await self._consent.deny_authorization(txn_id, locale=locale)
        except PendingAuthNotFoundError as exc:
            return _render_error_page(
                t("mcp.ui.err_expired_title", locale), str(exc), status_code=400, locale=locale
            )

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
