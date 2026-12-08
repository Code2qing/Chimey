"""Telegram 聊天动作状态（typing / record_voice）保活通用辅助。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiogram.exceptions import TelegramRetryAfter

logger = logging.getLogger("memoflow.typing")

CHAT_ACTION_INTERVAL_SECONDS = 4.5
CHAT_ACTION_MAX_RETRY_AFTER = 30.0
CHAT_ACTION_RETRY_BUFFER_SECONDS = 0.5

_ACTION_PRIORITY: dict[str, int] = {
    "record_voice": 2,
    "upload_voice": 2,
    "typing": 1,
}


class _ChatActionController:
    """单个 (bot_id, chat_id) 共享的状态保活控制器（引用计数复用）。"""

    def __init__(
        self,
        *,
        key: tuple[int, str],
        bot: Any,
        chat_id: int | str,
        loop: asyncio.AbstractEventLoop,
        interval: float = CHAT_ACTION_INTERVAL_SECONDS,
    ) -> None:
        self.key = key
        self.bot = bot
        self.chat_id = chat_id
        self.loop = loop
        self.interval = interval
        # token -> (bot, action)，保留各持有者关联的 bot 引用，防止个别句柄退出导致 bot 失效
        self.holders: dict[object, tuple[Any, str]] = {}
        self.wake_event = asyncio.Event()
        self.stopped_event = asyncio.Event()
        self.runner_task: asyncio.Task[None] | None = None

    def is_reusable(self, current_loop: asyncio.AbstractEventLoop) -> bool:
        """检查控制器是否仍绑定在当前事件循环且未终止。"""
        if self.loop is not current_loop or self.stopped_event.is_set():
            return False
        if self.runner_task is not None and self.runner_task.done():
            return False
        return True

    def current_action(self) -> str:
        """返回当前优先级最高的动作（record_voice 优先于 typing，同优先级保持先入稳定）。"""
        if not self.holders:
            return "typing"
        best_action = "typing"
        best_priority = -1
        for _holder_bot, action in self.holders.values():
            prio = _ACTION_PRIORITY.get(action, 1)
            if prio > best_priority:
                best_priority = prio
                best_action = action
        return best_action

    def _active_bot(self) -> Any:
        if not self.holders:
            return self.bot
        # 取首个活跃持有者关联的 bot（通常同 bot_id 指向同一实例）
        return next(iter(self.holders.values()))[0]

    def add_holder(self, token: object, bot: Any, action: str) -> None:
        prev_action = self.current_action() if self.holders else None
        self.holders[token] = (bot, action)
        self.bot = self._active_bot()
        if self.runner_task is None or self.runner_task.done():
            self.runner_task = asyncio.create_task(self._run())
        elif prev_action is not None and self.current_action() != prev_action:
            self.wake_event.set()

    def remove_holder(self, token: object) -> bool:
        """移除一个持有者；若动作降级/切换则唤醒刷新，返回是否已无持有者。"""
        prev_action = self.current_action() if self.holders else None
        self.holders.pop(token, None)
        if not self.holders:
            return True
        self.bot = self._active_bot()
        if prev_action is not None and self.current_action() != prev_action:
            self.wake_event.set()
        return False

    async def _run(self) -> None:
        try:
            while self.holders:
                self.wake_event.clear()
                action = self.current_action()
                bot = self._active_bot()
                try:
                    await bot.send_chat_action(chat_id=self.chat_id, action=action)
                except asyncio.CancelledError:
                    raise
                except TelegramRetryAfter as exc:
                    retry_after = max(0.0, float(exc.retry_after))
                    if retry_after > CHAT_ACTION_MAX_RETRY_AFTER:
                        logger.warning(
                            "chat_action=%s 触发 429 限流 (chat=%s, retry_after=%ss > %.0fs)，终止本轮保活",
                            action,
                            self.chat_id,
                            exc.retry_after,
                            CHAT_ACTION_MAX_RETRY_AFTER,
                        )
                        break
                    wait_sec = retry_after + CHAT_ACTION_RETRY_BUFFER_SECONDS
                    logger.warning(
                        "chat_action=%s 触发 429 限流 (chat=%s, retry_after=%ss)，独立退避 %.1fs 后继续",
                        action,
                        self.chat_id,
                        exc.retry_after,
                        wait_sec,
                    )
                    await asyncio.sleep(wait_sec)
                    continue
                except Exception as exc:
                    logger.debug("chat_action=%s 保活提前结束 (chat=%s): %s", action, self.chat_id, exc)
                    break

                try:
                    await asyncio.wait_for(self.wake_event.wait(), timeout=self.interval)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            pass
        finally:
            if _controllers.get(self.key) is self:
                _controllers.pop(self.key, None)
            self.stopped_event.set()


_controllers: dict[tuple[int, str], _ChatActionController] = {}


def _make_controller_key(bot: Any, chat_id: int | str) -> tuple[int, str]:
    bot_id = getattr(bot, "id", None)
    scoped_bot_id = bot_id if isinstance(bot_id, int) and not isinstance(bot_id, bool) else id(bot)
    return (scoped_bot_id, str(chat_id))


async def _release_holder(
    key: tuple[int, str],
    controller: _ChatActionController,
    token: object,
) -> None:
    is_empty = controller.remove_holder(token)
    if not is_empty:
        return
    if _controllers.get(key) is controller:
        _controllers.pop(key, None)
    runner = controller.runner_task
    if runner is not None and not runner.done():
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
        except Exception as exc:
            logger.debug("停止共享状态保活协程时忽略异常: %s", exc)


async def keep_chat_action_alive(bot: Any, chat_id: int, action: str = "typing") -> None:
    """按 (bot_id, chat_id) 引用计数复用保活协程，每 4.5 秒向 Telegram 发送一次 chat_action。

    - 同群并发问答共享同一条保活循环，避免重复刷 sendChatAction；
    - 同时存在 typing 与 record_voice 时优先展示 record_voice；
    - 自身命中 429 时记录 WARNING 并独立退避，绝不干扰主回复发送链路。
    """
    loop = asyncio.get_running_loop()
    key = _make_controller_key(bot, chat_id)
    controller = _controllers.get(key)
    if controller is None or not controller.is_reusable(loop):
        controller = _ChatActionController(
            key=key,
            bot=bot,
            chat_id=chat_id,
            loop=loop,
            interval=CHAT_ACTION_INTERVAL_SECONDS,
        )
        _controllers[key] = controller

    token = object()
    controller.add_holder(token, bot, action)
    try:
        await controller.stopped_event.wait()
    finally:
        await _release_holder(key, controller, token)


async def keep_typing_alive(bot: Any, chat_id: int) -> None:
    """按 (bot_id, chat_id) 复用保活循环，维持输入状态动画。"""
    await keep_chat_action_alive(bot, chat_id, action="typing")


async def stop_typing_task(typing_task: asyncio.Task[Any]) -> None:
    """取消并等待状态保活协程退出（吞掉自身取消与非取消异常，但保留调用方外部取消）。"""
    typing_task.cancel()
    try:
        await typing_task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling() > 0:
            raise
    except Exception as exc:
        logger.debug("停止状态保活协程时忽略异常: %s", exc)
