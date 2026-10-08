from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.vision import (
    VisionService,
    format_image_content_block,
    is_direct_multimodal_supported,
    resolve_effective_vision_mode,
)


def test_is_direct_multimodal_supported():
    assert is_direct_multimodal_supported("gpt-6-luna") is True
    assert is_direct_multimodal_supported("claude-4-6-sonnet") is True
    assert is_direct_multimodal_supported("gemini-1.5-pro") is True
    assert is_direct_multimodal_supported("Qwen/Qwen2.5-VL-7B-Instruct") is True
    assert is_direct_multimodal_supported("deepseek-chat") is False
    assert is_direct_multimodal_supported("") is False


def test_resolve_effective_vision_mode():
    # 显式配置模式
    assert resolve_effective_vision_mode("direct", None, "deepseek-chat") == "direct"
    assert resolve_effective_vision_mode("adapter", "gpt-6-luna", "deepseek-chat") == "adapter"
    assert resolve_effective_vision_mode("adapter", None, "deepseek-chat") == "none"

    # auto 模式：有 vision_model 时优先 adapter
    assert resolve_effective_vision_mode("auto", "qwen-vl", "deepseek-chat") == "adapter"
    assert resolve_effective_vision_mode("auto", "qwen-vl", "gpt-6-luna") == "adapter"

    # auto 模式：无 vision_model 时检查主模型
    assert resolve_effective_vision_mode("auto", None, "gpt-6-luna") == "direct"
    assert resolve_effective_vision_mode("auto", None, "deepseek-chat") == "none"


def test_format_image_content_block():
    block = format_image_content_block("这是测试识别结果")
    assert block.startswith("<image_content>")
    assert block.endswith("</image_content>")
    assert "这是测试识别结果" in block
    assert "安全声明" in block

    empty_block = format_image_content_block("")
    assert "【无明确视觉内容】" in empty_block


@pytest.mark.asyncio
async def test_vision_service_describe_image_success():
    svc = VisionService(model="gpt-6-luna", api_key="sk-test", timeout=15.0)

    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content="【OCR】：404 Not Found"))]

    with patch("litellm.acompletion", new=AsyncMock(return_value=mock_resp)) as mock_call:
        res = await svc.describe_image("data:image/jpeg;base64,abc", user_query="报错是什么？")
        assert "<image_content>" in res
        assert "404 Not Found" in res
        mock_call.assert_called_once()
        assert mock_call.call_args.kwargs["timeout"] == 15.0


@pytest.mark.asyncio
async def test_vision_service_retry_success():
    svc = VisionService(model="gpt-6-luna", api_key="sk-test")

    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content="重试成功识别"))]

    # 第 1 次报错，第 2 次成功
    with patch(
        "litellm.acompletion",
        new=AsyncMock(side_effect=[RuntimeError("First timeout"), mock_resp]),
    ) as mock_call:
        res = await svc.describe_image("data:image/jpeg;base64,abc")
        assert "<image_content>" in res
        assert "重试成功识别" in res
        assert mock_call.call_count == 2


@pytest.mark.asyncio
async def test_vision_service_describe_image_error_fallback():
    svc = VisionService(model="gpt-6-luna", api_key="sk-test")

    with patch("litellm.acompletion", new=AsyncMock(side_effect=RuntimeError("API error"))) as mock_call:
        res = await svc.describe_image("data:image/jpeg;base64,abc")
        assert "<image_content>" in res
        assert "【提示：图片视觉模型解析暂时不可用】" in res
        assert mock_call.call_count == 2
