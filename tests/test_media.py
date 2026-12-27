import io
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from src.bot.utils.media import (
    calculate_scaled_dimensions,
    download_photo_as_base64,
    extract_and_download_photo,
    extract_target_photo,
    resize_and_compress_image,
)


def test_resize_and_compress_image_and_scaling():
    assert calculate_scaled_dimensions(2560, 1440, 1280) == (1280, 720)
    assert calculate_scaled_dimensions(1000, 2000, 1280) == (640, 1280)
    assert calculate_scaled_dimensions(800, 600, 1280) == (800, 600)
    assert calculate_scaled_dimensions(1280, 720, 1280) == (1280, 720)
    assert calculate_scaled_dimensions(0, 0, 1280) == (0, 0)

    # 透明通道 PNG 超尺寸缩放并转为 JPEG（用小尺寸 + 小上限避免大图编码耗时）
    rgba_buf = io.BytesIO()
    Image.new("RGBA", (64, 36), (255, 0, 0, 128)).save(rgba_buf, format="PNG")
    out_rgba = Image.open(io.BytesIO(resize_and_compress_image(rgba_buf.getvalue(), max_dimension=32)))
    assert out_rgba.format == "JPEG"
    assert out_rgba.size == (32, 18)

    # 小尺寸 JPEG 保持原尺寸不放大
    small_buf = io.BytesIO()
    Image.new("RGB", (32, 24), (0, 255, 0)).save(small_buf, format="JPEG")
    out_small = Image.open(io.BytesIO(resize_and_compress_image(small_buf.getvalue(), max_dimension=64)))
    assert out_small.format == "JPEG"
    assert out_small.size == (32, 24)


def test_extract_target_photo():
    msg = MagicMock()
    p1 = MagicMock(file_id="p1")
    p2 = MagicMock(file_id="p2")
    msg.photo = [p1, p2]
    msg.reply_to_message = None

    assert extract_target_photo(msg) == p2

    msg.photo = None
    r_msg = MagicMock()
    rp = MagicMock(file_id="rp")
    r_msg.photo = [rp]
    msg.reply_to_message = r_msg
    assert extract_target_photo(msg) == rp

    r_msg.photo = None
    assert extract_target_photo(msg) is None


@pytest.mark.asyncio
async def test_download_photo_as_base64_and_extract_fallback():
    bot = AsyncMock()

    async def fake_download(photo, destination):
        Image.new("RGB", (16, 16), (0, 0, 255)).save(destination, format="JPEG")

    bot.download.side_effect = fake_download
    result = await download_photo_as_base64(bot, MagicMock(file_id="valid_photo"))
    assert result is not None and result.startswith("data:image/jpeg;base64,")

    bot.download.side_effect = RuntimeError("Network error")
    assert await download_photo_as_base64(bot, MagicMock(file_id="bad_photo")) is None

    empty_msg = MagicMock(photo=None, reply_to_message=None)
    assert await extract_and_download_photo(bot, empty_msg) is None
