"""Telegram Desktop 导出的 JSON 聊天记录全量导入与切片工具

常用模式：
    1. 全量导入（入库 + 分块向量化）：
       uv run python scripts/import_history_json.py result.json
    2. 只入库不分块（快速落库原始消息）：
       uv run python scripts/import_history_json.py result.json --no-chunk
    3. 只分块不入库（跳过入库，直接对已有未分块消息或直接从 JSON 生成长期分块）：
       uv run python scripts/import_history_json.py result.json --only-chunk
       uv run python scripts/import_history_json.py --only-chunk --chat-id -1001234567890

暂停与断点续传特性：
    - 在运行过程中随时按 Ctrl + C 或执行 docker stop，脚本会优雅完成当前正在进行的批次，保存断点进度并安全退出。
    - 下次重新执行相同的命令，脚本会自动检测断点，无缝从上次暂停处继续，绝不重复写入已处理数据。
    - 如需从头完全重新开始，可附加 --fresh 参数忽略已有断点。
"""

import argparse
import asyncio
import json
import logging
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db.repositories import (
    chat_repo,
    chunk_repo,
    message_repo,
    user_repo,
)
from src.db.session import async_session_factory, probe_db_embedding_dimensions
from src.services.embedding import EmbeddingService
from src.services.global_config import get_global_config, global_config_store
from src.utils.timezone import format_datetime_for_chat, parse_iso_with_chat_timezone
from src.utils.tokenizer import tokenize_messages_for_search

# 强制开启 Python 标准输出无缓冲，确保在 Docker 容器及日志重定向中实时刷新
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

# 抑制过量的第三方日志输出，保证终端进度条美观
logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger("chimey.import")


class GracefulInterruptHandler:
    """捕获中断信号 (SIGINT / SIGTERM)，支持平滑暂停与保存进度"""

    def __init__(self):
        self.stop_requested = False
        try:
            signal.signal(signal.SIGINT, self._handle_signal)
            signal.signal(signal.SIGTERM, self._handle_signal)
        except (ValueError, AttributeError):
            # 在某些非主线程环境中忽略
            pass

    def _handle_signal(self, signum: int, frame: Any) -> None:
        if not self.stop_requested:
            self.stop_requested = True
            print("\n\n⏸️  [暂停信号] 收到中断请求 (Ctrl+C / SIGTERM)！")
            print("⏳ 正在安全提交当前批次事务并保存断点记录，请稍候...")
        else:
            print("\n⚠️ 再次收到中断，强制退出！")
            sys.exit(1)


# 全局中断处理器单例
interrupt_handler = GracefulInterruptHandler()


def get_checkpoint_path(chat_id: int) -> Path:
    """获取指定群组的断点文件路径"""
    safe_id = abs(chat_id)
    # 优先存放在 data/ 目录下（方便容器卷持久化）
    data_dir = Path("data")
    if data_dir.exists() and data_dir.is_dir():
        return data_dir / f".checkpoint_{safe_id}.json"
    return Path(f".checkpoint_{safe_id}.json")


def save_checkpoint(chat_id: int, state: dict[str, Any]) -> None:
    """保存断点状态"""
    try:
        cp_path = get_checkpoint_path(chat_id)
        state["updated_at"] = datetime.now(UTC).isoformat()
        with open(cp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"保存断点文件失败: {e}")


