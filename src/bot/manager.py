import asyncio
import logging
from collections.abc import Sequence

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.bot.commands import setup_bot_commands
from src.db.models import BotAccount
from src.db.repositories.bot import BotRepository
from src.db.repositories.bot import bot_repo as default_bot_repo
from src.db.session import SessionFactory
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


async def resolve_bot_identity(bot: Bot) -> tuple[int, str]:
    """解析 `(bot_id, username_lower)`，优先命中 `bot_manager` 内存注册表，未命中则走 `bot.me()` 缓存。"""
    raw_id = getattr(bot, "id", None)
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        username = bot_manager.get_bot_username(raw_id)
        if username:
            return raw_id, username
    me = await bot.me()
    return me.id, (me.username or "").lower()


class BotManager:
    """管理系统内所有 Telegram Bot 实例的生命周期、注册与反查中心"""

    def __init__(self, repository: BotRepository = default_bot_repo) -> None:
        self.repo = repository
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

    def get_active_bot_usernames(self) -> list[str]:
        """获取所有在线活跃机器人的小写用户名列表（过滤空值）"""
        return [
            self._identities[bid]
            for bid in self._bots
            if bid not in self._inactive_bot_ids and self._identities.get(bid)
        ]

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

    def get_known_usernames(self) -> list[str]:
        """返回所有已纳管机器人的小写用户名列表（过滤空值）"""
        return [u for u in self._identities.values() if u]

    def register_bot_instance(
        self, bot: Bot, bot_id: int, username: str, is_default: bool = False
    ) -> None:
        """将校验通过的 Bot 实例注册到内存字典中"""
        self._bots[bot_id] = bot
        self._identities[bot_id] = (username or "").lower()
        self._inactive_bot_ids.discard(bot_id)
        if is_default or self._default_bot_id is None:
            self._default_bot_id = bot_id

    async def _fetch_db_accounts(
        self, session_factory: SessionFactory | async_sessionmaker
    ) -> list[BotAccount]:
        """在短只读会话内拉取数据库中所有纳管的 Bot 账号"""
        async with session_factory() as session:
            return await self.repo.list_all_bots(session)

    async def _mount_db_accounts(self, accounts: Sequence[BotAccount]) -> set[int]:
        """在无 DB 事务状态下校验并挂载数据库中的 Bot 实例"""
        known_ids: set[int] = set()
        for acc in accounts:
            if not acc.token_enc:
                continue
            known_ids.add(acc.bot_id)
            if not acc.is_active:
                self._inactive_bot_ids.add(acc.bot_id)
                continue
            bot: Bot | None = None
            try:
                token = decrypt_api_key(acc.token_enc)
                bot = self.create_bot(token)
                me = await bot.me()
                self.register_bot_instance(bot, me.id, me.username or "", acc.is_default)
            except Exception as e:
                if bot is not None:
                    await self._safe_close_bot(bot)
                logger.error("Failed to mount bot account %s (%s): %s", acc.bot_id, acc.username, e)
        return known_ids

    async def _sync_fallback_token(
        self, token: str, session_factory: SessionFactory | async_sessionmaker | None
    ) -> None:
        """校验并注册单个环境变量回退 Token，必要时同步至数据库"""
        bot = self.create_bot(token)
        try:
            me = await bot.me()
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
        session_factory: SessionFactory | async_sessionmaker | None,
    ) -> None:
        """当 DB 会话可用时，先只读检查再以独立写事务持久化 fallback bot"""
        if not session_factory:
            return
        try:
            token_enc = encrypt_api_key(token)
        except (LLMConfigValidationError, LLMConfigError):
            token_enc = ""
        try:
            async with session_factory() as session:
                if await self.repo.get_bot(session, bot_id) is not None:
                    return
            is_first = len(self._bots) == 1
            async with session_factory.begin() as session:
                await self.repo.upsert_bot(
                    session=session,
                    bot_id=bot_id,
                    token_enc=token_enc,
                    username=(username or "").lower(),
                    display_name=display_name or username or "Bot",
                    is_active=True,
                    is_default=is_first,
                )
        except Exception as e:
            logger.warning("Could not persist fallback bot %s to database: %s", bot_id, e)

    async def load_all(
        self,
        session_factory: SessionFactory | async_sessionmaker | None = None,
        fallback_tokens: Sequence[str] | None = None,
    ) -> None:
        """从数据库与环境变量双源加载并注册所有 Bot 实例"""
        async with self._lock:
            known_db_bot_ids: set[int] = set()
            if session_factory:
                try:
                    accounts = await self._fetch_db_accounts(session_factory)
                    known_db_bot_ids = await self._mount_db_accounts(accounts)
                except Exception as e:
                    logger.warning("Could not load bots from database: %s", e)

            for token in fallback_tokens or []:
                bid = extract_bot_id_from_token(token)
                if bid is not None and (bid in known_db_bot_ids or bid in self._bots):
                    continue
                await self._sync_fallback_token(token, session_factory)

    async def _verify_new_bot(self, token: str) -> tuple[Bot, object]:
        """验活新 Bot Token 并拦截重复添加"""
        bot = self.create_bot(token)
        try:
            me = await bot.me()
        except Exception:
            await self._safe_close_bot(bot)
            raise
        if me.id in self._bots:
            await self._safe_close_bot(bot)
            raise ValueError(f"机器人 @{me.username} (ID: {me.id}) 已经在管理列表中，请勿重复添加。")
        return bot, me

    @staticmethod
    async def _safe_close_bot(bot: Bot) -> None:
        try:
            await bot.session.close()
        except Exception:
            pass

    async def _save_new_bot_account(
        self,
        session_factory: SessionFactory | async_sessionmaker,
        bot_id: int,
        token: str,
        username: str,
        display_name: str,
        is_default: bool,
    ) -> BotAccount:
        """以独立短写事务落库并回读新 Bot 账号"""
        token_enc = encrypt_api_key(token)
        async with session_factory.begin() as session:
            await self.repo.upsert_bot(
                session=session,
                bot_id=bot_id,
                token_enc=token_enc,
                username=username,
                display_name=display_name,
                is_active=True,
                is_default=is_default,
            )
            acc = await self.repo.get_bot(session, bot_id)
        if acc is None:
            raise RuntimeError(f"Bot {bot_id} registered but failed to reload from DB")
        return acc

    async def register_new_bot(
        self,
        session_factory: SessionFactory | async_sessionmaker,
        token: str,
        is_default: bool = False,
    ) -> BotAccount:
        """超管后台在线录入新 Bot：验活、事务持久化、挂载内存池并配置菜单"""
        bot, me = await self._verify_new_bot(token)
        clean_user = (me.username or "").lower()
        disp_name = me.full_name or me.username or f"Bot_{me.id}"
        try:
            acc = await self._save_new_bot_account(
                session_factory, me.id, token, clean_user, disp_name, is_default
            )
        except Exception:
            await self._safe_close_bot(bot)
            raise
        async with self._lock:
            if me.id in self._bots:
                await self._safe_close_bot(bot)
                raise ValueError(
                    f"机器人 @{me.username} (ID: {me.id}) 已经在管理列表中，请勿重复添加。"
                )
            self.register_bot_instance(bot, me.id, clean_user, is_default)
        try:
            await setup_bot_commands(bot)
        except Exception as e:
            logger.warning("Registered bot %s but setup_bot_commands failed: %s", me.id, e)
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
