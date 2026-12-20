"""MCP OAuth 2.1 常量与安全参数定义（Single Source of Truth）。"""

from __future__ import annotations

# 支持的只读权限 Scope
MCP_OAUTH_DEFAULT_SCOPE = "mcp:read"
MCP_OAUTH_SCOPES: tuple[str, ...] = (MCP_OAUTH_DEFAULT_SCOPE,)

# OAuth 授权确认交互页面路径
OAUTH_CONSENT_PATH = "/oauth/consent"
OAUTH_SEND_OTP_PATH = "/oauth/consent/send-otp"
OAUTH_VERIFY_OTP_PATH = "/oauth/consent/verify"
OAUTH_DENY_PATH = "/oauth/consent/deny"

# 保留的 OAuth 精确路由路径与前缀（用于启动时防止与 MCP_PATH / health_path 冲突）
OAUTH_RESERVED_PATHS: frozenset[str] = frozenset(
    {
        "/authorize",
        "/token",
        "/register",
        "/revoke",
        OAUTH_CONSENT_PATH,
        OAUTH_SEND_OTP_PATH,
        OAUTH_VERIFY_OTP_PATH,
        OAUTH_DENY_PATH,
    }
)
OAUTH_RESERVED_PREFIXES: tuple[str, ...] = ("/.well-known/", "/oauth/")

# Token 与会话生命周期（秒）
DEFAULT_ACCESS_TOKEN_TTL_SECONDS = 3600  # 1 小时
DEFAULT_REFRESH_TOKEN_TTL_SECONDS = 2592000  # 30 天
PENDING_AUTH_TTL_SECONDS = 600  # 授权确认页 10 分钟有效
AUTH_CODE_TTL_SECONDS = 300  # 授权码 5 分钟有效

# Telegram 一次性验证码安全策略
OTP_DIGITS = 6
OTP_TTL_SECONDS = 300  # 验证码 5 分钟有效
OTP_COOLDOWN_SECONDS = 60  # 单次授权流两次发送间隔 60 秒
OTP_MAX_SENDS_PER_TXN = 3  # 单次授权流最多发送 3 次
OTP_MAX_ATTEMPTS = 5  # 单个验证码最多试错 5 次
OTP_GLOBAL_WINDOW_SECONDS = 900  # 全局滑动窗口 15 分钟
OTP_GLOBAL_MAX_SENDS = 10  # 15 分钟内全局最多发送 10 次验证码
OTP_ADVISORY_LOCK_KEY = 73570019  # PostgreSQL 事务级全局验证码限流锁键

# 动态客户端注册（DCR）与输入安全上限
MAX_REGISTERED_CLIENTS = 100
STALE_CLIENT_TTL_SECONDS = 86400  # 未完成过授权的 DCR 客户端 24 小时后自动清理
MAX_CLIENT_NAME_LENGTH = 256
MAX_CLIENT_METADATA_BYTES = 16384
MAX_REDIRECT_URI_LENGTH = 2048
CODE_CHALLENGE_MIN_LENGTH = 43
CODE_CHALLENGE_MAX_LENGTH = 128
CONSENT_MAX_FORM_BODY_BYTES = 16384

# DCR 禁止的危险回调协议头（OAuth 2.1 §2.3.1 / §7.1）
DISALLOWED_REDIRECT_SCHEMES: frozenset[str] = frozenset(
    {"javascript", "data", "vbscript", "blob", "file", "ftp", "about", "mailto", "tel"}
)
LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "[::1]", "::1"})

# 浏览器 CSRF Cookie 名称与静态兼容主体标识
CSRF_COOKIE_NAME = "chimey_mcp_oauth_csrf"
STATIC_TOKEN_CLIENT_ID = "static-bearer"
OWNER_SUBJECT_PREFIX = "tg:"

# 密钥密文前缀
SECRET_PREFIX_ENCRYPTED = "enc:"
SECRET_PREFIX_PLAIN = "plain:"
