from unittest.mock import MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest

from src.bot.utils.sender import (
    close_unclosed_tags,
    markdown_to_telegram_html,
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
