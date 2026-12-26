import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest

from scripts.import_history_json import (
    ProgressBar,
    clear_checkpoint,
    extract_rich_text,
    import_json_history,
    load_checkpoint,
    parse_telegram_message,
    save_checkpoint,
)


def test_extract_rich_text():
    # 纯文本
    assert extract_rich_text("hello world") == "hello world"

    # 富文本数组
    elements = [
        "这是",
        {"type": "bold", "text": "加粗文本"},
        " 以及一个链接: ",
        {"type": "link", "text": "https://example.com"},
    ]
    assert extract_rich_text(elements) == "这是加粗文本 以及一个链接: https://example.com"
    assert extract_rich_text(None) == ""


def test_parse_telegram_message_text():
    item = {
        "id": 1001,
        "type": "message",
        "date": "2026-03-20T10:00:00",
        "date_unixtime": "1774000800",
        "from": "Alice",
        "from_id": "user123456",
        "text": "测试消息内容",
        "reply_to_message_id": 999,
    }
    user_rec, msg_rec = parse_telegram_message(item, chat_id=-100111222)
    assert user_rec is not None
    assert user_rec["user_id"] == 123456
    assert user_rec["full_name"] == "Alice"

    assert msg_rec is not None
    assert msg_rec["chat_id"] == -100111222
    assert msg_rec["message_id"] == 1001
    assert msg_rec["user_id"] == 123456
    assert msg_rec["text"] == "测试消息内容"
    assert msg_rec["media_type"] == "text"
    assert msg_rec["reply_to_message_id"] == 999
    assert msg_rec["chunked"] is False


def test_parse_telegram_message_media():
    # 图片
    item_photo = {
        "id": 1002,
        "type": "message",
        "date_unixtime": "1774000800",
        "from": "Bob",
        "from_id": "user789012",
        "photo": "photos/photo_1.jpg",
        "text": "",
    }
    _, msg_photo = parse_telegram_message(item_photo, chat_id=-100111222)
    assert msg_photo["media_type"] == "photo"
    assert msg_photo["text"] == "[图片]"

    # 语音
    item_voice = {
        "id": 1003,
        "type": "message",
        "date_unixtime": "1774000800",
        "from": "Bob",
        "from_id": "user789012",
        "media_type": "voice_message",
        "duration_seconds": 15,
        "text": "",
    }
    _, msg_voice = parse_telegram_message(item_voice, chat_id=-100111222)
    assert msg_voice["media_type"] == "voice"
    assert msg_voice["text"] == "[语音留言]"
    assert msg_voice["media_meta"]["duration_seconds"] == 15

    # 忽略非消息类型（如加入群聊事件）
    item_service = {
        "id": 1004,
        "type": "service",
        "action": "join_group_by_link",
    }
    user_s, msg_s = parse_telegram_message(item_service, chat_id=-100111222)
    assert user_s is None
    assert msg_s is None


def test_progress_bar():
    pb = ProgressBar(total=100, prefix="Testing", length=20)
    pb.update(10)
    assert pb.current == 10
    pb.update(90)
    assert pb.current == 100
    pb.finish()


def test_checkpoint_lifecycle(tmp_path):
    chat_id = -100999888
    state = {"stage": "ingest", "last_index": 500}
    save_checkpoint(chat_id, state)

    loaded = load_checkpoint(chat_id)
    assert loaded is not None
    assert loaded["stage"] == "ingest"
    assert loaded["last_index"] == 500

    clear_checkpoint(chat_id)
    assert load_checkpoint(chat_id) is None


@pytest.mark.asyncio
async def test_import_json_history_mocked(tmp_path):
    sample_data = {
        "name": "Dev Group",
        "type": "public_supergroup",
        "id": 987654321,
        "messages": [
            {
                "id": 1,
                "type": "message",
                "date_unixtime": "1774000800",
                "from": "Charlie",
                "from_id": "user9999",
                "text": "Hello world",
            }
        ],
    }
    json_file = tmp_path / "result.json"
    json_file.write_text(json.dumps(sample_data), encoding="utf-8")

    mock_chat_repo = AsyncMock()
    mock_user_repo = AsyncMock()
    mock_msg_repo = AsyncMock()

    with (
        patch("scripts.import_history_json.chat_repo", mock_chat_repo),
        patch("scripts.import_history_json.user_repo", mock_user_repo),
        patch("scripts.import_history_json.message_repo", mock_msg_repo),
    ):
        await import_json_history(
            json_file_path=str(json_file),
            target_chat_id=-100987654321,
            batch_size=10,
            enable_chunking=False,
        )

        mock_chat_repo.upsert_chats_batch.assert_called_once()
        mock_user_repo.upsert_users_batch.assert_called_once()
        assert mock_user_repo.upsert_users_batch.call_args.kwargs["update_current"] is False
        mock_msg_repo.bulk_insert_idempotent.assert_called_once()


