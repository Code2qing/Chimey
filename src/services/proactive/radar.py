import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from src.bot.utils.chat_status import (
    DEFAULT_PROACTIVE_BANTER_DELAY_SECONDS,
    DEFAULT_PROACTIVE_UTILITY_DELAY_SECONDS,
    DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD,
    DEFAULT_PROACTIVE_VELOCITY_USER_THRESHOLD,
    DEFAULT_PROACTIVE_VELOCITY_WINDOW_SECONDS,
)
from src.services.global_config import get_global_config
from src.services.proactive.state import ProactiveStateManager
from src.services.proactive.system_one import SystemOneClient

logger = logging.getLogger("chimey.proactive.radar")


@dataclass
class RadarScanResult:
    matched: bool
    track: str | None = None  # "utility" 或 "banter"
    sub_type: str | None = None  # "utility" 或 "hot_velocity"
    delay_seconds: float = 0.0
    reason: str = ""
    source: str | None = None  # "regex" / "system_one" / "hot_velocity"
    score_prob: float | None = None


def _preview_text(text: str, limit: int = 50) -> str:
    single_line = " ".join(text.splitlines()).strip()
    if len(single_line) <= limit:
        return single_line
    return f"{single_line[:limit]}..."


# 合并后的实用求助与历史记忆寻踪默认正则（中英双语，可通过全局配置中心覆盖）
DEFAULT_UTILITY_KEYWORDS_REGEX = (
    r"(?:谁(?:还)?(?:记得|发过|推荐过|说过|提过|买过))"
    r"|(?:(?:之前|上次|昨天|前天|上周|前几天)(?:聊的|说的|定的|推荐的|发的|那个|链接))"
    r"|(?:叫(?:什么|啥)(?:名字)?来着)"
    r"|(?:在哪(?:天|里)(?:定|聊)的)"
    r"|(?:请问|求助|怎么解决|有谁知道|有人(?:用过|知道|晓得|会)|有没有(?:推荐|好用的)|怎么写|如何(?:配置|实现|解决|排查))"
    r"|\b(?:who\s+remembers?|does\s+anyone\s+(?:remember|know|have|use)|anyone\s+(?:know|remember|recommend|have)"
    r"|did\s+anyone\s+(?:send|share|mention|recommend|post)"
    r"|what\s+was\s+(?:that|the)\s+(?:name|link|tool|app|site|movie|restaurant)"
    r"|how\s+(?:do\s+i|to\s+(?:fix|solve|configure|setup|set\s+up|install|debug))"
    r"|any\s+recommendations?|can\s+someone\s+help|need\s+help\s+with)\b"
)

_SYNTHETIC_MEDIA_PREFIXES = ("[文档:", "[贴纸:")
_SYNTHETIC_MEDIA_EXACT = frozenset({"[图片]", "[视频]", "[语音留言]"})
_IGNORED_MEDIA_TYPES = frozenset({"sticker", "voice"})


def _compile_regex(pattern_str: str | None, default_pattern_str: str) -> re.Pattern:
    target = pattern_str.strip() if pattern_str and pattern_str.strip() else default_pattern_str
    try:
        return re.compile(target, re.IGNORECASE)
    except re.error as e:
        logger.warning("自定义正则编译失败 (%s)，回退至默认正则: %s", target, e)
        return re.compile(default_pattern_str, re.IGNORECASE)


def _is_truthy_flag(val: Any) -> bool:
    return val in (True, "1", "true", "True", b"1")


def _parse_media_meta(raw_meta: Any) -> dict[str, Any]:
    if isinstance(raw_meta, dict):
        return raw_meta
    if not isinstance(raw_meta, str) or not raw_meta.strip():
        return {}
    try:
        parsed = json.loads(raw_meta)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def is_synthetic_media_placeholder(media_type: str, text: str) -> bool:
    """判断消息文本是否仅为标准化流水线填充的媒体占位符（无真实用户文字）。"""
    if media_type == "text":
        return False
    cleaned = text.strip()
    return cleaned in _SYNTHETIC_MEDIA_EXACT or cleaned.startswith(_SYNTHETIC_MEDIA_PREFIXES)


