import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 已于 0016 迁出 .env 的运行期配置环境变量名（仅用于启动期告警提示，不再读取或导入）
DEPRECATED_RUNTIME_ENV_KEYS: frozenset[str] = frozenset(
    {
        "INACTIVE_PROMPT_ADMIN_USERNAME",
        "REDIS_STREAM_RETENTION_DAYS",
        "STREAM_PENDING_SWEEP_SECONDS",
        "LLM_MAX_ITERATIONS",
        "PROACTIVE_VELOCITY_WINDOW_SECONDS",
        "PROACTIVE_VELOCITY_MSG_THRESHOLD",
        "PROACTIVE_VELOCITY_USER_THRESHOLD",
        "PROACTIVE_UTILITY_DELAY_SECONDS",
        "PROACTIVE_BANTER_DELAY_SECONDS",
        "PROACTIVE_DEFAULT_MIN_MESSAGE_GAP",
        "PROACTIVE_DEFAULT_MAX_DAILY_BANTER",
        "PROACTIVE_REJECTION_COOLDOWN_SECONDS",
        "PROACTIVE_GENERATION_FAILURE_COOLDOWN_SECONDS",
        "PROACTIVE_UTILITY_KEYWORDS_REGEX",
        "PROACTIVE_STAGE1_SYSTEMONE_ENABLED",
        "PROACTIVE_STAGE1_SYSTEMONE_URL",
        "PROACTIVE_STAGE1_SYSTEMONE_API_KEY",
        "PROACTIVE_STAGE1_SYSTEMONE_MODEL",
        "PROACTIVE_STAGE1_SYSTEMONE_TIMEOUT",
        "PROACTIVE_STAGE1_SYSTEMONE_THRESHOLD",
        "PROACTIVE_STAGE1_CONTEXT_WINDOW",
        "PROACTIVE_STAGE1_MAX_TEXT_LENGTH",
        "PROACTIVE_STREAM_MAX_AGE_SECONDS",
        "EMBEDDING_MODEL",
        "EMBEDDING_API_BASE",
        "EMBEDDING_API_KEY",
        "EMBEDDING_QUERY_INSTRUCTION",
        "RERANK_ENABLED",
        "RERANK_MODEL",
        "RERANK_API_BASE",
        "RERANK_API_KEY",
        "WEB_SEARCH_ENABLED",
        "WEB_SEARCH_PROVIDER",
        "TAVILY_API_KEY",
        "WEB_SEARCH_MAX_RESULTS",
        "WEB_SEARCH_TIMEOUT",
        "WEB_SEARCH_CONTENT_MAX_LENGTH",
        "CHUNKER_RECENT_DAYS",
        "VISION_MAX_DIMENSION",
        "VISION_JPEG_QUALITY",
        "VISION_TIMEOUT",
        "TTS_TIMEOUT",
        "TTS_DEFAULT_AUTO_MAX_CHARS",
        "TTS_DEFAULT_EXPLICIT_MAX_CHARS",
    }
)


def find_deprecated_env_vars(
    env: Mapping[str, str] | None = None,
    env_file: str | Path | None = ".env",
) -> list[str]:
    """检测当前环境与 .env 中是否仍残留已迁出的旧运行期环境变量名（仅返回键名，不读取敏感值）。"""
    found: set[str] = set()
    source_env = os.environ if env is None else env
    for key, val in source_env.items():
        if key in DEPRECATED_RUNTIME_ENV_KEYS and str(val).strip():
            found.add(key)
    if env_file is not None:
        path = Path(env_file)
        if path.is_file():
            for key, val in dotenv_values(path).items():
                if key in DEPRECATED_RUNTIME_ENV_KEYS and val is not None and str(val).strip():
                    found.add(key)
    return sorted(found)


