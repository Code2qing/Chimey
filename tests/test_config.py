"""验证启动基础设施配置校验（如 EMBEDDING_DIMENSIONS 边界与默认值）。"""

import pytest
from pydantic import ValidationError

from src.config import DEPRECATED_RUNTIME_ENV_KEYS, Settings


def test_embedding_dimensions_default_and_valid_override():
    cfg_default = Settings(_env_file=None)
    assert cfg_default.EMBEDDING_DIMENSIONS == 1024
    assert "EMBEDDING_DIMENSIONS" not in DEPRECATED_RUNTIME_ENV_KEYS

    cfg_empty = Settings(_env_file=None, EMBEDDING_DIMENSIONS="")
    assert cfg_empty.EMBEDDING_DIMENSIONS == 1024

    cfg_1536 = Settings(_env_file=None, EMBEDDING_DIMENSIONS=1536)
    assert cfg_1536.EMBEDDING_DIMENSIONS == 1536


def test_embedding_dimensions_rejects_out_of_hnsw_range():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, EMBEDDING_DIMENSIONS=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, EMBEDDING_DIMENSIONS=2001)


def test_mcp_settings_defaults_and_parsing():
    cfg_default = Settings(_env_file=None)
    assert cfg_default.MCP_ENABLED is False
    assert cfg_default.MCP_HOST == "0.0.0.0"
    assert cfg_default.MCP_PORT == 8000
    assert cfg_default.MCP_PATH == "/mcp"
    assert cfg_default.MCP_AUTH_TOKEN is None
    assert cfg_default.get_mcp_allowed_chat_ids() is None

    cfg_csv = Settings(
        _env_file=None,
        MCP_ENABLED=True,
        MCP_HOST="",
        MCP_PORT="",
        MCP_PATH="custom/mcp/",
        MCP_AUTH_TOKEN="  secret-token  ",
        MCP_ALLOWED_CHAT_IDS="-100111,-100222",
    )
    assert cfg_csv.MCP_HOST == "0.0.0.0"
    assert cfg_csv.MCP_PORT == 8000
    assert cfg_csv.MCP_PATH == "/custom/mcp"
    assert cfg_csv.MCP_AUTH_TOKEN == "secret-token"
    assert cfg_csv.get_mcp_allowed_chat_ids() == frozenset({-100111, -100222})

    cfg_json = Settings(
        _env_file=None,
        MCP_ALLOWED_CHAT_IDS="[-100333, -100444]",
        MCP_AUTH_TOKEN="   ",
    )
    assert cfg_json.MCP_AUTH_TOKEN is None
    assert cfg_json.get_mcp_allowed_chat_ids() == frozenset({-100333, -100444})

    with pytest.raises(ValidationError):
        Settings(_env_file=None, MCP_ALLOWED_CHAT_IDS=", ,")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, MCP_ALLOWED_CHAT_IDS=True)


def test_mcp_oauth_settings_defaults_and_parsing():
    cfg_default = Settings(_env_file=None)
    assert cfg_default.MCP_OAUTH_ENABLED is False
    assert cfg_default.MCP_PUBLIC_URL is None
    assert cfg_default.MCP_OAUTH_TELEGRAM_USER_ID is None
    assert cfg_default.MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS == 3600
    assert cfg_default.MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS == 2592000

    cfg_custom = Settings(
        _env_file=None,
        MCP_OAUTH_ENABLED=True,
        MCP_PUBLIC_URL="  https://mcp.example.com  ",
        MCP_OAUTH_TELEGRAM_USER_ID="123456",
        MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS="",
        MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS="",
    )
    assert cfg_custom.MCP_OAUTH_ENABLED is True
    assert cfg_custom.MCP_PUBLIC_URL == "https://mcp.example.com"
    assert cfg_custom.MCP_OAUTH_TELEGRAM_USER_ID == 123456
    assert cfg_custom.MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS == 3600
    assert cfg_custom.MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS == 2592000

    cfg_empty = Settings(
        _env_file=None,
        MCP_PUBLIC_URL="   ",
        MCP_OAUTH_TELEGRAM_USER_ID=" ",
    )
    assert cfg_empty.MCP_PUBLIC_URL is None
    assert cfg_empty.MCP_OAUTH_TELEGRAM_USER_ID is None
