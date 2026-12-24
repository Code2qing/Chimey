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

# PostgreSQL 事务级建议锁键（所有锁键集中定义，避免冲突）
OTP_ADVISORY_LOCK_KEY = 73570019  # 全局 OTP 配额预占锁
PENDING_AUTH_ADVISORY_LOCK_KEY = 73570020  # pending 授权事务上限锁
CLIENT_REG_ADVISORY_LOCK_KEY = 73570021  # DCR 客户端槽位分配锁
TOKEN_GLOBAL_REVOKE_LOCK_KEY = 73570022  # 全局一键吊销 vs 轮换并发锁

# 应用内全局滑动窗口限流策略（次数, 窗口秒数），作为反代限流之外的应用层纵深防御
OAUTH_RATE_LIMIT_REGISTER: tuple[int, int] = (15, 60)
OAUTH_RATE_LIMIT_AUTHORIZE: tuple[int, int] = (30, 60)
OAUTH_RATE_LIMIT_CONSENT: tuple[int, int] = (60, 60)
OAUTH_RATE_LIMIT_TOKEN: tuple[int, int] = (60, 60)

# 动态客户端注册（DCR）、待确认事务与输入安全上限
MAX_REGISTERED_CLIENTS = 100
STALE_CLIENT_TTL_SECONDS = 86400  # 未完成过授权的 DCR 客户端 24 小时后自动清理
# 优先保护处于待授权（10m）+ 授权码兑换（5m）生命周期内的未授权 DCR 客户端
UNUSED_CLIENT_GRACE_SECONDS = PENDING_AUTH_TTL_SECONDS + AUTH_CODE_TTL_SECONDS
MAX_PENDING_AUTHS = 100  # 待确认授权事务全局上限
# Gemini 等客户端的 state 约 1.3KB（加密令牌），512 会直接拒绝其授权；4096 覆盖之，
# 且回调 URL（redirect_uri ≤2048 + code + state）仍在 8000 字节预算内，灌表由 pending 上限兜底
MAX_STATE_LENGTH = 4096
MAX_CLIENT_NAME_LENGTH = 256
MAX_CLIENT_METADATA_BYTES = 16384
MAX_REDIRECT_URI_LENGTH = 2048
CODE_CHALLENGE_MIN_LENGTH = 43
CODE_CHALLENGE_MAX_LENGTH = 128
CONSENT_MAX_FORM_BODY_BYTES = 16384
OAUTH_PROTOCOL_MAX_BODY_BYTES = 32768
ADMIN_OAUTH_SESSIONS_LIMIT = 200

# DCR 禁止的危险回调协议头（OAuth 2.1 §2.3.1 / §7.1）
DISALLOWED_REDIRECT_SCHEMES: frozenset[str] = frozenset(
    {"javascript", "data", "vbscript", "blob", "file", "ftp", "about", "mailto", "tel"}
)
LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "[::1]", "::1"})

# 浏览器 CSRF Cookie 名称、语言偏好 Cookie 与静态兼容主体标识
CSRF_COOKIE_NAME = "chimey_mcp_oauth_csrf"
LANG_COOKIE_NAME = "chimey_mcp_oauth_lang"
STATIC_TOKEN_CLIENT_ID = "static-bearer"
OWNER_SUBJECT_PREFIX = "tg:"

# 密钥密文前缀
SECRET_PREFIX_ENCRYPTED = "enc:"
SECRET_PREFIX_PLAIN = "plain:"
