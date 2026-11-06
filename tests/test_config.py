import os

import litellm
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

import src.config  # noqa: F401


def test_litellm_aiohttp_transport_disabled():
    """验证系统启动配置中全局禁用了 LiteLLM aiohttp transport，防止连接池泄漏"""
    assert litellm.disable_aiohttp_transport is True
    assert os.environ.get("DISABLE_AIOHTTP_TRANSPORT") == "True"
    assert AsyncHTTPHandler._should_use_aiohttp_transport() is False


def test_litellm_drop_params_enabled():
    """验证系统启动配置中全局启用了 LiteLLM drop_params，防止推理模型等因非兼容参数报错"""
    assert litellm.drop_params is True
    assert os.environ.get("LITELLM_DROP_PARAMS") == "True"


def test_litellm_drop_params_drops_unsupported_temperature_on_reasoning_models():
    """验证对命中推理系列的自定义模型（如 gpt-6-luna），非兼容参数 temperature 会被自动静默丢弃而不是抛错"""
    from litellm.llms.openai.chat.gpt_5_transformation import OpenAIGPT5Config

    config = OpenAIGPT5Config()
    non_default_params = {"temperature": 0.2}
    optional_params = {}
    config.map_openai_params(
        non_default_params=non_default_params,
        optional_params=optional_params,
        model="gpt-6-luna",
        drop_params=None,  # 依赖 litellm.drop_params 全局配置
    )
    # temperature 被自动剥离，未抛出 litellm.UnsupportedParamsError
    assert "temperature" not in optional_params
    assert "temperature" not in non_default_params
