import base64
import io
import logging

from aiogram import Bot
from aiogram.types import Message, PhotoSize
from PIL import Image

from src.services.global_config import get_global_config

logger = logging.getLogger("memoflow.media")


def extract_target_photo(message: Message) -> PhotoSize | None:
    """提取当前消息或引用回复消息中最高清晰度的图片"""
    photo_list = getattr(message, "photo", None)
    if isinstance(photo_list, list) and photo_list:
        return photo_list[-1]
    reply = getattr(message, "reply_to_message", None)
    if reply:
        reply_photo_list = getattr(reply, "photo", None)
        if isinstance(reply_photo_list, list) and reply_photo_list:
            return reply_photo_list[-1]
    return None


def calculate_scaled_dimensions(
    width: int, height: int, max_dimension: int
) -> tuple[int, int]:
    """计算按长边等比缩放后的尺寸，不放大原图"""
    longest = max(width, height)
    if longest <= max_dimension or longest == 0:
        return width, height
    scale = max_dimension / longest
    return max(1, int(round(width * scale))), max(1, int(round(height * scale)))


def _convert_to_rgb(img: Image.Image) -> Image.Image:
    """将包含透明通道或调色板模式的图片安全转为 RGB 格式"""
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        background = Image.new("RGB", img.size, (255, 255, 255))
        alpha = img.convert("RGBA").split()[3]
        background.paste(img, mask=alpha)
        return background
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def resize_and_compress_image(
    image_bytes: bytes,
    max_dimension: int | None = None,
    quality: int | None = None,
) -> bytes:
    """缩放图片长边至不超过 max_dimension，并压缩为高质量 JPEG 字节流"""
    cfg = get_global_config()
    max_dim = max_dimension if max_dimension is not None else cfg.vision_max_dimension
    qual = quality if quality is not None else cfg.vision_jpeg_quality
    with Image.open(io.BytesIO(image_bytes)) as img:
        target_size = calculate_scaled_dimensions(img.width, img.height, max_dim)
        if target_size != (img.width, img.height):
            img = img.resize(target_size, Image.Resampling.LANCZOS)
        rgb_img = _convert_to_rgb(img)
        output = io.BytesIO()
        rgb_img.save(output, format="JPEG", quality=qual, optimize=True)
        return output.getvalue()


async def download_photo_as_base64(
    bot: Bot,
    photo: PhotoSize,
    max_dimension: int | None = None,
    quality: int | None = None,
) -> str | None:
    """从 Telegram 下载图片，缩放压缩并转化为标准 Base64 Data URL"""
    try:
        buffer = io.BytesIO()
        await bot.download(photo, destination=buffer)
        raw_bytes = buffer.getvalue()
        if not raw_bytes:
            return None
        compressed = resize_and_compress_image(raw_bytes, max_dimension, quality)
        b64_str = base64.b64encode(compressed).decode("utf-8")
        return f"data:image/jpeg;base64,{b64_str}"
    except Exception as exc:
        logger.warning("下载或转码 Telegram 图片失败 (file_id=%s): %s", photo.file_id, exc)
        return None


async def extract_and_download_photo(
    bot: Bot,
    message: Message,
    max_dimension: int | None = None,
    quality: int | None = None,
) -> str | None:
    """便捷提取消息中的图片并直接下载转码为 Base64 Data URL"""
    photo = extract_target_photo(message)
    if not photo:
        return None
    return await download_photo_as_base64(bot, photo, max_dimension, quality)