class ProactiveRadar:
    """Stage 1: 合并实用正则 + 可选 System-One 语义兜底 + Redis 热度突增雷达"""

    def __init__(
        self,
        state_manager: ProactiveStateManager,
        system_one_client: SystemOneClient | None = None,
        utility_delay_seconds: float | None = None,
        banter_delay_seconds: float | None = None,
        velocity_window_seconds: int | None = None,
        velocity_msg_threshold: int | None = None,
        velocity_user_threshold: int | None = None,
        utility_keywords_regex: str | None = None,
        max_text_length: int | None = None,
    ):
        self.state = state_manager
        self.system_one_client = (
            system_one_client if system_one_client is not None else SystemOneClient()
        )
        self._utility_delay_override = utility_delay_seconds
        self._banter_delay_override = banter_delay_seconds
        self._velocity_window_override = velocity_window_seconds
        self._velocity_msg_override = velocity_msg_threshold
        self._velocity_user_override = velocity_user_threshold
        self._utility_regex_override = utility_keywords_regex
        self._max_text_length_override = (
            int(max_text_length) if max_text_length is not None else None
        )
        self._cached_regex_raw: str | None = None
        self._cached_regex_pattern: re.Pattern | None = None

    @property
    def utility_delay_seconds(self) -> float:
        return (
            self._utility_delay_override
            if self._utility_delay_override is not None
            else DEFAULT_PROACTIVE_UTILITY_DELAY_SECONDS
        )

    @property
    def banter_delay_seconds(self) -> float:
        return (
            self._banter_delay_override
            if self._banter_delay_override is not None
            else DEFAULT_PROACTIVE_BANTER_DELAY_SECONDS
        )

    @property
    def velocity_window_seconds(self) -> int:
        return (
            self._velocity_window_override
            if self._velocity_window_override is not None
            else DEFAULT_PROACTIVE_VELOCITY_WINDOW_SECONDS
        )

    @property
    def velocity_msg_threshold(self) -> int:
        return (
            self._velocity_msg_override
            if self._velocity_msg_override is not None
            else DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD
        )

    @property
    def velocity_user_threshold(self) -> int:
        return (
            self._velocity_user_override
            if self._velocity_user_override is not None
            else DEFAULT_PROACTIVE_VELOCITY_USER_THRESHOLD
        )

    @property
    def max_text_length(self) -> int:
        if self._max_text_length_override is not None:
            return self._max_text_length_override
        return get_global_config().proactive_stage1_max_text_length

    @property
    def utility_pattern(self) -> re.Pattern:
        raw = (
            self._utility_regex_override
            if self._utility_regex_override is not None
            else get_global_config().proactive_utility_keywords_regex
        )
        if self._cached_regex_pattern is None or self._cached_regex_raw != raw:
            self._cached_regex_raw = raw
            self._cached_regex_pattern = _compile_regex(raw, DEFAULT_UTILITY_KEYWORDS_REGEX)
        return self._cached_regex_pattern

    def is_eligible_message(
        self,
        text: str | None,
        is_bot: bool,
        is_invocation: bool = False,
    ) -> bool:
        """基础消息过滤：过滤短文本、超长文本、命令、Bot 消息及已被主动艾特调用的消息"""
        if is_bot or not text or is_invocation:
            return False
        cleaned = text.strip()
        if cleaned.startswith("/") or len(cleaned) < 4:
            return False
        if self.max_text_length > 0 and len(cleaned) > self.max_text_length:
            return False
        return True

    def is_eligible_stream_message(self, fields: dict[str, Any]) -> bool:
        """校验从 Redis Stream 消费的消息是否允许进入 Stage 1 扫描（拦截贴纸/语音/转发/空媒体）。"""
        if _is_truthy_flag(fields.get("is_bot")) or _is_truthy_flag(fields.get("is_self")):
            return False
        if _is_truthy_flag(fields.get("is_invocation")):
            return False
        media_type = str(fields.get("media_type") or "text")
        if media_type in _IGNORED_MEDIA_TYPES:
            return False
        meta = _parse_media_meta(fields.get("media_meta"))
        if "forward_origin" in meta:
            return False
        text = str(fields.get("text") or "")
        if is_synthetic_media_placeholder(media_type, text):
            return False
        return self.is_eligible_message(text, is_bot=False, is_invocation=False)

    @staticmethod
    def _log_system_one_outcome(
        chat_id: int | None,
        message_id: int | None,
        cleaned_text: str,
        decision: Any,
    ) -> None:
        latency_str = f"{decision.latency_ms:.1f}ms" if decision.latency_ms is not None else "n/a"
        verdict = "判定命中" if decision.matched else "判定放行"
        logger.info(
            "Stage 1 [system_one] %s (chat=%s, message_id=%s, choice=%s, p=%.3f, "
            "route=%s, abstain=%s, outbound=%s, latency=%s): text=%r",
            verdict,
            chat_id,
            message_id,
            decision.choice,
            decision.utility_prob,
            decision.route,
            decision.abstain,
            decision.outbound,
            latency_str,
            _preview_text(cleaned_text),
        )

    async def _scan_utility(
        self,
        cleaned_text: str,
        speaker: str,
        recent_messages: list[str] | None,
        *,
        chat_id: int | None = None,
        message_id: int | None = None,
        utility_delay_seconds: float | None = None,
    ) -> RadarScanResult | None:
        """Track A: 先走合并正则快轨；未命中再可选调用 Vega/Jev `/v1/systemone` 做语义兜底。"""
        delay = (
            utility_delay_seconds
            if utility_delay_seconds is not None
            else self.utility_delay_seconds
        )
        if self.utility_pattern.search(cleaned_text):
            logger.info(
                "Stage 1 [regex] 命中实用求助 (chat=%s, message_id=%s): text=%r",
                chat_id,
                message_id,
                _preview_text(cleaned_text),
            )
            return RadarScanResult(
                matched=True,
                track="utility",
                sub_type="utility",
                delay_seconds=delay,
                reason="命中实用求助与记忆检索正则",
                source="regex",
            )
        if not self.system_one_client or not self.system_one_client.is_configured:
            return None
        decision = await self.system_one_client.evaluate_utility(
            speaker=speaker,
            text=cleaned_text,
            recent_messages=recent_messages,
        )
        if decision is None:
            return None
        self._log_system_one_outcome(chat_id, message_id, cleaned_text, decision)
        if not decision.matched:
            return None
        return RadarScanResult(
            matched=True,
            track="utility",
            sub_type="utility",
            delay_seconds=delay,
            reason=f"System-One 语义识别为实用求助 (p={decision.utility_prob:.2f})",
            source="system_one",
            score_prob=decision.utility_prob,
        )

    async def _scan_hot_velocity(
        self,
        chat_id: int,
        *,
        velocity_window_seconds: int | None = None,
        velocity_msg_threshold: int | None = None,
        velocity_user_threshold: int | None = None,
        banter_delay_seconds: float | None = None,
    ) -> RadarScanResult | None:
        """Track B: 基于 Redis 滑动窗口检查群聊热度突增（支持按群独立阈值与延迟）。"""
        window = (
            velocity_window_seconds
            if velocity_window_seconds is not None
            else self.velocity_window_seconds
        )
        msg_threshold = (
            velocity_msg_threshold
            if velocity_msg_threshold is not None
            else self.velocity_msg_threshold
        )
        user_threshold = (
            velocity_user_threshold
            if velocity_user_threshold is not None
            else self.velocity_user_threshold
        )
        delay = (
            banter_delay_seconds
            if banter_delay_seconds is not None
            else self.banter_delay_seconds
        )
        msg_count, user_count = await self.state.get_recent_velocity_stats(
            chat_id=chat_id,
            window_seconds=window,
        )
        if msg_count >= msg_threshold and user_count >= user_threshold:
            logger.info(
                "Stage 1 [hot_velocity] 命中群聊热度突增 (chat=%s, msg=%d, users=%d)",
                chat_id,
                msg_count,
                user_count,
            )
            return RadarScanResult(
                matched=True,
                track="banter",
                sub_type="hot_velocity",
                delay_seconds=delay,
                reason=f"群聊热度突增 ({msg_count}条消息/{user_count}人参与)",
                source="hot_velocity",
            )
        return None

    async def scan(
        self,
        chat_id: int,
        message_id: int,
        user_id: int,
        text: str,
        proactive_mode: str = "all",
        allow_utility: bool | None = None,
        allow_banter: bool | None = None,
        recent_messages: list[str] | None = None,
        speaker: str = "群友",
        utility_delay_seconds: float | None = None,
        banter_delay_seconds: float | None = None,
        velocity_window_seconds: int | None = None,
        velocity_msg_threshold: int | None = None,
        velocity_user_threshold: int | None = None,
    ) -> RadarScanResult:
        """扫描输入消息并结合按群热度阈值指标，返回雷达命中结果"""
        _ = user_id
        cleaned_text = text.strip()
        utility_enabled = proactive_mode in ("all", "utility_only") and (
            True if allow_utility is None else allow_utility
        )
        banter_enabled = proactive_mode in ("all", "banter_only") and (
            True if allow_banter is None else allow_banter
        )

        if utility_enabled:
            utility_hit = await self._scan_utility(
                cleaned_text,
                speaker,
                recent_messages,
                chat_id=chat_id,
                message_id=message_id,
                utility_delay_seconds=utility_delay_seconds,
            )
            if utility_hit is not None:
                return utility_hit

        if banter_enabled:
            velocity_hit = await self._scan_hot_velocity(
                chat_id,
                velocity_window_seconds=velocity_window_seconds,
                velocity_msg_threshold=velocity_msg_threshold,
                velocity_user_threshold=velocity_user_threshold,
                banter_delay_seconds=banter_delay_seconds,
            )
            if velocity_hit is not None:
                return velocity_hit

        return RadarScanResult(matched=False)
