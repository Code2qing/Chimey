import html
import logging
import re

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message

MAX_MESSAGE_LENGTH = 4096


logger = logging.getLogger(__name__)


def split_message_text(text: str, max_length: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """将超长文本按照段落（优先双换行，其次单换行，最后硬截断）切分为多条消息气泡"""
    if len(text) <= max_length:
        return [text]

    chunks: list[str] = []
    current_chunk = ""

    # 优先按双换行分割
    paragraphs = text.split("\n\n")
    for para in paragraphs:
        if len(para) > max_length:
            # 如果单个段落超过最大长度，按单换行分割
            lines = para.split("\n")
            for line in lines:
                if len(line) > max_length:
                    # 单行超长，强行硬截断
                    for i in range(0, len(line), max_length):
                        sub = line[i : i + max_length]
                        if current_chunk:
                            chunks.append(current_chunk.strip())
                            current_chunk = ""
                        chunks.append(sub)
                else:
                    if len(current_chunk) + len(line) + 1 <= max_length:
                        current_chunk += ("\n" if current_chunk else "") + line
                    else:
                        if current_chunk:
                            chunks.append(current_chunk.strip())
                        current_chunk = line
        else:
            delimiter = "\n\n" if current_chunk else ""
            if len(current_chunk) + len(delimiter) + len(para) <= max_length:
                current_chunk += delimiter + para
            else:
                if current_chunk:
                    chunks.append(current_chunk.strip())
                current_chunk = para

    if current_chunk.strip():
        chunks.append(current_chunk.strip())

    return chunks if chunks else [text[:max_length]]


def markdown_to_telegram_html(text: str) -> str:
    """将标准 GitHub 风格 Markdown 转换为 Telegram 官方兼容的 HTML 格式

    Telegram 的 Markdown/MarkdownV2 语法极其严苛且极易报错（如未转义的点号或下划线）。
    转换为 HTML 模式是 Telegram 官方 Bot 生态中最稳定、表现力最丰富的排版方式。
    """
    if not text:
        return ""

    # 1. 抽取并保护多行代码块 ```lang\ncode```
    code_blocks: list[str] = []

    def _code_block_sub(match: re.Match) -> str:
        lang = match.group(1) or ""
        code = match.group(2)
        idx = len(code_blocks)
        escaped_code = html.escape(code.strip("\n"))
        if lang:
            tag = f'<pre><code class="language-{lang}">{escaped_code}</code></pre>'
        else:
            tag = f"<pre>{escaped_code}</pre>"
        code_blocks.append(tag)
        return f"\x00CB{idx}\x00"

    text = re.sub(
        r"```([a-zA-Z0-9_-]*)\n?(.*?)```",
        _code_block_sub,
        text,
        flags=re.DOTALL,
    )

    # 2. 抽取并保护单行行内代码 `code`
    inline_codes: list[str] = []

    def _inline_code_sub(match: re.Match) -> str:
        code = match.group(1)
        idx = len(inline_codes)
        tag = f"<code>{html.escape(code)}</code>"
        inline_codes.append(tag)
        return f"\x00IC{idx}\x00"

    text = re.sub(r"`([^`\n]+)`", _inline_code_sub, text)

    # 3. 对正文文本中剩余的特殊 HTML 字符进行安全转义
    text = html.escape(text)

    # 4. 转换标题 (#, ##, ### 等转换为加粗标题)
    text = re.sub(r"^(#{1,6})\s+(.+)$", r"<b>\2</b>", text, flags=re.MULTILINE)

    # 5. 转换粗体 **text** 或 __text__
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)

    # 6. 转换删除线 ~~text~~
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)

    # 7. 转换链接 [text](url)
    text = re.sub(
        r"\[(.+?)\]\((https?://[^\s)]+)\)",
        r'<a href="\2">\1</a>',
        text,
    )

    # 8. 还原代码块
    for i, cb in enumerate(code_blocks):
        text = text.replace(f"\x00CB{i}\x00", cb)
    for i, ic in enumerate(inline_codes):
        text = text.replace(f"\x00IC{i}\x00", ic)

    return text


async def safe_send_message(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_to_message_id: int | None = None,
    parse_mode: str | None = "HTML",
) -> list[Message]:
    """安全发送消息：

    1. 自动处理超过 4096 字符长文本分段；
    2. 默认采用 Telegram 兼容的 HTML 排版输出 Markdown 内容；
    3. 若遇任何排版解析异常，自动无缝降级为纯文本重发，保障 100% 成功送达。
    """
    sent_messages: list[Message] = []
    chunks = split_message_text(text)

    for idx, chunk in enumerate(chunks):
        reply_id = reply_to_message_id if idx == 0 else None

        # 若指定了 HTML 格式，先将 Markdown 转换为 Telegram 规范的 HTML
        formatted_text = markdown_to_telegram_html(chunk) if parse_mode == "HTML" else chunk

        try:
            msg = await bot.send_message(
                chat_id=chat_id,
                text=formatted_text,
                reply_to_message_id=reply_id,
                parse_mode=parse_mode,
            )
            sent_messages.append(msg)
        except TelegramBadRequest as e:
            err_str = str(e).lower()
            # 只要是任何排版/标签解析报错（如实体未闭合、标签不规范等），立即降级为纯文本重新发送
            if any(kw in err_str for kw in ("parse", "entity", "tag", "end of", "matched")):
                msg = await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,  # 发送未经修饰的原始纯文本
                    reply_to_message_id=reply_id,
                    parse_mode=None,
                )
                sent_messages.append(msg)
                logger.warning(f"[safe_send_message] TelegramBadRequest: {e}. Downgraded to plain text.")
            else:
                raise

    return sent_messages
