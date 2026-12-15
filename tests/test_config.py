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
