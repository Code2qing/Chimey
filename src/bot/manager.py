import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode

from src.bot.commands import setup_bot_commands
from src.bot.request_middlewares import TelegramFloodRetryMiddleware
from src.i18n import t

logger = logging.getLogger("chimey.bot.manager")


@dataclass(frozen=True, slots=True)
class BotInfo:
    """运行期已加载 Telegram Bot 的只读身份信息。"""

    bot_id: int
    username: str
    display_name: str


def extract_bot_id_from_token(token: str) -> int | None:
    """从 Telegram Bot Token 中快速解析 bot_id（Token 规范为 <bot_id>:<secret>）。"""
    parts = token.strip().split(":", 1)
    if len(parts) == 2 and parts[0].isascii() and parts[0].isdigit() and bool(parts[1].strip()):
        return int(parts[0])
    return None


class BotManager:
    """管理系统内所有由 .env 声明的 Telegram Bot 实例的生命周期与身份查询。"""

    def __init__(self) -> None:
        self._bots: dict[int, Bot] = {}
        self._infos: dict[int, BotInfo] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def create_bot(token: str) -> Bot:
        """根据 Token 创建统一默认配置的 Bot 客户端实例（内置 429 退避重试中间件）。"""
        session = AiohttpSession()
        session.middleware(TelegramFloodRetryMiddleware())
        return Bot(
            token=token.strip(),
            session=session,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )

    @staticmethod
    async def _safe_close_bot(bot: Bot) -> None:
        try:
            await bot.session.close()
        except Exception:
            pass

    def register_bot_instance(
        self,
        bot: Bot,
        bot_id: int,
        username: str,
        display_name: str = "",
    ) -> None:
        """将校验通过的 Bot 实例与身份元数据注册到内存池。"""
        clean_username = (username or "").lower()
        clean_name = display_name.strip() if display_name else (username or f"Bot {bot_id}")
        self._bots[bot_id] = bot
        self._infos[bot_id] = BotInfo(
            bot_id=bot_id,
            username=clean_username,
            display_name=clean_name,
        )

    def get_bot(self, bot_id: int | None = None) -> Bot | None:
        """精确获取指定 bot_id 的 Bot 实例（不在线返回 None）；未指定时返回首个已加载 Bot。"""
        if bot_id is not None:
            return self._bots.get(bot_id)
        return next(iter(self._bots.values()), None)

    def get_all_bots(self) -> list[Bot]:
        """获取当前内存中所有已加载的 Bot 客户端实例。"""
        return list(self._bots.values())

    def get_bot_info(self, bot_id: int) -> BotInfo | None:
        """获取指定 Bot 的身份元数据。"""
        return self._infos.get(bot_id)

    def list_bot_infos(self) -> list[BotInfo]:
        """按加载顺序返回所有在线 Bot 的身份元数据列表。"""
        return list(self._infos.values())

    def get_active_bot_ids(self) -> list[int]:
        """获取所有在线 Bot 的 ID 列表。"""
        return list(self._bots.keys())

    def get_active_bot_usernames(self) -> list[str]:
        """获取所有在线机器人的小写用户名列表（过滤空值）。"""
        return [info.username for info in self._infos.values() if info.username]

    def get_known_usernames(self) -> list[str]:
        """返回所有已加载机器人的小写用户名列表（过滤空值）。"""
        return self.get_active_bot_usernames()

    def get_bot_username(self, bot_id: int) -> str:
        """获取指定 Bot 的小写 username（不带 @）。"""
        info = self._infos.get(bot_id)
        return info.username if info else ""

    def format_bot_label(self, bot_id: int | None, *, locale: str | None = None) -> str:
        """统一格式化群组负责 Bot 的可读展示标签。"""
        if bot_id is None:
            return t("adm.bots.label.unassigned", locale)
        info = self._infos.get(bot_id)
        if info is None:
            return t("adm.bots.label.offline", locale, bot_id=bot_id)
        return f"@{info.username}" if info.username else f"{info.display_name} ({bot_id})"

    def is_known_bot(self, user_id: int) -> bool:
        """O(1) 判定指定 user_id 是否为系统已加载的任一机器人。"""
        return user_id in self._bots

    def is_bot_active(self, bot_id: int) -> bool:
        """判定指定 bot_id 是否在线（内存池为空时兼容单测默认放行）。"""
        if not self._bots:
            return True
        return bot_id in self._bots

    async def _mount_token(self, token: str) -> None:
        """校验并挂载单个 Token，失败时安全关闭会话且不影响其他 Bot。"""
        clean_token = token.strip()
        if not clean_token:
            return
        parsed_id = extract_bot_id_from_token(clean_token)
        if parsed_id is not None and parsed_id in self._bots:
            return
        bot: Bot | None = None
        try:
            bot = self.create_bot(clean_token)
            me = await bot.me()
            if me.id in self._bots:
                await self._safe_close_bot(bot)
                return
            self.register_bot_instance(
                bot,
                bot_id=me.id,
                username=me.username or "",
                display_name=me.full_name or me.username or f"Bot {me.id}",
            )
        except Exception as exc:
            if bot is not None:
                await self._safe_close_bot(bot)
            logger.error("Failed to initialize bot token (id=%s): %s", parsed_id, exc)

    async def load_all(self, tokens: Sequence[str] | None = None) -> None:
        """从环境变量 Token 列表验活并加载所有可用 Bot 实例。"""
        async with self._lock:
            for token in tokens or []:
                await self._mount_token(token)

    async def setup_all_commands(self) -> None:
        """为所有在线 Bot 注册 Telegram 命令菜单。"""
        for bot in self._bots.values():
            try:
                await setup_bot_commands(bot)
            except Exception as exc:
                logger.warning("Failed to setup commands for bot: %s", exc)

    def reset(self) -> None:
        """同步重置内存状态（供单元测试隔离清理使用）。"""
        self._bots.clear()
        self._infos.clear()

    async def close_all(self) -> None:
        """优雅关闭所有在线 Bot 的网络会话。"""
        async with self._lock:
            tasks = [bot.session.close() for bot in self._bots.values() if bot.session]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self.reset()
            logger.info("All Bot sessions have been closed.")


# 全局单例管理器
bot_manager = BotManager()