@pytest.mark.asyncio
async def test_import_only_chunk_skips_when_db_has_no_unchunked_messages(tmp_path):
    """测试 --only-chunk 模式下不再支持零 messages 落库直出分块，库中无未分块消息时不创建孤儿分块"""
    sample_data = {
        "name": "Chunk Group",
        "type": "public_supergroup",
        "id": 11223344,
        "messages": [
            {
                "id": 10,
                "type": "message",
                "date_unixtime": "1774000800",
                "from": "Alice",
                "from_id": "user111",
                "text": "Chunk message test",
            }
        ],
    }
    json_file = tmp_path / "result.json"
    json_file.write_text(json.dumps(sample_data), encoding="utf-8")

    mock_chat_repo = AsyncMock()
    mock_user_repo = AsyncMock()
    mock_msg_repo = AsyncMock()
    mock_msg_repo.get_unchunked_stats.return_value = (0, None)
    mock_chunk_repo = AsyncMock()

    with (
        patch("scripts.import_history_json.chat_repo", mock_chat_repo),
        patch("scripts.import_history_json.user_repo", mock_user_repo),
        patch("scripts.import_history_json.message_repo", mock_msg_repo),
        patch("scripts.import_history_json.chunk_repo", mock_chunk_repo),
    ):
        await import_json_history(
            json_file_path=str(json_file),
            target_chat_id=-10011223344,
            enable_ingest=False,
            enable_chunking=True,
        )

        mock_msg_repo.bulk_insert_idempotent.assert_not_called()
        mock_chunk_repo.create_chunk.assert_not_called()


@pytest.mark.asyncio
async def test_import_with_start_time_filter_on_db_messages():
    """测试 --only-chunk 结合 start_time 参数对库内未分块消息执行切片（不再写 raw_content）"""
    from types import SimpleNamespace

    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = SimpleNamespace(timezone="Asia/Shanghai")
    mock_user_repo = AsyncMock()
    mock_msg_repo = AsyncMock()
    cutoff = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    new_msg = SimpleNamespace(
        id=2,
        chat_id=-10055667788,
        message_id=2,
        user_id=102,
        full_name="New User",
        username=None,
        text="New message",
        reply_to_message_id=None,
        created_at=datetime(2026, 3, 1, 10, 0, 0, tzinfo=UTC),
    )
    mock_msg_repo.get_unchunked_stats.side_effect = [(1, new_msg.created_at), (1, new_msg.created_at)]
    mock_msg_repo.get_unchunked_batch.side_effect = [[new_msg], []]

    mock_chunk_repo = AsyncMock()
    mock_embed = AsyncMock()
    mock_embed.get_embedding.return_value = [0.1] * 1024

    with (
        patch("scripts.import_history_json.chat_repo", mock_chat_repo),
        patch("scripts.import_history_json.user_repo", mock_user_repo),
        patch("scripts.import_history_json.message_repo", mock_msg_repo),
        patch("scripts.import_history_json.chunk_repo", mock_chunk_repo),
        patch("scripts.import_history_json.EmbeddingService", return_value=mock_embed),
    ):
        await import_json_history(
            json_file_path=None,
            target_chat_id=-10055667788,
            enable_ingest=False,
            enable_chunking=True,
            start_time=cutoff,
            with_embedding=True,
        )

        assert mock_msg_repo.get_unchunked_stats.call_count == 2
        first_call_args, first_call_kwargs = mock_msg_repo.get_unchunked_stats.call_args_list[0]
        assert first_call_args[1] == -10055667788
        assert first_call_kwargs["start_time"] == cutoff
        assert first_call_kwargs["max_count"] == 1
        assert mock_chunk_repo.create_chunk.call_count == 1
        chunk_kwargs = mock_chunk_repo.create_chunk.call_args.kwargs
        assert "raw_content" not in chunk_kwargs
        assert chunk_kwargs["start_message_id"] == 2
        assert chunk_kwargs["end_message_id"] == 2
        assert "new" in chunk_kwargs["search_text"]
        assert mock_embed.get_embedding.await_count == 1
        assert "New message" in mock_embed.get_embedding.call_args[0][0]


@pytest.mark.asyncio
async def test_run_chunking_from_db_uses_bounded_stats_when_max_chunks_set():
    """指定 --max-chunks 时，run_chunking_from_db 应传入 max_count=max_chunks*chunk_size 避免全群 COUNT。"""
    from unittest.mock import AsyncMock, patch

    from scripts.import_history_json import run_chunking_from_db

    mock_msg_repo = AsyncMock()
    mock_msg_repo.get_unchunked_stats.return_value = (0, None)
    with patch("scripts.import_history_json.message_repo", mock_msg_repo):
        res = await run_chunking_from_db(
            chat_id=-100123,
            batch_chunk_size=25,
            max_chunks=4,
        )
    assert res == 0
    assert mock_msg_repo.get_unchunked_stats.call_args.kwargs["max_count"] == 100
    assert await run_chunking_from_db(chat_id=-100123, batch_chunk_size=25, max_chunks=0) == 0
