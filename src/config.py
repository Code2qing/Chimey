import json
import os
from typing import Any

import litellm
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """启动前置基础设施配置（仅包含服务启动建连与鉴权所需项，业务运行期参数由全局配置中心管理）。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Telegram 启动配置
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_BOT_TOKENS: list[str] | str = []
    SUPER_ADMIN_IDS: list[int] | str = []
    # 单个 Bot 轮询并发处理的 Update 上限，防止启动恢复积压时瞬时创建过量并发任务（<= 0 表示不限制）
    POLLING_TASKS_CONCURRENCY_LIMIT: int | None = 200

    # PostgreSQL 数据库配置
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = "postgres"
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "memoflow"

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

    # 数据库敏感凭据（LLM/TTS 供应商、Bot Token、全局配置外部密钥）的 Fernet 对称加密主密钥
    # 生成：python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    LLM_CONFIG_ENCRYPTION_KEY: str | None = None

    # Telethon Userbot 可选配置 (MTProto 旁路全量监听，启动时建连并可能触发交互登录)
    TELETHON_ENABLED: bool = False
    TELETHON_API_ID: int | None = None
    TELETHON_API_HASH: str | None = None
    TELETHON_SESSION: str = "memoflow_userbot"
    TELETHON_PHONE: str | None = None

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

    @field_validator("SUPER_ADMIN_IDS", mode="before")
    @classmethod
    def parse_super_admin_ids(cls, v: Any) -> list[int]:
        if v is None or v == "":
            return []
        if isinstance(v, int):
            return [v]
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            if v.startswith("[") and v.endswith("]"):
                try:
                    parsed = json.loads(v)
                    return [int(x) for x in parsed]
                except Exception:
                    pass
            return [int(x.strip()) for x in v.split(",") if x.strip()]
        if isinstance(v, (list, set, tuple)):
            return [int(x) for x in v]
        return []

    @field_validator(
        "REDIS_PASSWORD",
        "TELETHON_API_ID",
        "TELETHON_API_HASH",
        "TELETHON_PHONE",
        "LLM_CONFIG_ENCRYPTION_KEY",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v: Any) -> Any:
        if v == "" or v is None:
            return None
        return v

    @field_validator(
        "POSTGRES_PORT",
        "REDIS_PORT",
        "REDIS_MAX_CONNECTIONS",
        "REDIS_POOL_TIMEOUT",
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
            }
            return defaults.get(info.field_name, v)
        return v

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

# 显式禁用 LiteLLM 的 aiohttp transport 实验性包装层，回退至原生稳健的 httpx 传输层
# 彻底消除高频向量切片与并发调用时产生的 "asyncio: Unclosed client session / Unclosed connector" 错误
litellm.disable_aiohttp_transport = True
os.environ["DISABLE_AIOHTTP_TRANSPORT"] = "True"

# 自动剔除目标模型不支持的非兼容参数（如推理模型不支持的 temperature/top_p/max_tokens 等），
# 避免不同厂商或思考模型因参数严格校验引发 UnsupportedParamsError
litellm.drop_params = True
os.environ["LITELLM_DROP_PARAMS"] = "True"
