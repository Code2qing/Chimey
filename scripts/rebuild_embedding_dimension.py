"""安全重建 dialogue_chunks.embedding 向量列维度与 HNSW 索引的运维脚本。

用法示例：
    # 预演检查当前维度与受影响分块数（不修改数据库）
    uv run python scripts/rebuild_embedding_dimension.py --dimensions 1536 --dry-run

    # 正式切换至 1536 维（会清空现有向量并重建 HNSW 索引，随后由后台 EmbeddingWorker 自动回填）
    uv run python scripts/rebuild_embedding_dimension.py --dimensions 1536 --yes
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text

from src.config import settings
from src.db.session import close_db_engine, engine, probe_db_embedding_dimensions

MIN_DIM = 1
MAX_DIM = 2000


async def rebuild_embedding_dimension(
    target_dim: int,
    *,
    dry_run: bool = False,
    assume_yes: bool = False,
) -> None:
    if not (MIN_DIM <= target_dim <= MAX_DIM):
        raise SystemExit(f"❌ 维度超出 pgvector HNSW 允许范围 ({MIN_DIM} ~ {MAX_DIM})：{target_dim}")

    current_dim = await probe_db_embedding_dimensions()
    async with engine.connect() as conn:
        total_chunks = int((await conn.execute(text("SELECT COUNT(*) FROM dialogue_chunks"))).scalar() or 0)
        embedded_chunks = int(
            (await conn.execute(text("SELECT COUNT(*) FROM dialogue_chunks WHERE embedding IS NOT NULL"))).scalar()
            or 0
        )

    print("========================================================")
    print(f"  当前数据库向量列维度 : {current_dim}")
    print(f"  目标向量列维度       : {target_dim}")
    print(f"  分块总数 / 已有向量  : {total_chunks} / {embedded_chunks}")
    print("========================================================")

    if current_dim == target_dim:
        print("✅ 当前数据库向量列维度已等于目标维度，无需重建。")
        return

    if dry_run:
        print("🔍 [Dry-Run] 仅预演检查，未执行任何数据库变更。")
        return

    if not assume_yes:
        answer = input(
            f"⚠️ 将清空 {embedded_chunks} 条已有向量并把 dialogue_chunks.embedding 重建为 vector({target_dim})，确认继续？[y/N] "
        ).strip().lower()
        if answer not in ("y", "yes"):
            print("已取消操作。")
            return

    async with engine.begin() as conn:
        await conn.execute(text("DROP INDEX IF EXISTS idx_chunks_embedding;"))
        await conn.execute(text("UPDATE dialogue_chunks SET embedding = NULL WHERE embedding IS NOT NULL;"))
        await conn.execute(
            text(f"ALTER TABLE dialogue_chunks ALTER COLUMN embedding TYPE vector({target_dim});")
        )
        await conn.execute(
            text(
                "CREATE INDEX idx_chunks_embedding ON dialogue_chunks "
                "USING hnsw (embedding vector_cosine_ops) "
                "WITH (m = 16, ef_construction = 64);"
            )
        )

    print(f"✅ 已完成维度切换 -> vector({target_dim}) 并重建 HNSW 索引！")
    print(
        f"💡 下一步：请同步更新 .env 中的 EMBEDDING_DIMENSIONS={target_dim}，"
        "并重启 Chimey 主服务以重新探测新维度；开启 Embedding 开关后后台将自动按新维度回填。"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="重建 PostgreSQL dialogue_chunks.embedding 向量列维度与 HNSW 索引"
    )
    parser.add_argument(
        "--dimensions",
        type=int,
        default=settings.EMBEDDING_DIMENSIONS,
        help=f"目标向量维度（1 ~ 2000，默认读取 .env 中的 EMBEDDING_DIMENSIONS={settings.EMBEDDING_DIMENSIONS}）",
    )
    parser.add_argument("--dry-run", action="store_true", help="仅检查当前状态，不执行变更")
    parser.add_argument("--yes", action="store_true", help="跳过交互确认直接执行")
    args = parser.parse_args()

    async def _run() -> None:
        try:
            await rebuild_embedding_dimension(
                args.dimensions, dry_run=args.dry_run, assume_yes=args.yes
            )
        finally:
            await close_db_engine()

    asyncio.run(_run())


if __name__ == "__main__":
    main()
