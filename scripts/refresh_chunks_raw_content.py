"""dialogue_chunks.raw_content 格式轻量化数据刷新与迁移脚本

用于将存量会话分块（dialogue_chunks 表）中的 raw_content 字段就地刷新为包含 [message_id: ...] 的新规范格式。
无需重新调用 Embedding API，零额外成本，秒级完成历史切片格式统一。

使用方式：
    1. 刷新所有群组的存量分块：
       uv run python scripts/refresh_chunks_raw_content.py
    2. 仅刷新特定群组：
       uv run python scripts/refresh_chunks_raw_content.py --chat-id -1001234567890
    3. 预演演练（预览刷新效果，不实际写入数据库）：
       uv run python scripts/refresh_chunks_raw_content.py --dry-run
    4. 强制全量覆盖刷新（哪怕已经带有 [message_id: 也重新按原始消息生成）：
       uv run python scripts/refresh_chunks_raw_content.py --force
"""

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from src.db.models import Chat, DialogueChunk, Message  # noqa: E402
from src.db.session import async_session_factory  # noqa: E402
from src.services.global_config import get_global_config, global_config_store  # noqa: E402
from src.services.global_config_specs import DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH  # noqa: E402
from src.utils.timezone import format_datetime_for_chat  # noqa: E402
from src.utils.tokenizer import tokenize_messages_for_search  # noqa: E402

# 强制开启标准输出行缓冲
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("memoflow.refresh_chunks")

MAX_SINGLE_MESSAGE_LENGTH = DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH


class GracefulInterruptHandler:
    """捕获中断信号 (SIGINT / SIGTERM) 以平滑退出"""

    def __init__(self) -> None:
        self.stop_requested = False
        try:
            signal.signal(signal.SIGINT, self._handle_signal)
            signal.signal(signal.SIGTERM, self._handle_signal)
        except (ValueError, AttributeError):
            pass

    def _handle_signal(self, signum: int, frame: Any) -> None:
        if not self.stop_requested:
            self.stop_requested = True
            print("\n⏸️ [暂停信号] 收到中断请求 (Ctrl+C / SIGTERM)，正在安全完成当前批次后退出...")
        else:
            print("\n⚠️ 再次收到中断，强制退出！")
            sys.exit(1)


interrupt_handler = GracefulInterruptHandler()


def format_chunk_messages(
    messages: Sequence[Message],
    timezone_str: str = "Asia/Shanghai",
    max_single_message_length: int | None = None,
) -> str:
    """按最新全局规范组装分块的 raw_content 文本"""
    max_len = (
        get_global_config().chunker_single_message_max_length
        if max_single_message_length is None
        else max_single_message_length
    )
    content_lines: list[str] = []
    for m in messages:
        txt = m.text or ""
        if max_len > 0 and len(txt) > max_len:
            txt = txt[:max_len] + "...[已截断]"

        time_str = format_datetime_for_chat(m.created_at, timezone_str)
        speaker = m.full_name or m.username or "Unknown"
        reply_prefix = (
            f" [reply_to: {m.reply_to_message_id}]"
            if m.reply_to_message_id
            else ""
        )
        content_lines.append(
            f"[message_id: {m.message_id}]{reply_prefix} [{time_str}] {speaker}: {txt}"
        )

    return "\n".join(content_lines)


async def get_chat_timezone(session: AsyncSession, chat_id: int, cache: dict[int, str]) -> str:
    """获取指定群组的时区配置（带内存缓存）"""
    if chat_id in cache:
        return cache[chat_id]

    stmt = select(Chat.timezone).where(Chat.chat_id == chat_id)
    tz = (await session.execute(stmt)).scalar_one_or_none()
    resolved_tz = tz or "Asia/Shanghai"
    cache[chat_id] = resolved_tz
    return resolved_tz


