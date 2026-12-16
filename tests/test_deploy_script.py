"""一键部署脚本 deploy.sh 及 scripts/deploy/* 模块的自动化回归测试。"""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.fernet import Fernet

from scripts.deploy import preflight_check
from src.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SCRIPT = PROJECT_ROOT / "deploy.sh"
MOD_DIR = PROJECT_ROOT / "scripts" / "deploy"


def _run_bash(snippet: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """使用系统默认 /bin/bash（覆盖 macOS Bash 3.2 兼容性）执行测试片段。"""
    return subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", snippet],
        cwd=str(cwd or PROJECT_ROOT),
        text=True,
        capture_output=True,
        check=False,
    )


def test_deploy_help_and_executable() -> None:
    assert DEPLOY_SCRIPT.is_file()
    mode = DEPLOY_SCRIPT.stat().st_mode
    assert mode & stat.S_IXUSR

    proc = subprocess.run(
        [str(DEPLOY_SCRIPT), "--help"],
        cwd=str(PROJECT_ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0
    for keyword in ("deploy", "status", "logs", "restart", "stop", "update", "--mode", "--reconfigure"):
        assert keyword in proc.stdout


def test_env_generators_produce_valid_fernet_and_url_safe_password() -> None:
    proc = _run_bash(
        f"""
        source "{MOD_DIR}/ui.sh"
        source "{MOD_DIR}/env_file.sh"
        source "{MOD_DIR}/validators.sh"
        key="$(env_generate_fernet_key)"
        pwd="$(env_generate_pg_password)"
        validate_fernet_key "$key"
        check_url_safe_password_warn "PG" "$pwd"
        printf '%s\\n%s\\n' "$key" "$pwd"
        """
    )
    assert proc.returncode == 0, proc.stderr
    key, pwd = proc.stdout.strip().splitlines()
    # 验证与后端 cryptography.fernet.Fernet 100% 兼容
    token = Fernet(key.encode()).encrypt(b"chimey-test")
    assert Fernet(key.encode()).decrypt(token) == b"chimey-test"
    assert len(pwd) == 24
    assert pwd.isalnum()


def test_env_write_backup_and_settings_roundtrip(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    proc = _run_bash(
        f"""
        source "{MOD_DIR}/ui.sh"
        source "{MOD_DIR}/env_file.sh"
        CFG_BOT_TOKENS="111111111:AAAAAAAAAAAAAAAAAAAAAAAAAA1,222222222:BBBBBBBBBBBBBBBBBBBBBBBBBB2"
        CFG_SUPER_ADMIN_IDS="10001,20002"
        CFG_ENCRYPTION_KEY="$(env_generate_fernet_key)"
        CFG_POSTGRES_USER="chimey_u"
        CFG_POSTGRES_PASSWORD="$(env_generate_pg_password)"
        CFG_POSTGRES_HOST="127.0.0.1"
        CFG_POSTGRES_PORT="5433"
        CFG_POSTGRES_DB="chimey_prod"
        CFG_EMBEDDING_DIMENSIONS="1536"
        CFG_REDIS_HOST="127.0.0.1"
        CFG_REDIS_PORT="6380"
        CFG_REDIS_PASSWORD="redisSafePassword123"
        CFG_TELETHON_ENABLED="false"
        CFG_TELETHON_SESSION="chimey_userbot"
        env_write_file "{env_path}"
        env_backup_file "{env_path}"
        merged="$(env_read_merged_bot_tokens "{env_path}")"
        printf 'MERGED=%s\\n' "$merged"
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert (
        "MERGED=111111111:AAAAAAAAAAAAAAAAAAAAAAAAAA1,222222222:BBBBBBBBBBBBBBBBBBBBBBBBBB2"
        in proc.stdout
    )

    # 校验文件权限为 600 且生成了备份
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    backups = list(tmp_path.glob(".env.bak.*"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600

    # 校验后端 pydantic Settings 完整解析无误
    parsed = Settings(_env_file=env_path)
    assert parsed.get_bot_tokens() == [
        "111111111:AAAAAAAAAAAAAAAAAAAAAAAAAA1",
        "222222222:BBBBBBBBBBBBBBBBBBBBBBBBBB2",
    ]
    assert parsed.SUPER_ADMIN_IDS == [10001, 20002]
    assert parsed.EMBEDDING_DIMENSIONS == 1536
    assert parsed.POSTGRES_PORT == 5433
    assert parsed.REDIS_PORT == 6380
    assert parsed.LLM_CONFIG_ENCRYPTION_KEY is not None
    Fernet(parsed.LLM_CONFIG_ENCRYPTION_KEY.encode())


def test_validators_reject_invalid_and_accept_valid_inputs() -> None:
    proc = _run_bash(
        f"""
        source "{MOD_DIR}/ui.sh"
        source "{MOD_DIR}/validators.sh"

        validate_bot_tokens_csv "1234567890:ABCdefGHIjklMNOpqrSTUvwxYZ" && exit 10
        validate_bot_tokens_csv "not-a-token" && exit 11
        validate_bot_tokens_csv "123456789:ValidTokenValue_1234567890, 123456789:ValidTokenValue_1234567890"
        [[ "$REPLY" == "123456789:ValidTokenValue_1234567890" ]]

        validate_super_admin_ids "abc" && exit 12
        validate_super_admin_ids "12345, 67890, 12345"
        [[ "$REPLY" == "12345,67890" ]]

        validate_embedding_dimensions "0" && exit 13
        validate_embedding_dimensions "2001" && exit 14
        validate_embedding_dimensions "1024"

        validate_port "70000" && exit 15
        validate_port "5432"

        check_url_safe_password_warn "PG" "bad@pass" && exit 16
        check_url_safe_password_warn "PG" "GoodPass123"
        """
    )
    assert proc.returncode == 0, proc.stderr


def test_state_save_and_resolve_mode(tmp_path: Path) -> None:
    proc = _run_bash(
        f"""
        PROJECT_DIR="{tmp_path}"
        source "{MOD_DIR}/ui.sh"
        source "{MOD_DIR}/state.sh"
        state_save "local" "background"
        printf 'MODE=%s\\nRUNNER=%s\\n' "$(state_resolve_mode "")" "$(state_resolve_local_runner)"
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert "MODE=local" in proc.stdout
    assert "RUNNER=background" in proc.stdout


@pytest.mark.asyncio
async def test_preflight_check_reports_missing_extensions_and_preload() -> None:
    fake_conn = AsyncMock()
    fake_conn.fetchval = AsyncMock(side_effect=["180001", "pg_stat_statements"])
    fake_conn.fetch = AsyncMock(return_value=[{"name": "vector"}, {"name": "btree_gin"}])
    fake_conn.close = AsyncMock()

    cfg = Settings(_env_file=None)
    with patch("scripts.deploy.preflight_check.asyncpg.connect", AsyncMock(return_value=fake_conn)):
        issues = await preflight_check._check_postgres(cfg)

    assert any("shared_preload_libraries" in item for item in issues)
    assert any("pg_textsearch" in item and "pg_bigm" in item for item in issues)


@pytest.mark.asyncio
async def test_preflight_check_passes_when_pg_and_redis_ready() -> None:
    fake_conn = AsyncMock()
    fake_conn.fetchval = AsyncMock(side_effect=["180001", "pg_textsearch"])
    fake_conn.fetch = AsyncMock(
        return_value=[{"name": ext} for ext in preflight_check.REQUIRED_EXTENSIONS]
    )
    fake_conn.close = AsyncMock()

    fake_redis = AsyncMock()
    fake_redis.ping = AsyncMock(return_value=True)
    fake_redis.aclose = AsyncMock()

    cfg = Settings(_env_file=None)
    with (
        patch("scripts.deploy.preflight_check.asyncpg.connect", AsyncMock(return_value=fake_conn)),
        patch("scripts.deploy.preflight_check.Redis", return_value=fake_redis),
    ):
        pg_issues = await preflight_check._check_postgres(cfg)
        redis_issues = await preflight_check._check_redis(cfg)

    assert pg_issues == []
    assert redis_issues == []
