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


def test_calculate_scaled_dimensions():
    # 超大图缩放
    assert calculate_scaled_dimensions(2560, 1440, 1280) == (1280, 720)
    assert calculate_scaled_dimensions(1000, 2000, 1280) == (640, 1280)
    # 小于限制的不放大
    assert calculate_scaled_dimensions(800, 600, 1280) == (800, 600)
    assert calculate_scaled_dimensions(1280, 720, 1280) == (1280, 720)
    # 边界情况
    assert calculate_scaled_dimensions(0, 0, 1280) == (0, 0)


def test_resize_and_compress_image_png_rgba():
    # 构造带有透明通道的 PNG 图像
    img = Image.new("RGBA", (2560, 1440), (255, 0, 0, 128))
    raw_buffer = io.BytesIO()
    img.save(raw_buffer, format="PNG")

    compressed = resize_and_compress_image(raw_buffer.getvalue(), max_dimension=1280)
    out_img = Image.open(io.BytesIO(compressed))

    assert out_img.format == "JPEG"
    assert out_img.size == (1280, 720)


def test_resize_and_compress_image_small_jpeg():
    # 构造小尺寸 JPEG 图像
    img = Image.new("RGB", (640, 480), (0, 255, 0))
    raw_buffer = io.BytesIO()
    img.save(raw_buffer, format="JPEG")

    compressed = resize_and_compress_image(raw_buffer.getvalue(), max_dimension=1280)
    out_img = Image.open(io.BytesIO(compressed))

    assert out_img.format == "JPEG"
    assert out_img.size == (640, 480)


def test_extract_target_photo():
    msg = MagicMock()
    p1 = MagicMock(file_id="p1")
    p2 = MagicMock(file_id="p2")
    msg.photo = [p1, p2]
    msg.reply_to_message = None

    # 优先从当前消息取最高清
    assert extract_target_photo(msg) == p2

    # 当前无图但回复有图
    msg.photo = None
    r_msg = MagicMock()
    rp = MagicMock(file_id="rp")
    r_msg.photo = [rp]
    msg.reply_to_message = r_msg
    assert extract_target_photo(msg) == rp

    # 两者均无图
    r_msg.photo = None
    assert extract_target_photo(msg) is None


@pytest.mark.asyncio
async def test_download_photo_as_base64_success():
    bot = AsyncMock()

    # 模拟下载写进 buffer
    async def fake_download(photo, destination):
        img = Image.new("RGB", (100, 100), (0, 0, 255))
        img.save(destination, format="JPEG")

    bot.download.side_effect = fake_download
    photo = MagicMock(file_id="valid_photo")

    result = await download_photo_as_base64(bot, photo)
    assert result is not None
    assert result.startswith("data:image/jpeg;base64,")


@pytest.mark.asyncio
async def test_download_photo_as_base64_failure():
    bot = AsyncMock()
    bot.download.side_effect = RuntimeError("Network error")
    photo = MagicMock(file_id="bad_photo")

    result = await download_photo_as_base64(bot, photo)
    assert result is None


@pytest.mark.asyncio
async def test_extract_and_download_photo():
    bot = AsyncMock()
    msg = MagicMock()
    msg.photo = None
    msg.reply_to_message = None

    # 无图直接返回 None
    res = await extract_and_download_photo(bot, msg)
    assert res is None
