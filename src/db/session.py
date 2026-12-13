from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.config import settings
from src.db.models import Base

type SessionFactory = async_sessionmaker[AsyncSession]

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