def load_checkpoint(chat_id: int) -> dict[str, Any] | None:
    """加载断点状态"""
    try:
        cp_path = get_checkpoint_path(chat_id)
        if cp_path.exists():
            with open(cp_path, encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logger.warning(f"读取断点文件失败: {e}")
    return None


def clear_checkpoint(chat_id: int) -> None:
    """清除断点状态"""
    try:
        cp_path = get_checkpoint_path(chat_id)
        if cp_path.exists():
            cp_path.unlink()
    except Exception as e:
        logger.warning(f"清除断点文件失败: {e}")


class ProgressBar:
    """平滑易读的终端进度条，支持速度与 ETA 预测（智能适配 TTY 终端与 Docker 日志）"""

    def __init__(self, total: int, prefix: str = "", unit: str = "it", length: int = 30, initial: int = 0):
        self.total = max(1, total)
        self.prefix = prefix
        self.unit = unit
        self.length = length
        self.start_time = time.time()
        self.last_update_time = self.start_time
        self.current = min(initial, self.total)
        self.processed_since_start = 0
        self.is_tty = sys.stdout.isatty()
        # 初始化时立即输出一行初始进度，让用户明确知晓任务已启动
        self._render(force=True)

    def _render(self, force: bool = False) -> None:
        now = time.time()
        elapsed = now - self.start_time
        speed = self.processed_since_start / elapsed if elapsed > 0 else 0
        remaining = (self.total - self.current) / speed if speed > 0 else 0

        percent = self.current / self.total * 100
        filled_len = int(self.length * self.current // self.total)
        bar = "=" * filled_len + (">" if filled_len < self.length else "")
        bar = bar.ljust(self.length)

        elapsed_str = self._format_seconds(elapsed)
        eta_str = self._format_seconds(remaining) if self.processed_since_start > 0 else "--:--"

        if self.is_tty:
            # 真实 TTY 终端使用 \r 原地无跳跃刷新
            output = (
                f"\r{self.prefix} [{bar}] {percent:5.1f}% "
                f"({self.current}/{self.total} {self.unit}) "
                f"[{elapsed_str}<{eta_str}, {speed:6.1f} {self.unit}/s]"
            )
            sys.stdout.write(output)
            sys.stdout.flush()
        else:
            # Docker 容器、后台 nohup 或日志管道，输出标准换行并强制 flush，避免缓冲阻塞
            if force or now - self.last_update_time >= 3.0 or self.current >= self.total:
                output = (
                    f"{self.prefix} [{bar}] {percent:5.1f}% "
                    f"({self.current}/{self.total} {self.unit}) "
                    f"[{elapsed_str}<{eta_str}, {speed:6.1f} {self.unit}/s]"
                )
                print(output, flush=True)
                self.last_update_time = now

    def update(self, delta: int = 1, current: int | None = None) -> None:
        if current is not None:
            delta_val = current - self.current
            self.current = current
        else:
            delta_val = delta
            self.current += delta

        self.processed_since_start += max(0, delta_val)
        self.current = min(self.current, self.total)
        self._render()

    def finish(self, message: str = "") -> None:
        elapsed = time.time() - self.start_time
        if self.is_tty:
            sys.stdout.write("\n")
            sys.stdout.flush()
        speed = self.processed_since_start / elapsed if elapsed > 0 else 0
        print(
            f"✨ {self.prefix} 完成！本次处理 {self.processed_since_start} {self.unit}，"
            f"耗时 {self._format_seconds(elapsed)} ({speed:.1f} {self.unit}/s) {message}",
            flush=True,
        )

    @staticmethod
    def _format_seconds(sec: float) -> str:
        s = int(sec)
        m, s = divmod(s, 60)
        h, m = divmod(m, 60)
        if h > 0:
            return f"{h:02d}:{m:02d}:{s:02d}"
        return f"{m:02d}:{s:02d}"


def extract_rich_text(raw_text: Any) -> str:
    """提取 Telegram 导出 JSON 中的文本或富文本段落"""
    if isinstance(raw_text, str):
        return raw_text
    if isinstance(raw_text, list):
        parts: list[str] = []
        for item in raw_text:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and "text" in item:
                parts.append(item["text"])
        return "".join(parts)
    return ""


def parse_telegram_message(
    item: dict[str, Any], chat_id: int, timezone_str: str = "Asia/Shanghai"
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """解析单条 Telegram 消息为 User 和 Message 实体字典"""
    if item.get("type") != "message":
        return None, None

    msg_id = item.get("id")
    if msg_id is None:
        return None, None

    # 解析发送者 user_id
    from_id_raw = str(item.get("from_id", ""))
    if from_id_raw.startswith("user"):
        user_id = int(from_id_raw[4:])
    elif from_id_raw.startswith("channel"):
        user_id = int(from_id_raw[7:])
    elif from_id_raw.isdigit():
        user_id = int(from_id_raw)
    else:
        user_id = 0

    if user_id == 0:
        return None, None

    full_name = item.get("from") or "Unknown"

    # 解析时间戳（优先使用精确的绝对 date_unixtime）
    if "date_unixtime" in item:
        try:
            created_at = datetime.fromtimestamp(int(item["date_unixtime"]), tz=UTC)
        except Exception:
            created_at = parse_iso_with_chat_timezone(item["date"], timezone_str)
    elif "date" in item:
        created_at = parse_iso_with_chat_timezone(item["date"], timezone_str)
    else:
        created_at = datetime.now(UTC)

    # 提取正文
    text_content = extract_rich_text(item.get("text", ""))

    # 多模态媒体类型与占位符提取
    media_type = "text"
    media_meta: dict[str, Any] = {}

    if item.get("photo"):
        media_type = "photo"
        text_content = text_content or "[图片]"
    elif item.get("media_type") == "voice_message":
        media_type = "voice"
        duration = item.get("duration_seconds")
        if duration:
            media_meta["duration_seconds"] = duration
        text_content = text_content or "[语音留言]"
    elif item.get("media_type") == "video_message":
        media_type = "video"
        text_content = text_content or "[视频留言]"
    elif item.get("media_type") == "sticker":
        media_type = "sticker"
        thumbnail = item.get("thumbnail")
        if thumbnail:
            media_meta["thumbnail"] = thumbnail
        text_content = text_content or "[贴纸表情]"
    elif item.get("file"):
        media_type = "document"
        file_name = item.get("file_name") or Path(item["file"]).name
        media_meta["file_name"] = file_name
        text_content = text_content or f"[文档: {file_name}]"

    reply_to_id = item.get("reply_to_message_id")

    user_record = {
        "user_id": user_id,
        "full_name": full_name,
        "username": None,
    }

    message_record = {
        "chat_id": chat_id,
        "message_id": int(msg_id),
        "user_id": user_id,
        "username": None,
        "full_name": full_name,
        "reply_to_message_id": int(reply_to_id) if reply_to_id else None,
        "text": text_content,
        "media_type": media_type,
        "media_meta": media_meta,
        "created_at": created_at,
        "is_bot": False,
        "is_self": False,
        "chunked": False,
    }

    return user_record, message_record


async def run_chunking_from_db(
    chat_id: int,
    batch_chunk_size: int = 25,
    timezone_str: str = "Asia/Shanghai",
    max_chunks: int | None = None,
    start_time: datetime | None = None,
    with_embedding: bool = False,
) -> int:
    """从数据库中读取未分块消息并执行批量切片（默认纯本地文本分块，可选 --with-embedding 同步向量化）"""
    embedding_service = EmbeddingService() if with_embedding else None

    if max_chunks is not None and max_chunks <= 0:
        print(f"⏸️ 指定的 --max-chunks={max_chunks}，跳过数据库分块。")
        return 0

    bounded_stats_limit = (
        max_chunks * batch_chunk_size
        if max_chunks is not None and max_chunks > 0
        else None
    )
    async with async_session_factory() as session:
        unchunked_total, _ = await message_repo.get_unchunked_stats(
            session, chat_id, start_time=start_time, max_count=bounded_stats_limit
        )

    if unchunked_total == 0:
        time_hint = f"（起始时间: {format_datetime_for_chat(start_time, timezone_str)} 之后）" if start_time else ""
        print(f"💡 数据库中群组 {chat_id} 没有未分块的历史消息{time_hint}。")
        return 0

    target_total = unchunked_total
    if max_chunks is not None:
        target_total = min(unchunked_total, max_chunks * batch_chunk_size)

    time_hint = f" (筛选时间 >= {format_datetime_for_chat(start_time, timezone_str)})" if start_time else ""
    mode_desc = "会话切片与向量化" if with_embedding else "纯文本会话切片（BM25 立即可用，向量由后台异步补齐）"
    print(f"\n🧠 开始对数据库中未分块消息执行{mode_desc}{time_hint} (待切片: {target_total} 条)...")
    progress = ProgressBar(
        total=target_total,
        prefix="[2/2] 数据库分块与向量化" if with_embedding else "[2/2] 数据库纯文本分块",
        unit="msg",
    )

    chunks_count = 0
    interrupted = False

    while True:
        # 检查是否请求了暂停
        if interrupt_handler.stop_requested:
            interrupted = True
            break

        if max_chunks is not None and chunks_count >= max_chunks:
            print(f"⏸️ 已达到指定的最大分块数量限制 ({max_chunks} 块)，停止后续切片。")
            break

        async with async_session_factory() as session:
            messages = await message_repo.get_unchunked_batch(
                session, chat_id, limit=batch_chunk_size, start_time=start_time
            )

        if not messages:
            break

        max_msg_len = get_global_config().chunker_single_message_max_length
        content_lines: list[str] = []
        msg_db_ids: list[int] = []
        for m in messages:
            msg_db_ids.append(m.id)
            txt = m.text or ""
            if max_msg_len > 0 and len(txt) > max_msg_len:
                txt = txt[:max_msg_len] + "...[已截断]"
            t_str = format_datetime_for_chat(m.created_at, timezone_str)
            reply_prefix = (
                f" [reply_to: {m.reply_to_message_id}]"
                if m.reply_to_message_id
                else ""
            )
            content_lines.append(
                f"[message_id: {m.message_id}]{reply_prefix} [{t_str}] {m.full_name}: {txt}"
            )

        raw_content = "\n".join(content_lines)
        search_text = tokenize_messages_for_search(messages, max_message_length=max_msg_len)
        embedding_vec = (
            await embedding_service.get_embedding(raw_content)
            if embedding_service is not None
            else None
        )
        participant_user_ids = list({m.user_id for m in messages})

        async with async_session_factory() as session:
            await chunk_repo.create_chunk(
                session=session,
                chat_id=chat_id,
                raw_content=raw_content,
                search_text=search_text,
                start_message_id=messages[0].message_id,
                end_message_id=messages[-1].message_id,
                start_time=messages[0].created_at,
                end_time=messages[-1].created_at,
                embedding=embedding_vec,
                participant_user_ids=participant_user_ids,
            )
            await message_repo.mark_messages_chunked(session, msg_db_ids)
            await session.commit()

        chunks_count += 1
        progress.update(len(messages))

    if interrupted:
        print(f"\n⏸️  [暂停成功] 向量化已安全挂起！本次共生成 {chunks_count} 个分块。")
        print("💡 数据库已安全固化当前状态，下次运行将自动从剩余消息无缝继续。")
    else:
        progress.finish(f"| 成功生成 {chunks_count} 个长期会话分块")

    return chunks_count


async def run_chunking_from_json(
    all_raw_messages: list[dict[str, Any]],
    chat_id: int,
    batch_chunk_size: int = 25,
    timezone_str: str = "Asia/Shanghai",
    max_chunks: int | None = None,
    start_index: int = 0,
    start_time: datetime | None = None,
    with_embedding: bool = False,
) -> int:
    """直接从 JSON 数据中提取切片（默认纯文本分块，可选 --with-embedding 同步生成向量）"""
    embedding_service = EmbeddingService() if with_embedding else None

    parsed_items: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for item in all_raw_messages:
        u, m = parse_telegram_message(item, chat_id, timezone_str)
        if u and m:
            if start_time is not None and m["created_at"] < start_time:
                continue
            parsed_items.append((u, m))

    if not parsed_items:
        time_hint = f"（起始时间: {format_datetime_for_chat(start_time, timezone_str)} 之后）" if start_time else ""
        print(f"💡 JSON 文件中未筛选到有效的待切片消息{time_hint}。")
        return 0

    total_msgs = len(parsed_items)
    target_total = total_msgs
    if max_chunks is not None:
        target_total = min(total_msgs, start_index + max_chunks * batch_chunk_size)

    time_hint = f" (筛选时间 >= {format_datetime_for_chat(start_time, timezone_str)})" if start_time else ""
    print(f"\n🧠 开始直接从 JSON 数据执行会话切片与向量化{time_hint} (从第 {start_index} 条消息开始，共 {target_total} 条)...")
    progress = ProgressBar(
        total=target_total,
        prefix="[只分块] JSON 直接分块与向量化",
        unit="msg",
        initial=start_index,
    )

    chunks_count = 0
    last_processed_idx = start_index
    interrupted = False

    for i in range(start_index, total_msgs, batch_chunk_size):
        if interrupt_handler.stop_requested:
            interrupted = True
            break

        if max_chunks is not None and chunks_count >= max_chunks:
            print(f"⏸️ 已达到指定的最大分块数量限制 ({max_chunks} 块)，停止后续切片。")
            break

        chunk_slice = parsed_items[i : i + batch_chunk_size]
        users_in_chunk = [u for u, _ in chunk_slice]
        msgs_in_chunk = [m for _, m in chunk_slice]

        max_msg_len = get_global_config().chunker_single_message_max_length
        content_lines: list[str] = []
        for m in msgs_in_chunk:
            txt = m["text"] or ""
            if max_msg_len > 0 and len(txt) > max_msg_len:
                txt = txt[:max_msg_len] + "...[已截断]"
            t_str = format_datetime_for_chat(m["created_at"], timezone_str)
            reply_prefix = (
                f" [reply_to: {m['reply_to_message_id']}]"
                if m.get("reply_to_message_id")
                else ""
            )
            content_lines.append(
                f"[message_id: {m['message_id']}]{reply_prefix} [{t_str}] {m['full_name']}: {txt}"
            )

        raw_content = "\n".join(content_lines)
        search_text = tokenize_messages_for_search(msgs_in_chunk, max_message_length=max_msg_len)
        embedding_vec = (
            await embedding_service.get_embedding(raw_content)
            if embedding_service is not None
            else None
        )
        participant_user_ids = list({m["user_id"] for m in msgs_in_chunk})

        async with async_session_factory() as session:
            await user_repo.upsert_users_batch(session, users_in_chunk)
            await chunk_repo.create_chunk(
                session=session,
                chat_id=chat_id,
                raw_content=raw_content,
                search_text=search_text,
                start_message_id=msgs_in_chunk[0]["message_id"],
                end_message_id=msgs_in_chunk[-1]["message_id"],
                start_time=msgs_in_chunk[0]["created_at"],
                end_time=msgs_in_chunk[-1]["created_at"],
                embedding=embedding_vec,
                participant_user_ids=participant_user_ids,
            )
            await session.commit()

        chunks_count += 1
        last_processed_idx = i + len(chunk_slice)
        progress.update(len(chunk_slice))

    if interrupted:
        save_checkpoint(chat_id, {"stage": "chunk_json", "last_index": last_processed_idx})
        print(f"\n⏸️  [暂停成功] JSON 切片已挂起！进度已记录至第 {last_processed_idx}/{total_msgs} 条消息。")
        print("💡 下次运行将自动从断点处继续切片。")
    else:
        clear_checkpoint(chat_id)
        progress.finish(f"| 成功生成 {chunks_count} 个长期会话分块（零原始消息落库）")

    return chunks_count


async def import_json_history(
    json_file_path: str | None = None,
    target_chat_id: int | None = None,
    batch_size: int = 500,
    enable_ingest: bool = True,
    enable_chunking: bool = True,
    chunk_size: int = 25,
    activate_chat: bool = True,
    max_chunks: int | None = None,
    fresh_start: bool = False,
    start_time: datetime | None = None,
    with_embedding: bool = False,
) -> None:
    data: dict[str, Any] = {}
    chat_title = "Telegram Group"
    chat_id = target_chat_id

    # 1. 若提供了 JSON 文件，先加载并解析基础元数据
    if json_file_path:
        path = Path(json_file_path)
        if not path.exists():
            print(f"❌ 错误: 文件不存在: {json_file_path}")
            sys.exit(1)

        print(f"📂 正在加载读取 JSON 文件: {path.name} ({path.stat().st_size / 1024 / 1024:.2f} MB)...")
        start_load = time.time()
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        print(f"✅ 文件加载完成，耗时 {time.time() - start_load:.2f} 秒")

        chat_title = data.get("name", chat_title)
        raw_id = data.get("id")

        if chat_id is None and raw_id is not None:
            raw_id_int = int(raw_id)
            chat_id = -int(f"100{raw_id_int}") if raw_id_int > 0 else raw_id_int

    # 2. 如果未提供 JSON 文件，尝试自动推导或使用 target_chat_id
    if chat_id is None:
        async with async_session_factory() as session:
            unchunked_ids = await message_repo.get_unchunked_chat_ids(session)
        if len(unchunked_ids) == 1:
            chat_id = unchunked_ids[0]
            print(f"🔍 自动检测到数据库中唯一包含未分块消息的群组: {chat_id}")
        else:
            print("❌ 错误: 无法确定目标群组 ID，请通过 --chat-id 参数手动指定目标群组 ID。")
            sys.exit(1)

    # 3. 确保群组在 chats 表中存在并标记激活
    async with async_session_factory() as session:
        await chat_repo.upsert_chats_batch(
            session,
            [{"chat_id": chat_id, "title": chat_title, "is_active": activate_chat}],
        )
        await session.commit()
        chat_rec = await chat_repo.get_chat(session, chat_id)
        tz = chat_rec.timezone if chat_rec else "Asia/Shanghai"

    # 读取并处理断点恢复状态
    checkpoint = load_checkpoint(chat_id) if not fresh_start else None
    if fresh_start and load_checkpoint(chat_id):
        clear_checkpoint(chat_id)
        print("🔄 已忽略历史断点记录，从头全新开始导入。")

    all_raw_messages = data.get("messages", [])
    total_raw_count = len(all_raw_messages)

    print("\n========================================================")
    print(f"  群组名称: {chat_title}")
    print(f"  群组 ID : {chat_id}")
    print(f"  原始消息入库: {'开启' if enable_ingest else '跳过 (只分块)'}")
    chunk_mode_label = (
        "跳过 (只入库)"
        if not enable_chunking
        else ("开启（同步计算向量）" if with_embedding else "开启（纯文本 BM25，向量由后台补齐）")
    )
    print(f"  会话切片模式: {chunk_mode_label}")
    if start_time is not None:
        utc_str = start_time.strftime("%Y-%m-%d %H:%M:%S UTC")
        local_str = format_datetime_for_chat(start_time, tz)
        print(f"  起始时间过滤: >= {local_str} (本地时区: {tz}) | 对应数据库绝对时间: {utc_str}")
    if checkpoint:
        print(f"  断点续传: 已激活 (上次暂停在第 {checkpoint.get('last_index', 0)} 条)")
    if max_chunks is not None:
        print(f"  切片上限限制: 最多 {max_chunks} 个分块")
    print("========================================================\n")

    # 4. 执行阶段 [1/2] 原始消息入库
    start_index = 0
    if checkpoint and checkpoint.get("stage") == "ingest":
        start_index = checkpoint.get("last_index", 0)

    if enable_ingest:
        if not all_raw_messages:
            print("❌ 错误: 没有可入库的消息数据，请检查 JSON 文件。")
            sys.exit(1)

        if start_index > 0:
            print(f"⏩ 自动跳过前 {start_index} 条已入库消息，从第 {start_index + 1} 条继续...")

        progress = ProgressBar(
            total=total_raw_count,
            prefix="[1/2] 原始消息入库",
            unit="msg",
            initial=start_index,
        )

        user_batch: list[dict[str, Any]] = []
        msg_batch: list[dict[str, Any]] = []
        valid_msg_count = 0
        current_idx = start_index
        interrupted = False

        for idx in range(start_index, total_raw_count):
            if interrupt_handler.stop_requested:
                interrupted = True
                break

            item = all_raw_messages[idx]
            user_record, msg_record = parse_telegram_message(item, chat_id, tz)
            if user_record and msg_record:
                user_batch.append(user_record)
                msg_batch.append(msg_record)
                valid_msg_count += 1

            current_idx = idx + 1

            if len(msg_batch) >= batch_size:
                async with async_session_factory() as session:
                    await user_repo.upsert_users_batch(session, user_batch)
                    await message_repo.bulk_insert_idempotent(session, msg_batch)
                    await session.commit()
                user_batch.clear()
                msg_batch.clear()
                # 记录安全保存的游标
                save_checkpoint(chat_id, {"stage": "ingest", "last_index": current_idx})

            progress.update(1)

        # 提交最后一批
        if msg_batch and not interrupt_handler.stop_requested:
            async with async_session_factory() as session:
                await user_repo.upsert_users_batch(session, user_batch)
                await message_repo.bulk_insert_idempotent(session, msg_batch)
                await session.commit()
            user_batch.clear()
            msg_batch.clear()
            current_idx = total_raw_count

        if interrupted:
            save_checkpoint(chat_id, {"stage": "ingest", "last_index": current_idx})
            print(f"\n⏸️  [暂停成功] 消息入库已保存断点！已完成 {current_idx}/{total_raw_count} 条。")
            print("💡 下次执行将自动从此处继续落库。")
            return
        else:
            progress.finish(f"| 本批次有效聊天记录: {valid_msg_count} 条")
            # 阶段 1 完成后更新断点
            save_checkpoint(chat_id, {"stage": "ingest_done", "last_index": total_raw_count})

    # 5. 执行切片与向量化
    if enable_chunking:
        if interrupt_handler.stop_requested:
            return

        # 检查数据库中是否存在该群的未分块消息（只需探测是否存在，max_count=1 避免大群全量 COUNT）
        async with async_session_factory() as session:
            unchunked_in_db, _ = await message_repo.get_unchunked_stats(
                session, chat_id, start_time=start_time, max_count=1
            )

        if unchunked_in_db > 0:
            # 模式 A: 数据库已有未分块消息（自带天然断点续传）
            await run_chunking_from_db(
                chat_id=chat_id,
                batch_chunk_size=chunk_size,
                timezone_str=tz,
                max_chunks=max_chunks,
                start_time=start_time,
                with_embedding=with_embedding,
            )
        elif all_raw_messages:
            # 模式 B: 数据库中没有原始消息，但传入了 JSON，直接从 JSON 生成分块到 dialogue_chunks
            json_start_idx = 0
            if checkpoint and checkpoint.get("stage") == "chunk_json":
                json_start_idx = checkpoint.get("last_index", 0)

            await run_chunking_from_json(
                all_raw_messages=all_raw_messages,
                chat_id=chat_id,
                batch_chunk_size=chunk_size,
                timezone_str=tz,
                max_chunks=max_chunks,
                start_index=json_start_idx,
                start_time=start_time,
                with_embedding=with_embedding,
            )
        else:
            print(f"💡 数据库群组 {chat_id} 没有未分块消息，且未提供 JSON 文件，无需切片。")

    # 如果所有流程完整完成，清除断点文件
    if not interrupt_handler.stop_requested:
        clear_checkpoint(chat_id)
        print("\n🎉 全部操作已顺利完成！您现在可以在群内通过 @机器人 或回复测试历史提问。")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Chimey - Telegram Desktop 历史聊天记录 (result.json) 全量导入与切片工具（支持随时暂停与断点续传）"
    )
    parser.add_argument(
        "json_file",
        type=str,
        nargs="?",
        default=None,
        help="Telegram Desktop 导出的 result.json 文件路径（使用 --only-chunk 针对数据库已有消息切片时可省略）",
    )
    parser.add_argument(
        "--chat-id",
        type=int,
        default=None,
        help="手动指定目标群组 chat_id (例如 -1001234567890)。若不填则自动推导",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="写入数据库的批次大小 (默认 500)",
    )
    parser.add_argument(
        "--no-chunk",
        action="store_true",
        help="【只入库不分块】仅导入原始消息入库，不立即执行会话切片和 Embedding 向量化",
    )
    parser.add_argument(
        "--only-chunk",
        action="store_true",
        help="【只分块不入库】跳过原始消息入库，直接对未分块消息进行会话切片与向量化生成",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=25,
        help="每个会话分块包含的消息条数 (默认 25)",
    )
    parser.add_argument(
        "--max-chunks",
        type=int,
        default=None,
        help="限制最大切片分块数（例如仅切片前 200 块用于快速验证或应对低限速）",
    )
    parser.add_argument(
        "--no-activate",
        action="store_true",
        help="不自动激活该群组（默认会自动激活，使机器人可直接参与回答）",
    )
    parser.add_argument(
        "--start-time",
        type=str,
        default=None,
        help="指定只切片该时间之后的未分块消息 (ISO-8601 或 'YYYY-MM-DD' / 'YYYY-MM-DD HH:MM:SS'，例如 '2026-01-01')",
    )
    parser.add_argument(
        "--with-embedding",
        action="store_true",
        help="【可选】在切片阶段同步调用 Embedding API 生成向量（默认关闭，仅生成纯文本 BM25 分块，由后台 EmbeddingWorker 限速补齐）",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="忽略已有历史断点记录，从第 0 条全新开始重新导入",
    )

    args = parser.parse_args()

    # 参数互斥与校验
    if args.no_chunk and args.only_chunk:
        parser.error("参数冲突：--no-chunk (只入库不分块) 与 --only-chunk (只分块不入库) 不能同时使用。")

    if not args.only_chunk and not args.json_file:
        parser.error("未指定 --only-chunk 时，必须提供 json_file 文件路径。")

    start_time_dt = None
    if args.start_time:
        try:
            start_time_dt = datetime.fromisoformat(args.start_time)
            if start_time_dt.tzinfo is None:
                start_time_dt = start_time_dt.replace(tzinfo=UTC)
            else:
                start_time_dt = start_time_dt.astimezone(UTC)
        except Exception as e:
            parser.error(f"--start-time 格式无法解析: {e}，请使用 'YYYY-MM-DD' 或 'YYYY-MM-DDTHH:MM:SS'")

    async def _run_cli() -> None:
        try:
            await probe_db_embedding_dimensions()
            await global_config_store.load(async_session_factory)
        except Exception as exc:
            logger.warning("预热全局运行期配置失败，将使用默认 Embedding 配置: %s", exc)
        await import_json_history(
            json_file_path=args.json_file,
            target_chat_id=args.chat_id,
            batch_size=args.batch_size,
            enable_ingest=not args.only_chunk,
            enable_chunking=not args.no_chunk,
            chunk_size=args.chunk_size,
            activate_chat=not args.no_activate,
            max_chunks=args.max_chunks,
            fresh_start=args.fresh,
            start_time=start_time_dt,
            with_embedding=args.with_embedding,
        )

    asyncio.run(_run_cli())


if __name__ == "__main__":
    main()
