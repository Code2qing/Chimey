"""本地 uv 部署模式的软性基础设施预检脚本（检查 PostgreSQL 扩展、预加载与 Redis 连通性，支持中英双语）。"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import asyncpg  # noqa: E402
from redis.asyncio import Redis  # noqa: E402

from src.config import Settings  # noqa: E402

REQUIRED_EXTENSIONS: tuple[str, ...] = ("vector", "btree_gin", "pg_textsearch", "pg_bigm")
PRELOAD_EXTENSION = "pg_textsearch"
CONNECT_TIMEOUT_SECONDS = 5.0


def _is_zh() -> bool:
    raw = (
        os.environ.get("CHIMEY_LANG")
        or os.environ.get("LC_ALL")
        or os.environ.get("LC_MESSAGES")
        or os.environ.get("LANG")
        or ""
    ).strip().lower()
    return raw.startswith("zh")


def _msg(zh: str, en: str) -> str:
    return zh if _is_zh() else en


def _print_pg_remediation(missing_exts: list[str], preload_missing: bool) -> None:
    """输出可复制执行的 PostgreSQL 修复指引。"""
    if preload_missing:
        print(
            _msg(
                "  -> 修复提示：请在 postgresql.conf 中配置 shared_preload_libraries = 'pg_textsearch' 并重启 PostgreSQL。",
                "  -> Fix: set shared_preload_libraries = 'pg_textsearch' in postgresql.conf and restart PostgreSQL.",
            )
        )
    if missing_exts:
        sql = "; ".join(f"CREATE EXTENSION IF NOT EXISTS {ext}" for ext in missing_exts)
        print(
            _msg(
                f"  -> 若系统已编译扩展但尚未启用，可在目标库执行：{sql};",
                f"  -> If extensions are installed but not enabled yet, run: {sql};",
            )
        )
        print(
            _msg(
                "  -> 若目标实例不支持安装上述扩展，建议改用 Docker Compose 模式（内置 PG18 扩展镜像）。",
                "  -> If your managed PG instance does not support these extensions, use Docker Compose mode (bundled PG18 image).",
            )
        )


async def _check_postgres(cfg: Settings) -> list[str]:
    """校验 PostgreSQL 连通性、主版本、shared_preload_libraries 与必备扩展可用性。"""
    issues: list[str] = []
    conn: asyncpg.Connection | None = None
    try:
        conn = await asyncpg.connect(
            host=cfg.POSTGRES_HOST,
            port=cfg.POSTGRES_PORT,
            user=cfg.POSTGRES_USER,
            password=cfg.POSTGRES_PASSWORD,
            database=cfg.POSTGRES_DB,
            timeout=CONNECT_TIMEOUT_SECONDS,
        )
        version_num = int(await conn.fetchval("SHOW server_version_num"))
        major_version = version_num // 10000
        print(
            _msg(
                f"[OK] PostgreSQL 连接成功 ({cfg.POSTGRES_HOST}:{cfg.POSTGRES_PORT}/{cfg.POSTGRES_DB}, PG {major_version})",
                f"[OK] Connected to PostgreSQL ({cfg.POSTGRES_HOST}:{cfg.POSTGRES_PORT}/{cfg.POSTGRES_DB}, PG {major_version})",
            )
        )
        if major_version < 17:
            issues.append(
                _msg(
                    f"PostgreSQL 版本过低 (当前 {major_version}，要求 17+，推荐 18)",
                    f"PostgreSQL version too old (found {major_version}, requires 17+, recommended 18)",
                )
            )

        preload_raw = str(await conn.fetchval("SHOW shared_preload_libraries") or "")
        preloaded = {item.strip() for item in preload_raw.split(",") if item.strip()}
        preload_missing = PRELOAD_EXTENSION not in preloaded
        if preload_missing:
            issues.append(
                _msg(
                    f"shared_preload_libraries 未包含 {PRELOAD_EXTENSION}（当前: '{preload_raw or '空'}'）",
                    f"shared_preload_libraries does not include {PRELOAD_EXTENSION} (current: '{preload_raw or 'empty'}')",
                )
            )

        rows = await conn.fetch(
            "SELECT name FROM pg_available_extensions WHERE name = ANY($1::text[])",
            list(REQUIRED_EXTENSIONS),
        )
        available = {row["name"] for row in rows}
        missing = [ext for ext in REQUIRED_EXTENSIONS if ext not in available]
        if missing:
            issues.append(
                _msg(
                    f"PostgreSQL 缺少必备扩展: {', '.join(missing)}",
                    f"PostgreSQL is missing required extensions: {', '.join(missing)}",
                )
            )
        else:
            print(
                _msg(
                    f"[OK] PostgreSQL 必备扩展均已安装可用: {', '.join(REQUIRED_EXTENSIONS)}",
                    f"[OK] All required PostgreSQL extensions are available: {', '.join(REQUIRED_EXTENSIONS)}",
                )
            )

        if issues:
            _print_pg_remediation(missing, preload_missing)
    except Exception as exc:
        issues.append(
            _msg(
                f"PostgreSQL 连接失败 ({cfg.POSTGRES_HOST}:{cfg.POSTGRES_PORT}/{cfg.POSTGRES_DB}): {exc}",
                f"PostgreSQL connection failed ({cfg.POSTGRES_HOST}:{cfg.POSTGRES_PORT}/{cfg.POSTGRES_DB}): {exc}",
            )
        )
    finally:
        if conn is not None:
            await conn.close()
    return issues


async def _check_redis(cfg: Settings) -> list[str]:
    """校验 Redis 连通性与鉴权。"""
    client: Redis | None = None
    try:
        client = Redis(
            host=cfg.REDIS_HOST,
            port=cfg.REDIS_PORT,
            password=cfg.REDIS_PASSWORD,
            socket_connect_timeout=CONNECT_TIMEOUT_SECONDS,
            socket_timeout=CONNECT_TIMEOUT_SECONDS,
        )
        pong = await client.ping()
        if not pong:
            return [
                _msg(
                    f"Redis PING 返回异常 ({cfg.REDIS_HOST}:{cfg.REDIS_PORT})",
                    f"Unexpected Redis PING response ({cfg.REDIS_HOST}:{cfg.REDIS_PORT})",
                )
            ]
        print(
            _msg(
                f"[OK] Redis 连接成功 ({cfg.REDIS_HOST}:{cfg.REDIS_PORT})",
                f"[OK] Connected to Redis ({cfg.REDIS_HOST}:{cfg.REDIS_PORT})",
            )
        )
        return []
    except Exception as exc:
        return [
            _msg(
                f"Redis 连接失败 ({cfg.REDIS_HOST}:{cfg.REDIS_PORT}): {exc}",
                f"Redis connection failed ({cfg.REDIS_HOST}:{cfg.REDIS_PORT}): {exc}",
            )
        ]
    finally:
        if client is not None:
            await client.aclose()


async def main() -> int:
    cfg = Settings()
    pg_issues, redis_issues = await asyncio.gather(_check_postgres(cfg), _check_redis(cfg))
    all_issues = pg_issues + redis_issues
    if not all_issues:
        return 0

    print(_msg("\n[WARN] 预检发现以下问题：", "\n[WARN] Preflight check found issues:"))
    for item in all_issues:
        print(f"  - {item}")
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
