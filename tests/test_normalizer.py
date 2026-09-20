from datetime import datetime
from unittest.mock import MagicMock

from src.bot.utils.normalizer import extract_message_payload


def test_extract_plain_text():
    event = MagicMock()
    event.chat.id = -100123456789
    event.chat.title = "Test Group"
    event.message_id = 101
    event.from_user.id = 42
    event.from_user.username = "alice"
    event.from_user.full_name = "Alice Wonder"
    event.from_user.is_bot = False
    event.reply_to_message = None
    event.text = "Hello world"
    event.caption = None
    event.photo = None
    event.document = None
    event.voice = None
    event.sticker = None
    event.video = None
    event.forward_origin = None
    event.date = datetime(2026, 9, 18, 12, 0, 0)

    payload = extract_message_payload(event)

    assert payload["chat_id"] == "-100123456789"
    assert payload["message_id"] == "101"
    assert payload["user_id"] == "42"
    assert payload["username"] == "alice"
    assert payload["full_name"] == "Alice Wonder"
    assert payload["text"] == "Hello world"
    assert payload["media_type"] == "text"
    assert payload["is_bot"] == "0"
    assert payload["is_self"] == "0"


def test_extract_photo_with_caption():
    event = MagicMock()
    event.chat.id = -100123456789
    event.chat.title = "Test Group"
    event.message_id = 102
    event.from_user.id = 43
    event.from_user.username = "bob"
    event.from_user.full_name = "Bob"
    event.from_user.is_bot = False
    event.reply_to_message = None
    event.text = None
    event.caption = "Look at this chart"
    photo_mock = MagicMock(file_id="photo_123", file_unique_id="u_123", width=800, height=600)
    event.photo = [photo_mock]
    event.document = None
    event.voice = None
    event.sticker = None
    event.video = None
    event.forward_origin = None
    event.date = datetime(2026, 9, 18, 12, 5, 0)

    payload = extract_message_payload(event)

    assert payload["media_type"] == "photo"
    assert payload["text"] == "Look at this chart"
    assert payload["media_meta"]["file_id"] == "photo_123"
    assert payload["media_meta"]["width"] == 800


def test_extract_document_without_caption():
    event = MagicMock()
    event.chat.id = -100123456789
    event.chat.title = "Test Group"
    event.message_id = 103
    event.from_user.id = 44
    event.from_user.username = None
    event.from_user.full_name = "Charlie"
    event.from_user.is_bot = False
    event.reply_to_message = None
    event.text = None
    event.caption = None
    event.photo = None
    event.document = MagicMock(file_id="doc_456", file_name="architecture.pdf", file_size=10240, mime_type="application/pdf")
    event.voice = None
    event.sticker = None
    event.video = None
    event.forward_origin = None
    event.date = datetime(2026, 9, 18, 12, 10, 0)

    payload = extract_message_payload(event)

    assert payload["media_type"] == "document"
    assert payload["text"] == "[文档: architecture.pdf]"
    assert payload["media_meta"]["file_name"] == "architecture.pdf"


def test_extract_voice_and_reply():
    event = MagicMock()
    event.chat.id = -100123456789
    event.chat.title = "Test Group"
    event.message_id = 104
    event.from_user.id = 45
    event.from_user.username = "david"
    event.from_user.full_name = "David"
    event.from_user.is_bot = False
    event.reply_to_message = MagicMock(message_id=101)
    event.text = None
    event.caption = None
    event.photo = None
    event.document = None
    event.voice = MagicMock(file_id="voice_789", duration=15)
    event.sticker = None
    event.video = None
    event.forward_origin = None
    event.date = datetime(2026, 9, 18, 12, 15, 0)

    payload = extract_message_payload(event)

    assert payload["media_type"] == "voice"
    assert payload["text"] == "[语音留言]"
    assert payload["reply_to_message_id"] == "101"
    assert payload["media_meta"]["duration"] == 15


def test_extract_self_bot_reply():
    event = MagicMock()
    event.chat.id = -100123456789
    event.chat.title = "Test Group"
    event.message_id = 105
    event.from_user.id = 99999
    event.from_user.username = "memoflow_bot"
    event.from_user.full_name = "Memoflow"
    event.from_user.is_bot = True
    event.reply_to_message = MagicMock(message_id=101)
    event.text = "Hello, this is my answer"
    event.caption = None
    event.photo = None
    event.document = None
    event.voice = None
    event.sticker = None
    event.video = None
    event.forward_origin = None
    event.date = datetime(2026, 9, 18, 12, 20, 0)

    payload = extract_message_payload(event, is_self=True)
    assert payload["is_bot"] == "1"
    assert payload["is_self"] == "1"
    assert payload["reply_to_message_id"] == "101"
