import os

import litellm
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

import src.config  # noqa: F401


def test_litellm_aiohttp_transport_disabled():
    """验证系统启动配置中全局禁用了 LiteLLM aiohttp transport，防止连接池泄漏"""
    assert litellm.disable_aiohttp_transport is True
    assert os.environ.get("DISABLE_AIOHTTP_TRANSPORT") == "True"
    assert AsyncHTTPHandler._should_use_aiohttp_transport() is False
