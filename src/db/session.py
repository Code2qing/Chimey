import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.config import settings
from src.db.models import Base

type SessionFactory = async_sessionmaker[AsyncSession]

logger = logging.getLogger("chimey.db")

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
)

async_session_factory: SessionFactory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

# 启动时从 PostgreSQL pg_attribute 探测到的真实 dialogue_chunks.embedding 维度（未探测时回退配置值）
_db_embedding_dimensions: int | None = None


def get_db_embedding_dimensions() -> int:
    """获取当前运行期生效的数据库向量列维度（优先返回启动探测到的真实列维度）。"""
    return (
        _db_embedding_dimensions
        if _db_embedding_dimensions is not None
        else settings.EMBEDDING_DIMENSIONS
    )


def set_db_embedding_dimensions(dim: int | None) -> None:
    """更新运行期缓存的数据库向量列维度（供启动探测或测试注入）。"""
    global _db_embedding_dimensions
    _db_embedding_dimensions = dim


async def probe_db_embedding_dimensions(target_engine: AsyncEngine | None = None) -> int:
    """探测 PostgreSQL 中 dialogue_chunks.embedding 的真实固定维度并缓存。"""
    eng = target_engine or engine
    query = text(
        """
        SELECT a.atttypmod
        FROM pg_attribute a
        JOIN pg_class c ON a.attrelid = c.oid
        JOIN pg_namespace n ON c.relnamespace = n.oid
        WHERE c.relname = 'dialogue_chunks'
          AND a.attname = 'embedding'
          AND a.attnum > 0
          AND NOT a.attisdropped
          AND n.nspname = current_schema()
        LIMIT 1
        """
    )
    try:
        async with eng.connect() as conn:
            res = await conn.execute(query)
            typmod = res.scalar()
        if isinstance(typmod, int) and typmod > 0:
            set_db_embedding_dimensions(typmod)
            if typmod != settings.EMBEDDING_DIMENSIONS:
                logger.warning(
                    "检测到数据库 dialogue_chunks.embedding 实际维度为 %d，与 .env 中 "
                    "EMBEDDING_DIMENSIONS=%d 不一致；运行期将以数据库实际维度 %d 为准，"
                    "如需切换请执行 scripts/rebuild_embedding_dimension.py。",
                    typmod,
                    settings.EMBEDDING_DIMENSIONS,
                    typmod,
                )
            return typmod
    except Exception as exc:
        logger.debug("探测数据库向量列维度失败（回退至配置值 %d）: %s", settings.EMBEDDING_DIMENSIONS, exc)
    set_db_embedding_dimensions(settings.EMBEDDING_DIMENSIONS)
    return settings.EMBEDDING_DIMENSIONS


async def init_db() -> None:
    """初始化数据库扩展及数据表（用于本地启动或测试）"""
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector;"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gin;"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_textsearch;"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_bigm;"))
        await conn.run_sync(Base.metadata.create_all)


async def close_db_engine() -> None:
    """优雅释放 PostgreSQL 异步连接池 (async_engine.dispose)"""
    await engine.dispose()
