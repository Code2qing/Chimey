import json
from unittest.mock import AsyncMock, patch

import pytest

from scripts.import_history_json import (
    build_json_user_summaries,
    extract_rich_text,
    import_json_history,
    parse_telegram_message,
)


def test_parse_telegram_json_messages_and_rich_text():
    """验证 Telegram JSON 富文本、普通消息、图片/语音与服务消息过滤。"""
    assert extract_rich_text("hello world") == "hello world"
    assert extract_rich_text(None) == ""
    assert (
        extract_rich_text(["这是", {"type": "bold", "text": "加粗文本"}, " 链接: ", {"type": "link", "text": "https://example.com"}])
        == "这是加粗文本 链接: https://example.com"
    )

    user_rec, msg_rec = parse_telegram_message(
        {
            "id": 1001, "type": "message", "date": "2026-03-20T10:00:00", "date_unixtime": "1774000800",
            "from": "Alice", "from_id": "user123456", "text": "测试消息内容", "reply_to_message_id": 999,
        },
        chat_id=-100111222,
    )
    assert user_rec is not None and user_rec["user_id"] == 123456 and user_rec["full_name"] == "Alice"
    assert msg_rec is not None and msg_rec["chat_id"] == -100111222 and msg_rec["message_id"] == 1001
    assert msg_rec["text"] == "测试消息内容" and msg_rec["media_type"] == "text"
    assert msg_rec["reply_to_message_id"] == 999 and msg_rec["chunked"] is False

    _, msg_photo = parse_telegram_message(
        {"id": 1002, "type": "message", "date_unixtime": "1774000800", "from": "Bob", "from_id": "user789012", "photo": "photos/photo_1.jpg", "text": ""},
        chat_id=-100111222,
    )
    assert msg_photo["media_type"] == "photo" and msg_photo["text"] == "[图片]"

    _, msg_voice = parse_telegram_message(
        {"id": 1003, "type": "message", "date_unixtime": "1774000800", "from": "Bob", "from_id": "user789012", "media_type": "voice_message", "duration_seconds": 15, "text": ""},
        chat_id=-100111222,
    )
    assert msg_voice["media_type"] == "voice" and msg_voice["text"] == "[语音留言]"
    assert msg_voice["media_meta"]["duration_seconds"] == 15

    assert parse_telegram_message({"id": 1004, "type": "service", "action": "join_group_by_link"}, chat_id=-100111222) == (None, None)


def test_build_json_user_summaries_picks_latest_name_and_all_aliases():
    raw_msgs = [
        {"id": 1, "type": "message", "date_unixtime": "1650000000", "from": "2022旧名", "from_id": "user555", "text": "old"},
        {"id": 2, "type": "message", "date_unixtime": "1770000000", "from": "2026新名", "from_id": "user555", "text": "new"},
    ]
    summaries = build_json_user_summaries(raw_msgs, chat_id=-1001)
    assert len(summaries) == 1
    assert summaries[0]["user_id"] == 555
    assert summaries[0]["full_name"] == "2026新名"
    assert summaries[0]["historical_names"] == ["2022旧名", "2026新名"]


@pytest.mark.asyncio
async def test_import_json_history_mocked(tmp_path):
    sample_data = {
        "name": "Dev Group",
        "type": "public_supergroup",
        "id": 987654321,
        "messages": [
            {"id": 1, "type": "message", "date_unixtime": "1774000800", "from": "Charlie", "from_id": "user9999", "text": "Hello world"}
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
