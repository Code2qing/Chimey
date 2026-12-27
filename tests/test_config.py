"""验证启动基础设施配置自定义校验器与废弃环境变量检测。"""

import pytest
from pydantic import ValidationError

from src.config import Settings, find_deprecated_env_vars


def test_settings_mcp_and_embedding_custom_validators():
    cfg_csv = Settings(
        _env_file=None,
        EMBEDDING_DIMENSIONS="",  # type: ignore[arg-type]
        MCP_ENABLED=True,
        MCP_HOST="",
        MCP_PORT="",  # type: ignore[arg-type]
        MCP_PATH="custom/mcp/",
        MCP_AUTH_TOKEN="  secret-token  ",
        MCP_ALLOWED_CHAT_IDS="-100111,-100222",
        MCP_OAUTH_ENABLED=True,
        MCP_PUBLIC_URL="  https://mcp.example.com  ",
        MCP_OAUTH_TELEGRAM_USER_ID="123456",  # type: ignore[arg-type]
        MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS="",  # type: ignore[arg-type]
        MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS="",  # type: ignore[arg-type]
    )
    assert cfg_csv.EMBEDDING_DIMENSIONS == 1024
    assert cfg_csv.MCP_HOST == "0.0.0.0"
    assert cfg_csv.MCP_PORT == 8000
    assert cfg_csv.MCP_PATH == "/custom/mcp"
    assert cfg_csv.MCP_AUTH_TOKEN == "secret-token"
    assert cfg_csv.get_mcp_allowed_chat_ids() == frozenset({-100111, -100222})
    assert cfg_csv.MCP_PUBLIC_URL == "https://mcp.example.com"
    assert cfg_csv.MCP_OAUTH_TELEGRAM_USER_ID == 123456
    assert cfg_csv.MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS == 3600
    assert cfg_csv.MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS == 2592000

    cfg_json = Settings(
        _env_file=None,
        MCP_ALLOWED_CHAT_IDS="[-100333, -100444]",
        MCP_AUTH_TOKEN="   ",
        MCP_PUBLIC_URL="   ",
        MCP_OAUTH_TELEGRAM_USER_ID=" ",  # type: ignore[arg-type]
    )
    assert cfg_json.MCP_AUTH_TOKEN is None
    assert cfg_json.MCP_PUBLIC_URL is None
    assert cfg_json.MCP_OAUTH_TELEGRAM_USER_ID is None
    assert cfg_json.get_mcp_allowed_chat_ids() == frozenset({-100333, -100444})

    for bad_ids in (", ,", True):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, MCP_ALLOWED_CHAT_IDS=bad_ids)  # type: ignore[arg-type]


def test_settings_redis_pool_polling_and_deprecated_env_vars(monkeypatch, tmp_path):
    for key in ("REDIS_MAX_CONNECTIONS", "REDIS_POOL_TIMEOUT", "POLLING_TASKS_CONCURRENCY_LIMIT"):
        monkeypatch.delenv(key, raising=False)

    empty_cfg = Settings(
        _env_file=None,
        REDIS_MAX_CONNECTIONS="",  # type: ignore[arg-type]
        REDIS_POOL_TIMEOUT="   ",  # type: ignore[arg-type]
        POLLING_TASKS_CONCURRENCY_LIMIT="  ",  # type: ignore[arg-type]
    )
    assert empty_cfg.REDIS_MAX_CONNECTIONS == 50
    assert empty_cfg.REDIS_POOL_TIMEOUT == 20.0
    assert empty_cfg.POLLING_TASKS_CONCURRENCY_LIMIT == 200

    for zero_or_neg in ("0", "-5", 0, None):
        assert (
            Settings(_env_file=None, POLLING_TASKS_CONCURRENCY_LIMIT=zero_or_neg).POLLING_TASKS_CONCURRENCY_LIMIT  # type: ignore[arg-type]
            is None
        )

    for bad_limit in ("abc", "12.9", 12.9, False, True):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, POLLING_TASKS_CONCURRENCY_LIMIT=bad_limit)  # type: ignore[arg-type]

    for bad_max_conn in (0, 9, "9", "abc"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, REDIS_MAX_CONNECTIONS=bad_max_conn)  # type: ignore[arg-type]

    for bad_timeout in (0, -1, "inf", float("inf"), "nan", "abc"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, REDIS_POOL_TIMEOUT=bad_timeout)  # type: ignore[arg-type]

    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=abc\nEMBEDDING_API_KEY=sk-old\nTAVILY_API_KEY=\n",
        encoding="utf-8",
    )
    hits = find_deprecated_env_vars(
        env={"RERANK_ENABLED": "true", "POSTGRES_HOST": "localhost"},
        env_file=env_file,
    )
    assert hits == ["EMBEDDING_API_KEY", "RERANK_ENABLED"]
