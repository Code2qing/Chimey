"""群聊零成本定期报告领域数据结构定义。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class ReportPeriod:
    """一次报告统计覆盖的精确时间窗口（UTC 查询边界 + 群本地展示标签）。"""

    report_type: str  # daily | today | weekly | monthly
    period_key: str  # 2026-12-26 | 2026-12-27-live | 2026-W52 | 2026-11
    start_utc: datetime
    end_utc: datetime
    prev_start_utc: datetime
    prev_end_utc: datetime
    start_local: datetime
    end_local_inclusive: datetime
    date_range_label: str
    bucket_kind: str  # hour | isodow | day
    bucket_count: int


@dataclass(frozen=True, slots=True)
class SpeakerStat:
    """话痨榜单个群友统计条目。"""

    user_id: int
    display_name: str
    count: int
    share_pct: float


@dataclass(frozen=True, slots=True)
class HotWordStat:
    """热词统计条目。"""

    word: str
    count: int


@dataclass(frozen=True, slots=True)
class BadgeHolder:
    """单维度称号获得者（深夜修仙王 / 早起鸟 / 媒体达人等）。"""

    user_id: int
    display_name: str
    count: int


@dataclass(frozen=True, slots=True)
class MostRepliedMessage:
    """时段内被直接回复最多的焦点消息。"""

    message_id: int
    user_id: int
    display_name: str
    text: str
    reply_count: int


@dataclass(frozen=True, slots=True)
class ReplyPairStat:
    """时段内互回最密集的互动拍档。"""

    user_a_id: int
    user_b_id: int
    user_a_name: str
    user_b_name: str
    count: int


@dataclass(frozen=True, slots=True)
class ReportHighlights:
    """报告趣味称号与社群互动亮点集合。"""

    night_owl: BadgeHolder | None = None
    early_bird: BadgeHolder | None = None
    media_sharer: BadgeHolder | None = None
    most_replied: MostRepliedMessage | None = None
    top_pair: ReplyPairStat | None = None


@dataclass(frozen=True, slots=True)
class GroupReportData:
    """完整的群聊定期报告聚合数据集（供卡片渲染与文案生成共用）。"""

    chat_id: int
    chat_title: str
    timezone_str: str
    locale: str
    period: ReportPeriod
    total_messages: int
    prev_total_messages: int
    delta_pct: float | None
    active_users: int
    reply_count: int
    reply_rate_pct: float
    media_total: int
    photo_count: int
    sticker_count: int
    voice_count: int
    video_count: int
    document_count: int
    activity_buckets: tuple[int, ...]
    peak_bucket_index: int
    peak_count: int
    active_buckets: int
    top_speakers: tuple[SpeakerStat, ...]
    hot_words: tuple[HotWordStat, ...]
    highlights: ReportHighlights


@dataclass(frozen=True, slots=True)
class RenderedReportCard:
    """渲染完成的可直接投递的卡片产物（PNG 图片 + 配文 + 降级纯文本）。"""

    png_bytes: bytes
    filename: str
    caption_html: str
    fallback_html: str
