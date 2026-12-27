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


def test_split_message_text():
    assert split_message_text("Short message", max_length=100) == ["Short message"]

    p1 = "A" * 60
    p2 = "B" * 60
    chunks = split_message_text(f"{p1}\n\n{p2}", max_length=80)
    assert chunks == [p1, p2]


def test_markdown_to_telegram_html_and_close_tags():
    basic_html = markdown_to_telegram_html(
        "### 标题内容\n"
        "这里是 **粗体文字** 与 `行内代码`。\n"
        "```python\n"
        "def hello():\n"
        "    return 'world'\n"
        "```\n"
        "参考链接：[官网](https://telegram.org)"
    )
    assert "<b>标题内容</b>" in basic_html
    assert "<b>粗体文字</b>" in basic_html
    assert "<code>行内代码</code>" in basic_html
    assert '<pre><code class="language-python">' in basic_html
    assert '<a href="https://telegram.org">官网</a>' in basic_html

    advanced_html = markdown_to_telegram_html(
        "### 1. 外形身材\n"
        "* **外貌/风格**：身高约 150~153 cm；\n"
        "\n"
        "> 引用内容第一行\n"
        "> 引用内容第二行\n"
        "\n"
        "||剧透内容||\n"
        "***\n"
        "***粗斜体*** 与 **粗体** 与 *斜体* 与 _下划线斜体_\n"
        "下划线变量名 user_id_test 与乘法 2 * 3 = 6 不应破坏"
    )
    assert "<b>1. 外形身材</b>" in advanced_html
    assert "• <b>外貌/风格</b>" in advanced_html
    assert "<blockquote>引用内容第一行\n引用内容第二行</blockquote>" in advanced_html
    assert "<tg-spoiler>剧透内容</tg-spoiler>" in advanced_html
    assert "——————" in advanced_html
    assert ("<b><i>粗斜体</i></b>" in advanced_html) or ("<i><b>粗斜体</b></i>" in advanced_html)
    assert "<b>粗体</b>" in advanced_html and "<i>斜体</i>" in advanced_html and "<i>下划线斜体</i>" in advanced_html
    assert "user_id_test" in advanced_html and "2 * 3 = 6" in advanced_html

    escaped_html = markdown_to_telegram_html(r"普通星号 \*非斜体\*，普通下划线 \_非斜体\_，以及 **加粗**")
    assert "*非斜体*" in escaped_html and "_非斜体_" in escaped_html
    assert "<b>加粗</b>" in escaped_html and "\\" not in escaped_html

    assert close_unclosed_tags("<b>未闭合加粗<i>未闭合斜体") == "<b>未闭合加粗<i>未闭合斜体</i></b>"


@pytest.mark.asyncio
async def test_safe_send_message_downgrade_ladder(mock_bot):
    """验证 safe_send_message 正常发送及回复目标被删 / 排版解析报错的单重与双向双重降级。"""
    parse_err = TelegramBadRequest(
        method=MagicMock(),
        message="Bad Request: can't find end of the entity starting at byte offset 10",
    )
    deleted_err = TelegramBadRequest(
        method=MagicMock(),
        message="Bad Request: message to be replied not found",
    )
    ok_msg = MagicMock(message_id=1000)

    cases = [
        ("normal", [ok_msg], "Normal message", 1, 456, "HTML", "Normal message"),
        ("reply_deleted", [deleted_err, ok_msg], "Answer text", 2, None, "HTML", None),
        ("parse_error", [parse_err, ok_msg], "Bad *markdown unclosed", 2, 456, None, "Bad *markdown unclosed"),
        ("parse_then_deleted", [parse_err, deleted_err, ok_msg], "Bad *markdown unclosed", 3, None, None, None),
        ("deleted_then_parse", [deleted_err, parse_err, ok_msg], "Bad *markdown unclosed", 3, None, None, None),
    ]
    for label, side_effect, text, expected_calls, exp_reply, exp_parse, exp_text in cases:
        mock_bot.send_message.reset_mock()
        mock_bot.send_message.side_effect = side_effect
        messages = await safe_send_message(
            bot=mock_bot,
            chat_id=123,
            text=text,
            reply_to_message_id=456,
            parse_mode="HTML",
        )
        assert len(messages) == 1, label
        assert mock_bot.send_message.call_count == expected_calls, label
        last_kwargs = mock_bot.send_message.call_args_list[-1].kwargs
        assert last_kwargs["reply_to_message_id"] == exp_reply, label
        assert last_kwargs["parse_mode"] == exp_parse, label
        if exp_text is not None:
            assert last_kwargs["text"] == exp_text, label


def test_resolve_telegram_message_links_and_html():
    assert "[查看原文](https://t.me/c/1234567890/1042)" in resolve_telegram_message_links(
        "见 [查看原文](msg:1042)", chat_id=-1001234567890
    )

    public = resolve_telegram_message_links(
        "参考 [原消息](msg:555) 与 [后续](msg:556)",
        chat_id=-1001234567890,
        chat_username="@my_super_chat",
    )
    assert "[原消息](https://t.me/my_super_chat/555)" in public
    assert "[后续](https://t.me/my_super_chat/556)" in public

    variants = resolve_telegram_message_links(
        "[A](msg: 100) [B](msg:#200) [C](msg: #300)", chat_id=-100999888
    )
    assert "[A](https://t.me/c/999888/100)" in variants
    assert "[B](https://t.me/c/999888/200)" in variants
    assert "[C](https://t.me/c/999888/300)" in variants

    html_output = markdown_to_telegram_html(
        resolve_telegram_message_links("结论见 [查看原文](msg:888)。", chat_id=-1001999888777)
    )
    assert '<a href="https://t.me/c/1999888777/888">查看原文</a>' in html_output
