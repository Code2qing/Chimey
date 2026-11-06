from unittest.mock import MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest

from src.bot.utils.sender import (
    close_unclosed_tags,
    markdown_to_telegram_html,
    resolve_telegram_message_links,
    safe_send_message,
    split_message_text,
)


def test_split_message_short():
    text = "Short message"
    chunks = split_message_text(text, max_length=100)
    assert chunks == ["Short message"]


def test_split_message_paragraphs():
    p1 = "A" * 60
    p2 = "B" * 60
    text = f"{p1}\n\n{p2}"
    chunks = split_message_text(text, max_length=80)
    assert len(chunks) == 2
    assert chunks[0] == p1
    assert chunks[1] == p2


def test_markdown_to_telegram_html_conversion():
    md_text = (
        "### 标题内容\n"
        "这里是 **粗体文字** 与 `行内代码`。\n"
        "```python\n"
        "def hello():\n"
        "    return 'world'\n"
        "```\n"
        "参考链接：[官网](https://telegram.org)"
    )
    html_text = markdown_to_telegram_html(md_text)

    assert "<b>标题内容</b>" in html_text
    assert "<b>粗体文字</b>" in html_text
    assert "<code>行内代码</code>" in html_text
    assert '<pre><code class="language-python">' in html_text
    assert '<a href="https://telegram.org">官网</a>' in html_text


def test_markdown_to_telegram_html_advanced():
    # 测试用户真实场景：列表、波浪号、标题加粗
    user_sample = (
        "### 1. 外形身材\n"
        "* **外貌/风格**：身高约 150~153 cm 的可爱萝莉型妹妹；\n"
        "* **素颜加分**：皮肤滑嫩。\n"
        "\n"
        "> 引用内容第一行\n"
        "> 引用内容第二行\n"
        "\n"
        "||剧透内容||\n"
        "***\n"
        "***粗斜体*** 与 **粗体** 与 *斜体* 与 _下划线斜体_\n"
        "下划线变量名 user_id_test 与乘法 2 * 3 = 6 不应破坏"
    )
    result = markdown_to_telegram_html(user_sample)

    assert "<b>1. 外形身材</b>" in result
    assert "• <b>外貌/风格</b>" in result
    assert "<blockquote>引用内容第一行\n引用内容第二行</blockquote>" in result
    assert "<tg-spoiler>剧透内容</tg-spoiler>" in result
    assert "——————" in result
    assert ("<b><i>粗斜体</i></b>" in result) or ("<i><b>粗斜体</b></i>" in result)
    assert "<b>粗体</b>" in result
    assert "<i>斜体</i>" in result
    assert "<i>下划线斜体</i>" in result
    assert "user_id_test" in result
    assert "2 * 3 = 6" in result


def test_markdown_to_telegram_html_escaped_characters():
    # 测试 CommonMark 反斜杠转义原生支持：大模型输出 \* 不应破坏格式，应显示为普通字符 *
    escaped_md = r"这里是普通星号 \*非斜体\*，普通下划线 \_非斜体\_，以及真正的 **加粗**"
    result = markdown_to_telegram_html(escaped_md)
    assert "*非斜体*" in result
    assert "_非斜体_" in result
    assert "<b>加粗</b>" in result
    assert "\\" not in result


def test_close_unclosed_tags():
    # 测试标签截断自闭合保护
    unclosed = "<b>未闭合加粗<i>未闭合斜体"
    fixed = close_unclosed_tags(unclosed)
    assert fixed == "<b>未闭合加粗<i>未闭合斜体</i></b>"


@pytest.mark.asyncio
async def test_safe_send_message_normal(mock_bot):
    messages = await safe_send_message(
        bot=mock_bot,
        chat_id=123,
        text="Normal message",
        reply_to_message_id=456,
        parse_mode="HTML",
    )
    assert len(messages) == 1
    mock_bot.send_message.assert_called_once_with(
        chat_id=123,
        text="Normal message",
        reply_to_message_id=456,
        parse_mode="HTML",
    )


@pytest.mark.asyncio
async def test_safe_send_message_reply_target_deleted(mock_bot):
    # 被回复的原消息在机器人思考期间被提问者删除：去掉 reply 关系原格式重发，回复不能丢
    error = TelegramBadRequest(
        method=MagicMock(),
        message="Bad Request: message to be replied not found",
    )
    success_msg = MagicMock(message_id=1000)
    mock_bot.send_message.side_effect = [error, success_msg]

    messages = await safe_send_message(
        bot=mock_bot,
        chat_id=123,
        text="Answer text",
        reply_to_message_id=456,
        parse_mode="HTML",
    )

    assert len(messages) == 1
    assert mock_bot.send_message.call_count == 2
    last_call = mock_bot.send_message.call_args_list[1]
    assert last_call.kwargs["reply_to_message_id"] is None
    assert last_call.kwargs["parse_mode"] == "HTML"


