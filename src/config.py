import os
from typing import Any

import litellm
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Telegram 配置
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_BOT_TOKENS: list[str] | str = []
    SUPER_ADMIN_IDS: list[int] | str = []
    # 非激活群组友好提示中展示的管理员联系方式（用户名，可带或不带 @；留空则只显示通用提示）
    INACTIVE_PROMPT_ADMIN_USERNAME: str | None = None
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
    # Redis Stream 按时间裁剪 (XADD MINID)，保留最近 N 天的消息
    REDIS_STREAM_RETENTION_DAYS: int = 3
    # IngestionWorker 主循环定期重捞 pending 的间隔 (秒)
    STREAM_PENDING_SWEEP_SECONDS: float = 60.0

    @property
    def REDIS_URL(self) -> str:
        auth = f":{self.REDIS_PASSWORD}@" if self.REDIS_PASSWORD else ""
        return f"redis://{auth}{self.REDIS_HOST}:{self.REDIS_PORT}/0"

    # LLM Agent 执行循环上限
    LLM_MAX_ITERATIONS: int = 3

    # 主动交互雷达与频控全局默认配置 (代码中具备稳健默认值，支持环境变量覆盖)
    PROACTIVE_VELOCITY_WINDOW_SECONDS: int = 120
    PROACTIVE_VELOCITY_MSG_THRESHOLD: int = 8
    PROACTIVE_VELOCITY_USER_THRESHOLD: int = 3
    PROACTIVE_UTILITY_DELAY_SECONDS: float = 60.0
    PROACTIVE_BANTER_DELAY_SECONDS: float = 10.0
    PROACTIVE_DEFAULT_MIN_MESSAGE_GAP: int = 20
    PROACTIVE_DEFAULT_MAX_DAILY_BANTER: int = 3
    PROACTIVE_REJECTION_COOLDOWN_SECONDS: int = (
        300  # 意图决策被拒绝或保持沉默后的短时退避冷静期 (秒)，防止热聊时频繁调用 LLM 空转
    )
    PROACTIVE_GENERATION_FAILURE_COOLDOWN_SECONDS: int = (
        300  # 主 LLM 生成异常后的退避冷静期 (秒)，防止上游故障期间每次触发都空烧打分+生成调用
    )

    # 主动交互意图判定正则覆盖（合并实用求助与群记忆寻踪，留空则采用系统内置正则）
    PROACTIVE_UTILITY_KEYWORDS_REGEX: str | None = None

    # 主动交互 Stage 1 外部 System-One 语义判定（兼容 Vega / TypeSafe Jev /v1/systemone，可选）
    PROACTIVE_STAGE1_SYSTEMONE_ENABLED: bool = False
    PROACTIVE_STAGE1_SYSTEMONE_URL: str | None = None
    PROACTIVE_STAGE1_SYSTEMONE_API_KEY: str | None = None
    PROACTIVE_STAGE1_SYSTEMONE_MODEL: str = "vega-stage1"
    PROACTIVE_STAGE1_SYSTEMONE_TIMEOUT: float = 5
    PROACTIVE_STAGE1_SYSTEMONE_THRESHOLD: float = 0.6
    PROACTIVE_STAGE1_CONTEXT_WINDOW: int = 4
    PROACTIVE_STAGE1_MAX_TEXT_LENGTH: int = 100
    PROACTIVE_STREAM_MAX_AGE_SECONDS: float = 120.0

    # Embedding 向量模型配置 (标准 OpenAI 协议)
    EMBEDDING_MODEL: str = "openai/Qwen/Qwen3-Embedding-0.6B"
    EMBEDDING_API_BASE: str = "https://api.siliconflow.cn/v1"
    EMBEDDING_API_KEY: str = ""
    EMBEDDING_DIMENSIONS: int = 1024
    # 检索侧 Query 指令前缀 (Qwen3-Embedding 推荐添加以避免 1%~5% 检索性能损失；更换为无需 Instruct 的模型时可置空)
    EMBEDDING_QUERY_INSTRUCTION: str = (
        "Instruct: 给定用户查询，检索出与之最相关的历史群聊记录或对话分块。\nQuery: "
    )

    # Rerank 精排模型配置 (标准兼容协议，默认关闭，开箱即用无额外依赖)
    RERANK_ENABLED: bool = False
    RERANK_MODEL: str = "siliconflow/BAAI/bge-reranker-v2-m3"
    RERANK_API_BASE: str = "https://api.siliconflow.cn/v1"
    RERANK_API_KEY: str = ""

    # Telethon Userbot 可选配置 (MTProto 旁路全量监听)
    TELETHON_ENABLED: bool = False
    TELETHON_API_ID: int | None = None
    TELETHON_API_HASH: str | None = None
    TELETHON_SESSION: str = "memoflow_userbot"
    TELETHON_PHONE: str | None = None

    # 外部网络搜索配置 (Web Search)
    WEB_SEARCH_ENABLED: bool = False
    WEB_SEARCH_PROVIDER: str = "auto"  # 支持 "auto", "tavily", "duckduckgo" 及自定义注册扩展
    TAVILY_API_KEY: str | None = None
    WEB_SEARCH_MAX_RESULTS: int = 5
    WEB_SEARCH_TIMEOUT: float = 8.0
    WEB_SEARCH_CONTENT_MAX_LENGTH: int = 500

    # 视觉图片压缩与调用超时配置 (Vision Multimodal)
    VISION_MAX_DIMENSION: int = 1280  # 图片长边缩放上限 (px)
    VISION_JPEG_QUALITY: int = 85  # JPEG 压缩质量
    VISION_TIMEOUT: float = 30.0  # 视觉模型单次调用超时上限 (秒)

    # 语音生成 (TTS) 运行默认参数（供应商/音色/开关均由数据库与超管面板动态管理）
    TTS_TIMEOUT: float = 25.0  # 单次语音合成 HTTP 超时上限 (秒)
    TTS_DEFAULT_AUTO_MAX_CHARS: int = 80  # 短文本自动语音默认阈值 (字，0 表示关闭自动触发)
    TTS_DEFAULT_EXPLICIT_MAX_CHARS: int = 300  # 用户主动请求语音默认上限 (字)

    # 会话切片分块配置 (Chunker Worker)
    # 可选仅切片处理最近 N 天内的消息；留空或 None 表示切片所有历史未分块消息
    CHUNKER_RECENT_DAYS: int | None = None

    # 按群 LLM 配置中 API Key 的 Fernet 对称加密密钥 (urlsafe base64 32 字节)
    # 留空则无法保存按群 API Key；生成方式：
    # python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    LLM_CONFIG_ENCRYPTION_KEY: str | None = None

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

    @field_validator(
        "TELEGRAM_BOT_TOKENS",
        mode="before",
    )
    @classmethod
    def parse_bot_tokens(cls, v: Any) -> list[str]:
        if not v:
            return []
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            import json

            if v.startswith("[") and v.endswith("]"):
                try:
                    return [str(x).strip() for x in json.loads(v) if str(x).strip()]
                except Exception:
                    pass
            return [x.strip() for x in v.split(",") if x.strip()]
        if isinstance(v, (list, set, tuple)):
            return [str(x).strip() for x in v if str(x).strip()]
        return []

    @field_validator(
        "SUPER_ADMIN_IDS",
        mode="before",
    )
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
            import json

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
        "EMBEDDING_QUERY_INSTRUCTION",
        mode="before",
    )
    @classmethod
    def parse_query_instruction(cls, v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, str):
            # 支持将环境变量中的字面量 \n 还原为真实换行符，并保留结尾空格
            return v.replace("\\n", "\n")
        return str(v)

    @field_validator(
        "REDIS_PASSWORD",
        "TELETHON_API_ID",
        "TELETHON_API_HASH",
        "TELETHON_PHONE",
        "TAVILY_API_KEY",
        "CHUNKER_RECENT_DAYS",
        "PROACTIVE_UTILITY_KEYWORDS_REGEX",
        "PROACTIVE_STAGE1_SYSTEMONE_URL",
        "PROACTIVE_STAGE1_SYSTEMONE_API_KEY",
        "LLM_CONFIG_ENCRYPTION_KEY",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v: Any) -> Any:
        if v == "" or v is None:
            return None
        return v

    @field_validator(
        "LLM_MAX_ITERATIONS",
        "POSTGRES_PORT",
        "REDIS_PORT",
        "REDIS_MAX_CONNECTIONS",
        "REDIS_POOL_TIMEOUT",
        "EMBEDDING_DIMENSIONS",
        "WEB_SEARCH_MAX_RESULTS",
        mode="before",
    )
    @classmethod
    def empty_str_to_default_numeric(cls, v: Any, info: Any) -> Any:
        if v is None or (isinstance(v, str) and not v.strip()):
            defaults: dict[str, int | float] = {
                "LLM_MAX_ITERATIONS": 3,
                "POSTGRES_PORT": 5432,
                "REDIS_PORT": 6379,
                "REDIS_MAX_CONNECTIONS": 50,
                "REDIS_POOL_TIMEOUT": 20.0,
                "EMBEDDING_DIMENSIONS": 1024,
                "WEB_SEARCH_MAX_RESULTS": 5,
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