class Settings(BaseSettings):
    """启动前置基础设施配置（仅包含服务启动建连与鉴权所需项，业务运行期参数由全局配置中心管理）。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Telegram 启动配置
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_BOT_TOKENS: list[str] | str = []
    SUPER_ADMIN_IDS: list[int] | str = []
    # 可选初始界面语言种子（zh-CN / en；仅在全局配置中心未显式覆盖 default_language 时生效）
    DEFAULT_LANGUAGE: str | None = None
    # 单个 Bot 轮询并发处理的 Update 上限，防止启动恢复积压时瞬时创建过量并发任务（<= 0 表示不限制）
    POLLING_TASKS_CONCURRENCY_LIMIT: int | None = 200

    # PostgreSQL 数据库配置
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = "postgres"
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "chimey"

    @property
    def DATABASE_URL(self) -> str:
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    # Redis 配置
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_PASSWORD: str | None = None
    # 每个 Redis 连接池的最大连接数（运行期共 2 个独立池，共享池含 2 个常驻 xreadgroup 消费者，下限设为 10）
    REDIS_MAX_CONNECTIONS: int = Field(default=50, ge=10)
    REDIS_POOL_TIMEOUT: float = Field(default=20.0, gt=0, allow_inf_nan=False)
    REDIS_STREAM_KEY: str = "tg:stream:messages"

    @property
    def REDIS_URL(self) -> str:
        auth = f":{self.REDIS_PASSWORD}@" if self.REDIS_PASSWORD else ""
        return f"redis://{auth}{self.REDIS_HOST}:{self.REDIS_PORT}/0"

    # 数据库敏感凭据（LLM/TTS 供应商、全局配置外部密钥）的 Fernet 对称加密主密钥
    # 生成：python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    LLM_CONFIG_ENCRYPTION_KEY: str | None = None

    # 向量列固定维度（pgvector HNSW 要求固定维度且 <= 2000，仅首次建库时决定，默认 1024）
    EMBEDDING_DIMENSIONS: int = Field(default=1024, ge=1, le=2000)

    # Telethon Userbot 可选配置 (MTProto 旁路全量监听，启动时建连并可能触发交互登录)
    TELETHON_ENABLED: bool = False
    TELETHON_API_ID: int | None = None
    TELETHON_API_HASH: str | None = None
    TELETHON_SESSION: str = "chimey_userbot"
    TELETHON_PHONE: str | None = None

    # MCP Server 可选配置 (供外部 Agent 通过无状态 Streamable HTTP 只读查询群聊记录)
    MCP_ENABLED: bool = False
    MCP_HOST: str = "0.0.0.0"
    MCP_PORT: int = Field(default=8000, ge=1, le=65535)
    MCP_PATH: str = "/mcp"
    MCP_AUTH_TOKEN: str | None = None
    MCP_ALLOWED_CHAT_IDS: list[int] | str = []
    # MCP OAuth 2.1 单人 Telegram 一次性验证码鉴权（PostgreSQL 持久化，开启后可选兼容静态 MCP_AUTH_TOKEN）
    MCP_OAUTH_ENABLED: bool = False
    MCP_PUBLIC_URL: str | None = None
    MCP_OAUTH_TELEGRAM_USER_ID: int | None = None
    MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS: int = Field(default=3600, ge=60, le=86400)
    MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS: int = Field(default=2592000, ge=300, le=31536000)

    def get_mcp_allowed_chat_ids(self) -> frozenset[int] | None:
        """返回允许 MCP 访问的群组 ID 白名单集合；未配置时返回 None 表示不限制。"""
        if not self.MCP_ALLOWED_CHAT_IDS:
            return None
        if isinstance(self.MCP_ALLOWED_CHAT_IDS, list):
            return frozenset(self.MCP_ALLOWED_CHAT_IDS)
        return None

    def get_bot_tokens(self) -> list[str]:
        """合并并去重 TELEGRAM_BOT_TOKEN 与 TELEGRAM_BOT_TOKENS 中的所有有效 Token"""
        tokens: list[str] = []
        if self.TELEGRAM_BOT_TOKEN and self.TELEGRAM_BOT_TOKEN.strip():
            tokens.append(self.TELEGRAM_BOT_TOKEN.strip())
        if isinstance(self.TELEGRAM_BOT_TOKENS, list):
            for t in self.TELEGRAM_BOT_TOKENS:
                clean_t = str(t).strip()
                if clean_t and clean_t not in tokens:
                    tokens.append(clean_t)
        return tokens

    @field_validator("TELEGRAM_BOT_TOKENS", mode="before")
    @classmethod
    def parse_bot_tokens(cls, v: Any) -> list[str]:
        if not v:
            return []
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            if v.startswith("[") and v.endswith("]"):
                try:
                    return [str(x).strip() for x in json.loads(v) if str(x).strip()]
                except Exception:
                    pass
            return [x.strip() for x in v.split(",") if x.strip()]
        if isinstance(v, (list, set, tuple)):
            return [str(x).strip() for x in v if str(x).strip()]
        return []

    @field_validator("SUPER_ADMIN_IDS", "MCP_ALLOWED_CHAT_IDS", mode="before")
    @classmethod
    def parse_int_id_list(cls, v: Any) -> list[int]:
        if isinstance(v, bool):
            raise ValueError("Expected integer ID or list of integer IDs, not bool")
        if v is None or v == "":
            return []
        if isinstance(v, int):
            return [v]
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            if v.startswith("[") and v.endswith("]"):
                parsed = json.loads(v)
                if not isinstance(parsed, list):
                    raise ValueError("JSON value must be a list of integers")
                return [cls._coerce_strict_int(x) for x in parsed]
            tokens = [x.strip() for x in v.split(",") if x.strip()]
            if not tokens:
                raise ValueError("Invalid empty separator-only ID list")
            return [cls._coerce_strict_int(x) for x in tokens]
        if isinstance(v, (list, set, tuple)):
            return [cls._coerce_strict_int(x) for x in v]
        raise ValueError("Unsupported ID list format")

    @staticmethod
    def _coerce_strict_int(val: Any) -> int:
        if isinstance(val, bool):
            raise ValueError("Boolean is not a valid integer ID")
        return int(val)

    @field_validator(
        "DEFAULT_LANGUAGE",
        "REDIS_PASSWORD",
        "TELETHON_API_ID",
        "TELETHON_API_HASH",
        "TELETHON_PHONE",
        "LLM_CONFIG_ENCRYPTION_KEY",
        "MCP_AUTH_TOKEN",
        "MCP_PUBLIC_URL",
        "MCP_OAUTH_TELEGRAM_USER_ID",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str) and not v.strip():
            return None
        return v.strip() if isinstance(v, str) else v

    @field_validator(
        "POSTGRES_PORT",
        "REDIS_PORT",
        "REDIS_MAX_CONNECTIONS",
        "REDIS_POOL_TIMEOUT",
        "EMBEDDING_DIMENSIONS",
        "MCP_PORT",
        "MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS",
        "MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS",
        mode="before",
    )
    @classmethod
    def empty_str_to_default_numeric(cls, v: Any, info: Any) -> Any:
        if v is None or (isinstance(v, str) and not v.strip()):
            defaults: dict[str, int | float] = {
                "POSTGRES_PORT": 5432,
                "REDIS_PORT": 6379,
                "REDIS_MAX_CONNECTIONS": 50,
                "REDIS_POOL_TIMEOUT": 20.0,
                "EMBEDDING_DIMENSIONS": 1024,
                "MCP_PORT": 8000,
                "MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS": 3600,
                "MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS": 2592000,
            }
            return defaults.get(info.field_name, v)
        return v

    @field_validator("MCP_HOST", mode="before")
    @classmethod
    def normalize_mcp_host(cls, v: Any) -> str:
        if v is None or (isinstance(v, str) and not v.strip()):
            return "0.0.0.0"
        return str(v).strip()

    @field_validator("MCP_PATH", mode="before")
    @classmethod
    def normalize_mcp_path(cls, v: Any) -> str:
        if v is None or (isinstance(v, str) and not v.strip()):
            return "/mcp"
        path = str(v).strip()
        if not path.startswith("/"):
            path = f"/{path}"
        return path.rstrip("/") or "/"

    @field_validator("REDIS_STREAM_KEY", mode="before")
    @classmethod
    def normalize_redis_stream_key(cls, v: Any) -> str:
        if v is None or (isinstance(v, str) and not v.strip()):
            return "tg:stream:messages"
        return str(v).strip()

    @field_validator("POLLING_TASKS_CONCURRENCY_LIMIT", mode="before")
    @classmethod
    def preprocess_polling_concurrency_limit(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("POLLING_TASKS_CONCURRENCY_LIMIT must be an integer or None")
        if isinstance(v, str) and not v.strip():
            return 200
        return v

    @field_validator("POLLING_TASKS_CONCURRENCY_LIMIT", mode="after")
    @classmethod
    def normalize_polling_concurrency_limit(cls, v: int | None) -> int | None:
        if v is None or v <= 0:
            return None
        return v


settings = Settings()
