"""跨平台 CJK 字体探测、缓存与 Pillow 文本安全清洗/截断工具。"""

from __future__ import annotations

import logging
import os
import re
from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

logger = logging.getLogger("chimey.report.fonts")

FontType = ImageFont.FreeTypeFont | ImageFont.ImageFont

# 随仓库内置的精简子集思源黑体（SIL OFL 1.1），保障 macOS / Linux / Windows / Docker 像素级一致
_BUNDLED_FONTS_DIR = Path(__file__).resolve().parents[2] / "assets" / "fonts"
_BUNDLED_REGULAR_FONT = _BUNDLED_FONTS_DIR / "NotoSansSC-Regular.otf"
_BUNDLED_BOLD_FONT = _BUNDLED_FONTS_DIR / "NotoSansSC-Bold.otf"

# 兜底系统字体候选（仅当内置字体缺失或被移除时启用）
_FONT_CANDIDATES: tuple[tuple[str, int, int], ...] = (
    # Linux / Docker (Noto Sans CJK / WenQuanYi)
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 2, 2),
    ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", 2, 2),
    ("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", 2, 2),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0, 0),
    ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0, 0),
    # macOS（Hiragino Sans GB: index 0=W3, index 2=W6 粗体）
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0, 2),
    ("/System/Library/Fonts/PingFang.ttc", 0, 2),
    ("/System/Library/Fonts/STHeiti Medium.ttc", 1, 1),
    ("/System/Library/Fonts/Supplemental/Songti.ttc", 0, 1),
    # Windows
    ("C:/Windows/Fonts/msyh.ttc", 0, 0),
    ("C:/Windows/Fonts/simhei.ttf", 0, 0),
    # 最终英文矢量兜底
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0, 0),
)

_BOLD_OVERRIDE_CANDIDATES: tuple[tuple[str, int], ...] = (
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 2),
    ("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc", 2),
    ("/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc", 2),
    ("C:/Windows/Fonts/msyhbd.ttc", 0),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
)

# 剥离不可在标准 FreeType CJK 字体渲染的彩色 Emoji、变体选择符与零宽控制字符，杜绝豆腐块 □
_UNRENDERABLE_RE = re.compile(
    "["
    "\U00010000-\U0010ffff"  # 补充平面（绝大多数彩色 Emoji）
    "\u2600-\u27bf"  # 杂项符号与装饰符号
    "\u2300-\u23ff"  # 技术符号（⏰⏳ 等）
    "\u2b00-\u2bff"  # 杂项箭头与几何 Emoji
    "\ufe00-\ufe0f"  # 变体选择符
    "\u200b-\u200f"  # 零宽空格 / ZWJ
    "\u202a-\u202e"  # 双向控制符
    "\u0000-\u001f"  # 控制字符
    "]+"
)
_MULTI_SPACE_RE = re.compile(r"\s+")


def sanitize_card_text(text: str, *, fallback: str = "") -> str:
    """清洗无法被标准 CJK 字体渲染的 Emoji/控制符，防止卡片出现豆腐块。"""
    if not text:
        return fallback
    cleaned = _UNRENDERABLE_RE.sub(" ", text)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    return cleaned if cleaned else fallback


def _iter_font_candidates(weight: str) -> list[tuple[str, int]]:
    """按优先级生成可尝试的字体候选列表（自定义覆盖 > 仓库内置思源黑体 > 宿主机兜底）。"""
    candidates: list[tuple[str, int]] = []
    custom_path = os.environ.get("REPORT_FONT_PATH", "").strip()
    if custom_path and Path(custom_path).is_file():
        candidates.append((custom_path, 0))

    bundled = _BUNDLED_BOLD_FONT if weight == "bold" else _BUNDLED_REGULAR_FONT
    if bundled.is_file():
        candidates.append((str(bundled), 0))
    if _BUNDLED_REGULAR_FONT.is_file() and bundled != _BUNDLED_REGULAR_FONT:
        candidates.append((str(_BUNDLED_REGULAR_FONT), 0))

    if weight == "bold":
        for path, idx in _BOLD_OVERRIDE_CANDIDATES:
            if Path(path).is_file():
                candidates.append((path, idx))

    for path, reg_idx, bold_idx in _FONT_CANDIDATES:
        if Path(path).is_file():
            candidates.append((path, bold_idx if weight == "bold" else reg_idx))
    return candidates


@lru_cache(maxsize=64)
def load_font(size: int, *, bold: bool = False) -> FontType:
    """加载并缓存指定字号与字重的 Pillow 字体对象（任一候选损坏时自动顺延回落）。"""
    weight = "bold" if bold else "regular"
    for path, index in _iter_font_candidates(weight):
        tried: list[int] = [index] if index == 0 else [index, 0]
        for try_idx in tried:
            try:
                return ImageFont.truetype(path, size=size, index=try_idx)
            except OSError:
                continue
        logger.warning("加载字体失败 (%s)，继续尝试下一个候选字体", path)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def measure_text_width(text: str, font: FontType) -> float:
    """安全测量单行文本像素宽度。"""
    if not text:
        return 0.0
    if hasattr(font, "getlength"):
        return float(font.getlength(text))
    bbox = font.getbbox(text)
    return float(bbox[2] - bbox[0])


def truncate_to_width(text: str, font: FontType, max_width: float) -> str:
    """按像素宽度精准截断单行文本并追加省略号，确保永不溢出容器。"""
    if not text or measure_text_width(text, font) <= max_width:
        return text
    ellipsis = "…"
    ellipsis_w = measure_text_width(ellipsis, font)
    if ellipsis_w >= max_width:
        return ""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if measure_text_width(text[:mid], font) + ellipsis_w <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + ellipsis


def wrap_text_lines(
    text: str,
    font: FontType,
    max_width: float,
    *,
    max_lines: int = 2,
) -> list[str]:
    """按像素宽度对中英混排文本执行折行，超出 max_lines 时末行省略号截断。"""
    if not text or max_lines <= 0:
        return []
    lines: list[str] = []
    remaining = text.strip()
    while remaining and len(lines) < max_lines:
        if measure_text_width(remaining, font) <= max_width:
            lines.append(remaining)
            remaining = ""
            break
        if len(lines) == max_lines - 1:
            lines.append(truncate_to_width(remaining, font, max_width))
            break
        lo, hi = 1, len(remaining)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if measure_text_width(remaining[:mid], font) <= max_width:
                lo = mid
            else:
                hi = mid - 1
        cut = lo
        # 若切在纯英文单词中间，尽量回退至空格
        if cut < len(remaining) and remaining[cut - 1].isascii() and remaining[cut].isascii():
            space_idx = remaining.rfind(" ", 0, cut)
            if space_idx > max(1, cut // 2):
                cut = space_idx
        lines.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return lines
