import logging
import re
from dataclasses import dataclass

from src.config import settings
from src.services.proactive.state import ProactiveStateManager

logger = logging.getLogger("memoflow.proactive.radar")


@dataclass
class RadarScanResult:
    matched: bool
    track: str | None = None  # "utility" 或 "banter"
    sub_type: str | None = None  # "memory", "question", "flag", "hot_velocity" 等
    delay_seconds: float = 0.0
    reason: str = ""


# 内置默认规则 (可通过环境变量与 Settings 优雅覆盖)
DEFAULT_MEMORY_KEYWORDS_REGEX = (
    r"(?:谁(?:还)?(?:记得|发过|推荐过|说过|提过|买过))"
    r"|(?:(?:之前|上次|昨天|前天|上周|前几天)(?:聊的|说的|定的|推荐的|发的|那个|链接))"
    r"|(?:叫(?:什么|啥)(?:名字)?来着)"
    r"|(?:在哪(?:天|里)(?:定|聊)的)"
)

DEFAULT_HELP_QUESTION_REGEX = (
    r"(?:请问|求助|怎么解决|有谁知道|有人(?:用过|知道|晓得|会)|有没有(?:推荐|好用的)|怎么写|如何(?:配置|实现|解决|排查))"
)

DEFAULT_FLAG_REGEX = (
    r"(?:我发誓|从今天起|从现在起|再也不.*了|打死也不.*|如果.*我就.*|我要是.*就.*|绝对不.*了|立个flag|立flag)"
)

DEFAULT_EXTREME_ASSERTION_REGEX = (
    r"(?:首发必(?:冲|买|入)|谁买谁是|天下第一|打死也不买|绝对是垃圾|一生黑)"
)


def _compile_regex(pattern_str: str | None, default_pattern_str: str) -> re.Pattern:
    target = pattern_str.strip() if pattern_str and pattern_str.strip() else default_pattern_str
    try:
        return re.compile(target, re.IGNORECASE)
    except re.error as e:
        logger.warning("自定义正则编译失败 (%s)，回退至默认正则: %s", target, e)
        return re.compile(default_pattern_str, re.IGNORECASE)


class ProactiveRadar:
    """Stage 1: 启发式双轨雷达 (支持配置化热度阈值与正则规则覆盖)"""

    def __init__(
        self,
        state_manager: ProactiveStateManager,
        utility_delay_seconds: float = settings.PROACTIVE_UTILITY_DELAY_SECONDS,
        banter_delay_seconds: float = settings.PROACTIVE_BANTER_DELAY_SECONDS,
        velocity_window_seconds: int = settings.PROACTIVE_VELOCITY_WINDOW_SECONDS,
        velocity_msg_threshold: int = settings.PROACTIVE_VELOCITY_MSG_THRESHOLD,
        velocity_user_threshold: int = settings.PROACTIVE_VELOCITY_USER_THRESHOLD,
        memory_keywords_regex: str | None = settings.PROACTIVE_MEMORY_KEYWORDS_REGEX,
        help_question_regex: str | None = settings.PROACTIVE_HELP_QUESTION_REGEX,
        flag_regex: str | None = settings.PROACTIVE_FLAG_REGEX,
        extreme_assertion_regex: str | None = settings.PROACTIVE_EXTREME_ASSERTION_REGEX,
    ):
        self.state = state_manager
        self.utility_delay_seconds = utility_delay_seconds
        self.banter_delay_seconds = banter_delay_seconds
        self.velocity_window_seconds = velocity_window_seconds
        self.velocity_msg_threshold = velocity_msg_threshold
        self.velocity_user_threshold = velocity_user_threshold

        # 编译意图正则（支持全局配置覆盖）
        self.memory_pattern = _compile_regex(memory_keywords_regex, DEFAULT_MEMORY_KEYWORDS_REGEX)
        self.help_pattern = _compile_regex(help_question_regex, DEFAULT_HELP_QUESTION_REGEX)
        self.flag_pattern = _compile_regex(flag_regex, DEFAULT_FLAG_REGEX)
        self.assertion_pattern = _compile_regex(extreme_assertion_regex, DEFAULT_EXTREME_ASSERTION_REGEX)

    def is_eligible_message(
        self,
        text: str | None,
        is_bot: bool,
        is_invocation: bool = False,
    ) -> bool:
        """基础消息过滤：过滤短文本、命令、Bot 消息及已被主动艾特调用的消息"""
        if is_bot or not text or is_invocation:
            return False
        cleaned = text.strip()
        # 排除命令与极端短文本
        if cleaned.startswith("/") or len(cleaned) < 4:
            return False
        return True

    async def scan(
        self,
        chat_id: int,
        message_id: int,
        user_id: int,
        text: str,
        proactive_mode: str = "all",
    ) -> RadarScanResult:
        """扫描输入消息并结合群聊热度指标，返回雷达命中结果"""
        cleaned_text = text.strip()

        allow_utility = proactive_mode in ("all", "utility_only")
        allow_banter = proactive_mode in ("all", "banter_only")

        # 1. 优先扫描 Track A: 记忆追溯 (群聊核心记忆资产)
        if allow_utility and self.memory_pattern.search(cleaned_text):
            return RadarScanResult(
                matched=True,
                track="utility",
                sub_type="memory",
                delay_seconds=self.utility_delay_seconds,
                reason="命中群聊历史记忆追溯关键词",
            )

        # 2. 扫描 Track B: 戏剧性立誓与打脸 Flag (若允许幽默)
        if allow_banter and self.flag_pattern.search(cleaned_text):
            return RadarScanResult(
                matched=True,
                track="banter",
                sub_type="flag",
                delay_seconds=self.banter_delay_seconds,
                reason="命中立誓与立Flag句式",
            )

        # 3. 扫描 Track B: 极端断言/真香预警
        if allow_banter and self.assertion_pattern.search(cleaned_text):
            return RadarScanResult(
                matched=True,
                track="banter",
                sub_type="assertion",
                delay_seconds=self.banter_delay_seconds,
                reason="命中极端观点断言",
            )

        # 4. 扫描 Track A: 普通求助疑问句
        if allow_utility:
            has_question_mark = "?" in cleaned_text or "？" in cleaned_text
            has_help_pattern = bool(self.help_pattern.search(cleaned_text))
            if has_question_mark and has_help_pattern:
                return RadarScanResult(
                    matched=True,
                    track="utility",
                    sub_type="question",
                    delay_seconds=self.utility_delay_seconds,
                    reason="命中求助疑问句",
                )

        # 5. 扫描 Track B: 群聊热度突增 (Velocity Radar)
        if allow_banter:
            msg_count, user_count = await self.state.get_recent_velocity_stats(
                chat_id=chat_id,
                window_seconds=self.velocity_window_seconds,
            )
            if (
                msg_count >= self.velocity_msg_threshold
                and user_count >= self.velocity_user_threshold
            ):
                return RadarScanResult(
                    matched=True,
                    track="banter",
                    sub_type="hot_velocity",
                    delay_seconds=self.banter_delay_seconds,
                    reason=f"群聊热度突增 ({msg_count}条消息/{user_count}人参与)",
                )

        return RadarScanResult(matched=False)
