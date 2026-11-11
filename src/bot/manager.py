import asyncio
import logging
from collections.abc import Sequence

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.bot.commands import setup_bot_commands
from src.db.models import BotAccount
from src.db.repositories.bot import BotRepository
from src.db.repositories.bot import bot_repo as default_bot_repo
from src.services.llm_config import (
    LLMConfigError,
    LLMConfigValidationError,
    decrypt_api_key,
    encrypt_api_key,
)

logger = logging.getLogger("memoflow.bot.manager")


def extract_bot_id_from_token(token: str) -> int | None:
    """从 Telegram Bot Token 中快速解析 bot_id (Token 规范为 <bot_id>:<secret>)"""
    parts = token.strip().split(":", 1)
    return int(parts[0]) if parts[0].isdigit() else None


class BotManager:
    """管理系统内所有 Telegram Bot 实例的生命周期、注册与反查中心"""

    def __init__(self, repository: BotRepository | None = None) -> None:
        self.repo = repository or default_bot_repo
        self._bots: dict[int, Bot] = {}
        self._identities: dict[int, str] = {}
        self._inactive_bot_ids: set[int] = set()
        self._default_bot_id: int | None = None
        self._lock = asyncio.Lock()

    @staticmethod
    def create_bot(token: str) -> Bot:
        """根据 Token 创建统一默认配置的 Bot 客户端实例"""
        return Bot(token=token.strip(), default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    def get_bot(self, bot_id: int | None = None) -> Bot | None:
        """根据 bot_id 获取 Bot 实例；缺省时返回默认主控 Bot 或首个可用活跃 Bot"""
        if bot_id and bot_id in self._bots and bot_id not in self._inactive_bot_ids:
            return self._bots[bot_id]
        if (
            self._default_bot_id
            and self._default_bot_id in self._bots
            and self._default_bot_id not in self._inactive_bot_ids
        ):
            return self._bots[self._default_bot_id]
        active_bots = [b for bid, b in self._bots.items() if bid not in self._inactive_bot_ids]
        return active_bots[0] if active_bots else None

    def get_all_bots(self) -> list[Bot]:
        """获取当前内存中所有已挂载的 Bot 客户端实例"""
        return list(self._bots.values())

    def get_active_bot_ids(self) -> list[int]:
        """获取所有在线活跃 Bot 的 ID 列表"""
        return [bid for bid in self._bots if bid not in self._inactive_bot_ids]

    def set_bot_active(self, bot_id: int, is_active: bool) -> None:
        """动态更新机器人的内存激活调度状态"""
        if is_active:
            self._inactive_bot_ids.discard(bot_id)
        else:
            self._inactive_bot_ids.add(bot_id)

    def is_bot_active(self, bot_id: int) -> bool:
        """判定指定 bot_id 是否处于已挂载且未被停用的运行状态"""
        if bot_id in self._inactive_bot_ids:
            return False
        if not self._bots:
            return True
        return bot_id in self._bots

    def set_default_bot_id(self, bot_id: int) -> None:
        """同步更新内存全局默认主控 Bot ID"""
        self._default_bot_id = bot_id

    def get_bot_username(self, bot_id: int) -> str:
        """获取指定 Bot 的小写 username (不带 @)"""
        return self._identities.get(bot_id, "")

    def is_known_bot(self, user_id: int) -> bool:
        """O(1) 判定指定 user_id 是否为系统内纳管的任一机器人"""
        return user_id in self._identities

    def register_bot_instance(
        self, bot: Bot, bot_id: int, username: str, is_default: bool = False
    ) -> None:
        """将校验通过的 Bot 实例注册到内存字典中"""
        self._bots[bot_id] = bot
        self._identities[bot_id] = (username or "").lower()
        self._inactive_bot_ids.discard(bot_id)
        if is_default or self._default_bot_id is None:
            self._default_bot_id = bot_id

    async def _load_from_db(self, session: AsyncSession) -> set[int]:
        """从数据库读取所有已登记的 Bot，仅挂载激活状态的 Bot 并返回已知 ID 集合"""
        accounts = await self.repo.list_all_bots(session)
        known_ids: set[int] = set()
        for acc in accounts:
            if not acc.token_enc:
                continue
            known_ids.add(acc.bot_id)
            if not acc.is_active:
                self._inactive_bot_ids.add(acc.bot_id)
                continue
            try:
                token = decrypt_api_key(acc.token_enc)
                bot = self.create_bot(token)
                me = await bot.get_me()
                self.register_bot_instance(bot, me.id, me.username or "", acc.is_default)
            except Exception as e:
                logger.error("Failed to mount bot account %s (%s): %s", acc.bot_id, acc.username, e)
        return known_ids

    async def _sync_fallback_token(
        self, token: str, session_factory: async_sessionmaker | None
    ) -> None:
        """校验并注册单个环境变量回退 Token，必要时同步至数据库"""
        bot = self.create_bot(token)
        try:
            me = await bot.get_me()
            if me.id in self._bots:
                await bot.session.close()
                return
            self.register_bot_instance(bot, me.id, me.username or "")
            await self._persist_token_if_possible(
                me.id, token, me.username, me.full_name, session_factory
            )
        except Exception as e:
            logger.error("Failed to initialize fallback bot token: %s", e)
            try:
                await bot.session.close()
            except Exception:
                pass

    async def _persist_token_if_possible(
        self,
        bot_id: int,
        token: str,
        username: str | None,
        display_name: str | None,
        session_factory: async_sessionmaker | None,
    ) -> None:
        """当加密配置就绪且 DB 会话可用时，持久化 fallback bot 至数据库"""
        if not session_factory:
            return
        try:
            token_enc = encrypt_api_key(token)
        except (LLMConfigValidationError, LLMConfigError):
            token_enc = ""
        try:
            async with session_factory() as session:
                existing = await self.repo.get_bot(session, bot_id)
                if existing is not None:
                    return
                is_first = len(self._bots) == 1
                await self.repo.upsert_bot(
                    session=session,
                    bot_id=bot_id,
                    token_enc=token_enc,
                    username=(username or "").lower(),
                    display_name=display_name or username or "Bot",
                    is_active=True,
                    is_default=is_first,
                )
                await session.commit()
        except Exception as e:
            logger.warning("Could not persist fallback bot %s to database: %s", bot_id, e)

    async def load_all(
        self,
        session_factory: async_sessionmaker | None = None,
        fallback_tokens: Sequence[str] | None = None,
    ) -> None:
        """从数据库与环境变量双源加载并注册所有 Bot 实例"""
        async with self._lock:
            known_db_bot_ids: set[int] = set()
            if session_factory:
                try:
                    async with session_factory() as session:
                        known_db_bot_ids = await self._load_from_db(session)
                except Exception as e:
                    logger.warning("Could not load bots from database: %s", e)

            for token in fallback_tokens or []:
                bid = extract_bot_id_from_token(token)
                if bid is not None and (bid in known_db_bot_ids or bid in self._bots):
                    continue
                await self._sync_fallback_token(token, session_factory)

    async def register_new_bot(
        self,
        session: AsyncSession,
        token: str,
        is_default: bool = False,
    ) -> BotAccount:
        """超管后台在线录入新 Bot：验活、加密持久化并挂载到当前内存池"""
        bot = self.create_bot(token)
        try:
            me = await bot.get_me()
        except Exception:
            try:
                await bot.session.close()
            except Exception:
                pass
            raise

        if me.id in self._bots:
            try:
                await bot.session.close()
            except Exception:
                pass
            raise ValueError(f"机器人 @{me.username} (ID: {me.id}) 已经在管理列表中，请勿重复添加。")

        token_enc = encrypt_api_key(token)
        clean_user = (me.username or "").lower()
        disp_name = me.full_name or me.username or f"Bot_{me.id}"

        async with self._lock:
            await self.repo.upsert_bot(
                session=session,
                bot_id=me.id,
                token_enc=token_enc,
                username=clean_user,
                display_name=disp_name,
                is_active=True,
                is_default=is_default,
            )
            await session.commit()
            self.register_bot_instance(bot, me.id, clean_user, is_default)
            await setup_bot_commands(bot)

        acc = await self.repo.get_bot(session, me.id)
        if acc is None:
            raise RuntimeError(f"Bot {me.id} registered but failed to reload from DB")
        return acc

    async def setup_all_commands(self) -> None:
        """为所有在线活跃的 Bot 注册 Telegram 命令菜单"""
        for bot in self._bots.values():
            try:
                await setup_bot_commands(bot)
            except Exception as e:
                logger.warning("Failed to setup commands for bot: %s", e)

    async def close_all(self) -> None:
        """优雅关闭所有活跃 Bot 的网络会话"""
        async with self._lock:
            tasks = [bot.session.close() for bot in self._bots.values() if bot.session]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._bots.clear()
            self._identities.clear()
            self._inactive_bot_ids.clear()
            self._default_bot_id = None
            logger.info("All Bot sessions have been closed.")


# 全局单例管理器
bot_manager = BotManager()
