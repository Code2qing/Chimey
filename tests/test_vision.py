from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.billing import ModelPricing
from src.services.llm_types import ResolvedVisionConfig
from src.services.vision import (
    VisionResult,
    VisionService,
    format_image_content_block,
    resolve_effective_vision_mode,
)


def test_resolve_effective_vision_mode():
    assert resolve_effective_vision_mode(main_supports_vision=False, has_vision_adapter=True) == "adapter"
    assert (
        resolve_effective_vision_mode(
            main_supports_vision=True,
            has_vision_adapter=True,
            vision_is_same_as_main=False,
        )
        == "adapter"
    )
    # M1 回归：主模型支持多模态，且视觉槽位绑的就是主模型自身 -> 走 direct 避免重复转写
    assert (
        resolve_effective_vision_mode(
            main_supports_vision=True,
            has_vision_adapter=True,
            vision_is_same_as_main=True,
        )
        == "direct"
    )
    assert resolve_effective_vision_mode(main_supports_vision=True, has_vision_adapter=False) == "direct"
    assert resolve_effective_vision_mode(main_supports_vision=False, has_vision_adapter=False) == "none"


@pytest.mark.asyncio
async def test_vision_service_describe_image_success_with_usage():
    assert "[No clear visual content]" in format_image_content_block("")

    pricing = ModelPricing(
        provider_name="SiliconFlow",
        model_key="Qwen/Qwen2.5-VL-72B",
        input_price_per_m=1000.0,
        output_price_per_m=2000.0,
    )
    svc = VisionService()
    cfg = ResolvedVisionConfig(
        mode="adapter",
        model="Qwen/Qwen2.5-VL-72B",
        api_base="https://api.siliconflow.cn/v1",
        api_key="sk-test",
        timeout=15.0,
        pricing=pricing,
    )

    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content="【OCR】：404 Not Found"))]
    mock_resp.usage = MagicMock(
        prompt_tokens=1000,
        completion_tokens=200,
        prompt_tokens_details=MagicMock(cached_tokens=0),
    )

    with patch("src.services.vision.llm_complete", new=AsyncMock(return_value=mock_resp)) as mock_call:
        res = await svc.describe_image(
            "data:image/jpeg;base64,abc", vision_config=cfg, user_query="报错是什么？"
        )
        assert isinstance(res, VisionResult)
        assert res.content_block.startswith("<image_content>")
        assert res.content_block.endswith("</image_content>")
        assert "Security notice" in res.content_block
        assert "404 Not Found" in res.content_block
        mock_call.assert_called_once()
        assert mock_call.call_args.args[0].timeout == 15.0
        assert res.usage is not None
        assert res.usage.prompt_tokens == 1000
        assert res.usage.completion_tokens == 200
        assert pytest.approx(res.usage.credits_cost) == 1.4


@pytest.mark.asyncio
async def test_vision_service_retry_and_error_fallback():
    svc = VisionService()
    cfg = ResolvedVisionConfig(mode="adapter", model="openai/gpt-6-luna", api_key="sk-test")

    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content="重试成功识别"))]
    mock_resp.usage = None

    # 第 1 次报错，第 2 次成功
    with patch(
        "src.services.vision.llm_complete",
        new=AsyncMock(side_effect=[RuntimeError("First timeout"), mock_resp]),
    ) as mock_call:
        res = await svc.describe_image("data:image/jpeg;base64,abc", vision_config=cfg)
        assert "<image_content>" in res.content_block and "重试成功识别" in res.content_block
        assert mock_call.call_count == 2

    # 连续失败后降级占位块
    with patch("src.services.vision.llm_complete", new=AsyncMock(side_effect=RuntimeError("API error"))) as mock_call:
        res = await svc.describe_image("data:image/jpeg;base64,abc", vision_config=cfg)
        assert "<image_content>" in res.content_block
        assert "[Notice: Vision model analysis is temporarily unavailable]" in res.content_block
        assert mock_call.call_count == 2
        assert res.usage is None