@pytest.mark.asyncio
async def test_safe_send_message_reply_deleted_and_parse_error(mock_bot):
    # 双重故障：排版报错降级纯文本后，又撞上原消息被删，最终去掉 reply 关系发出
    parse_error = TelegramBadRequest(
        method=MagicMock(),
        message="Bad Request: can't find end of the entity starting at byte offset 10",
    )
    deleted_error = TelegramBadRequest(
        method=MagicMock(),
        message="Bad Request: message to be replied not found",
    )
    success_msg = MagicMock(message_id=1001)
    mock_bot.send_message.side_effect = [parse_error, deleted_error, success_msg]

    messages = await safe_send_message(
        bot=mock_bot,
        chat_id=123,
        text="Bad *markdown unclosed",
        reply_to_message_id=456,
        parse_mode="HTML",
    )

    assert len(messages) == 1
    assert mock_bot.send_message.call_count == 3
    last_call = mock_bot.send_message.call_args_list[2]
    assert last_call.kwargs["reply_to_message_id"] is None
    assert last_call.kwargs["parse_mode"] is None


@pytest.mark.asyncio
async def test_safe_send_message_reply_deleted_then_parse_error(mock_bot):
    # 反序双重故障：先撞原消息被删（摘 reply），重发又撞排版报错（降纯文本），最终发出
    deleted_error = TelegramBadRequest(
        method=MagicMock(),
        message="Bad Request: message to be replied not found",
    )
    parse_error = TelegramBadRequest(
        method=MagicMock(),
        message="Bad Request: can't find end of the entity starting at byte offset 10",
    )
    success_msg = MagicMock(message_id=1002)
    mock_bot.send_message.side_effect = [deleted_error, parse_error, success_msg]

    messages = await safe_send_message(
        bot=mock_bot,
        chat_id=123,
        text="Bad *markdown unclosed",
        reply_to_message_id=456,
        parse_mode="HTML",
    )

    assert len(messages) == 1
    assert mock_bot.send_message.call_count == 3
    last_call = mock_bot.send_message.call_args_list[2]
    assert last_call.kwargs["reply_to_message_id"] is None
    assert last_call.kwargs["parse_mode"] is None


@pytest.mark.asyncio
async def test_safe_send_message_markdown_fallback(mock_bot):
    # 第一遍报 can't find end of the entity，第二遍降级为纯文本重发成功
    error = TelegramBadRequest(
        method=MagicMock(),
        message="Bad Request: can't find end of the entity starting at byte offset 10",
    )
    success_msg = MagicMock(message_id=999)
    mock_bot.send_message.side_effect = [error, success_msg]

    messages = await safe_send_message(
        bot=mock_bot,
        chat_id=123,
        text="Bad *markdown unclosed",
        reply_to_message_id=456,
        parse_mode="HTML",
    )

    assert len(messages) == 1
    assert mock_bot.send_message.call_count == 2
    # 第二次调用时 parse_mode 降级为 None，且发送原始纯文本
    last_call = mock_bot.send_message.call_args_list[1]
    assert last_call.kwargs["parse_mode"] is None
    assert last_call.kwargs["text"] == "Bad *markdown unclosed"


def test_resolve_telegram_message_links_private_supergroup():
    """测试私有超级群 (-100... ID) 自动转为 https://t.me/c/<id>/<msg_id>"""
    text = "Bob 昨天推荐了这家店（[查看原文](msg:1042)），大家可以去试试。"
    chat_id = -1001234567890

    resolved = resolve_telegram_message_links(text, chat_id=chat_id)
    assert "https://t.me/c/1234567890/1042" in resolved
    assert "[查看原文](https://t.me/c/1234567890/1042)" in resolved


def test_resolve_telegram_message_links_public_group():
    """测试公开群 (带 @username) 自动转为 https://t.me/<username>/<msg_id>"""
    text = "参考 Alice 的发言：[原消息](msg:555) 与 [后续补充](msg:556)"
    chat_id = -1001234567890

    # 支持带 @ 与不带 @
    resolved = resolve_telegram_message_links(text, chat_id=chat_id, chat_username="@my_super_chat")
    assert "[原消息](https://t.me/my_super_chat/555)" in resolved
    assert "[后续补充](https://t.me/my_super_chat/556)" in resolved


def test_resolve_telegram_message_links_variations():
    """测试兼容带空格或 # 号的容错格式：(msg: 100), (msg:#200)"""
    text = "链接1: [A](msg: 100)，链接2: [B](msg:#200)，链接3: [C](msg: #300)"
    chat_id = -100999888

    resolved = resolve_telegram_message_links(text, chat_id=chat_id)
    assert "[A](https://t.me/c/999888/100)" in resolved
    assert "[B](https://t.me/c/999888/200)" in resolved
    assert "[C](https://t.me/c/999888/300)" in resolved


def test_resolve_telegram_message_links_integration_with_html():
    """测试通过 markdown_to_telegram_html 最终渲染为 Telegram 原生 <a> 超链接标签"""
    raw_bot_reply = "相关结论见 [查看原文](msg:888)。"
    chat_id = -1001999888777

    resolved_md = resolve_telegram_message_links(raw_bot_reply, chat_id=chat_id)
    html_output = markdown_to_telegram_html(resolved_md)

    assert '<a href="https://t.me/c/1999888777/888">查看原文</a>' in html_output