async def refresh_chunks(
    chat_id: int | None = None,
    batch_size: int = 100,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, int]:
    """批量刷新 dialogue_chunks 表中的 raw_content 字段"""
    timezone_cache: dict[int, str] = {}
    stats = {
        "total_scanned": 0,
        "updated": 0,
        "skipped": 0,
        "missing_messages": 0,
    }

    async with async_session_factory() as session:
        # 统计待扫描总数
        count_stmt = select(func.count(DialogueChunk.id))
        if chat_id is not None:
            count_stmt = count_stmt.where(DialogueChunk.chat_id == chat_id)
        total_chunks = (await session.execute(count_stmt)).scalar() or 0

    mode_hint = "【预演演练模式 (DRY RUN)】" if dry_run else "【真实更新模式】"
    chat_hint = f"群组 ID: {chat_id}" if chat_id else "所有群组"
    print(f"\n🚀 开始执行分块 raw_content 数据刷新 {mode_hint}")
    print(f"📊 范围: {chat_hint} | 待检查分块总数: {total_chunks} | 批次大小: {batch_size}\n")

    if total_chunks == 0:
        print("💡 没有找到需要处理的分块记录。")
        return stats

    last_id = 0

    while True:
        if interrupt_handler.stop_requested:
            print("\n⏸️ 任务已平滑暂停。")
            break

        async with async_session_factory() as session:
            # 使用基于 ID 的 Keyset 分页，性能极致且无并发偏移问题
            chunk_stmt = (
                select(DialogueChunk)
                .where(DialogueChunk.id > last_id)
                .order_by(DialogueChunk.id.asc())
                .limit(batch_size)
            )
            if chat_id is not None:
                chunk_stmt = chunk_stmt.where(DialogueChunk.chat_id == chat_id)

            chunks = (await session.execute(chunk_stmt)).scalars().all()
            if not chunks:
                break

            for chunk in chunks:
                last_id = chunk.id
                stats["total_scanned"] += 1

                # 若未开启 force，且已经包含 [message_id: 格式，说明已升级过，直接跳过
                if not force and chunk.raw_content.startswith("[message_id:"):
                    stats["skipped"] += 1
                    continue

                # 查询对应的原始消息记录
                msg_stmt = (
                    select(Message)
                    .where(
                        Message.chat_id == chunk.chat_id,
                        Message.message_id >= chunk.start_message_id,
                        Message.message_id <= chunk.end_message_id,
                    )
                    .order_by(Message.created_at.asc(), Message.message_id.asc())
                )
                messages = (await session.execute(msg_stmt)).scalars().all()

                if not messages:
                    stats["missing_messages"] += 1
                    continue

                tz_str = await get_chat_timezone(session, chunk.chat_id, timezone_cache)
                max_msg_len = get_global_config().chunker_single_message_max_length
                new_raw_content = format_chunk_messages(
                    messages, tz_str, max_single_message_length=max_msg_len
                )

                chunk.raw_content = new_raw_content
                chunk.search_text = tokenize_messages_for_search(
                    messages, max_message_length=max_msg_len
                )
                stats["updated"] += 1

                if dry_run and stats["updated"] == 1:
                    print("--- [Dry Run 样例预览] Chunk ID:", chunk.id, "---")
                    sample_preview = "\n".join(new_raw_content.splitlines()[:3])
                    print(sample_preview)
                    if len(new_raw_content.splitlines()) > 3:
                        print("... (其余消息省略)")
                    print("----------------------------------------\n")

            if not dry_run:
                await session.commit()

            processed = stats["total_scanned"]
            pct = (processed / total_chunks * 100) if total_chunks else 100
            print(
                f"\r⏳ 进度: {processed}/{total_chunks} ({pct:.1f}%) | "
                f"已更新: {stats['updated']} | 跳过: {stats['skipped']} | "
                f"无源消息: {stats['missing_messages']}",
                end="",
                flush=True,
            )

    print("\n\n" + "=" * 50)
    print("🎉 分块 raw_content 刷新处理完毕！")
    print(f"  - 扫描分块总数: {stats['total_scanned']}")
    print(f"  - 成功更新数量: {stats['updated']}" + (" (未实际写入)" if dry_run else ""))
    print(f"  - 保持原样跳过: {stats['skipped']}")
    print(f"  - 缺少源消息数: {stats['missing_messages']}")
    print("=" * 50 + "\n")

    return stats


def main() -> None:
    parser = argparse.ArgumentParser(
        description="将存量 dialogue_chunks.raw_content 格式原地刷新为携带 [message_id: ...] 的规范格式"
    )
    parser.add_argument("--chat-id", type=int, default=None, help="仅刷新特定 chat_id 的群组分块")
    parser.add_argument("--batch-size", type=int, default=100, help="每批次处理的分块数量 (默认 100)")
    parser.add_argument("--dry-run", action="store_true", help="演练预览模式，不实际修改数据库")
    parser.add_argument("--force", action="store_true", help="强制覆盖刷新已包含 [message_id: 的分块")

    args = parser.parse_args()

    async def _runner() -> None:
        await global_config_store.load(async_session_factory)
        await refresh_chunks(
            chat_id=args.chat_id,
            batch_size=args.batch_size,
            dry_run=args.dry_run,
            force=args.force,
        )

    asyncio.run(_runner())


if __name__ == "__main__":
    main()
