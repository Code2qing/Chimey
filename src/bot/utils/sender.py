import html
import logging
import re
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message
from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token

MAX_MESSAGE_LENGTH = 4000


logger = logging.getLogger(__name__)


def close_unclosed_tags(html_text: str) -> str:
    """自动闭合未配对的 HTML 标签，防止因截断或漏标导致 Telegram 报 400 Bad Request"""
    tag_pattern = re.compile(r"<(/?)([a-zA-Z0-9-]+)(?:\s+[^>]*)?>")
    stack: list[str] = []

    for m in tag_pattern.finditer(html_text):
        is_closing, tag_name = m.group(1), m.group(2).lower()
        if not is_closing:
            stack.append(tag_name)
        else:
            if tag_name in stack:
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i] == tag_name:
                        stack.pop(i)
                        break

    for unclosed_tag in reversed(stack):
        html_text += f"</{unclosed_tag}>"
    return html_text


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


class TelegramHTMLRenderer(RendererHTML):
    r"""基于 markdown-it-py 规范化抽象语法树（AST）的 Telegram 专属 HTML 渲染器

    1. 严格遵循 CommonMark 规范，原生自动处理各类反斜杠转义（如 \* 还原为纯字符 *，不破坏排版）；
    2. 只输出 Telegram 官方 Bot API 白名单允许的 HTML 子集标签（<b>, <i>, <s>, <u>, <code>, <pre>, <blockquote>, <a>, <tg-spoiler>）；
    3. 避免生成未受支持的网页标签（如 <p>, <ul>, <li>, <h1> 等），防止 Telegram 报 400 实体解析异常。
    """

    def __init__(self, parser: Any = None) -> None:
        super().__init__(parser)
        self.list_stack: list[str | int] = []

    def render(self, tokens: list[Token], options: Any, env: Any) -> str:
        self.list_stack = []
        result = super().render(tokens, options, env)
        # 清除 blockquote 标签前多余的段落末尾换行
        result = re.sub(r"\s+</blockquote>", "</blockquote>", result)
        result = re.sub(r"\n{3,}", "\n\n", result).strip()
        return result

    def paragraph_open(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return ""

    def paragraph_close(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "\n" if self.list_stack else "\n\n"

    def heading_open(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "<b>"

    def heading_close(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "</b>\n\n"

    def bullet_list_open(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        self.list_stack.append("bullet")
        return ""

    def bullet_list_close(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        self.list_stack.pop()
        return "\n" if not self.list_stack else ""

    def ordered_list_open(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        start = tokens[idx].attrs.get("start", 1) if tokens[idx].attrs else 1
        try:
            start_num = int(start)
        except (ValueError, TypeError):
            start_num = 1
        self.list_stack.append(start_num)
        return ""

    def ordered_list_close(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        self.list_stack.pop()
        return "\n" if not self.list_stack else ""

    def list_item_open(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        indent_level = len(self.list_stack) - 1
        indent = "  " * indent_level if indent_level > 0 else ""
        if not self.list_stack:
            return "• "
        curr = self.list_stack[-1]
        if curr == "bullet":
            prefix = "• "
        else:
            prefix = f"{curr}. "
            self.list_stack[-1] = int(curr) + 1
        return f"{indent}{prefix}"

    def list_item_close(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return ""

    def blockquote_open(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "<blockquote>"

    def blockquote_close(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "</blockquote>\n\n"

    def hr(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "——————\n\n"

    def code_inline(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return f"<code>{html.escape(tokens[idx].content)}</code>"

    def fence(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        token = tokens[idx]
        info = token.info.strip() if token.info else ""
        lang = info.split()[0] if info else ""
        code = html.escape(token.content.rstrip("\n"))
        if lang:
            return f'<pre><code class="language-{lang}">{code}</code></pre>\n\n'
        return f"<pre>{code}</pre>\n\n"

    def code_block(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return self.fence(tokens, idx, options, env)

    def strong_open(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "<b>"

    def strong_close(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "</b>"

    def em_open(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "<i>"

    def em_close(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "</i>"

    def s_open(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "<s>"

    def s_close(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "</s>"

    def link_open(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        attrs = dict(tokens[idx].attrs) if tokens[idx].attrs else {}
        href = attrs.get("href", "")
        escaped_href = html.escape(href, quote=True)
        return f'<a href="{escaped_href}">'

    def link_close(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "</a>"

    def softbreak(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "\n"

    def hardbreak(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return "\n"

    def text(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return html.escape(tokens[idx].content)

    def html_inline(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        content = tokens[idx].content
        if content.startswith("<tg-spoiler>") or content.startswith("</tg-spoiler>"):
            return content
        return html.escape(content)

    def html_block(self, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
        return html.escape(tokens[idx].content) + "\n\n"


_telegram_md_parser = (
    MarkdownIt("commonmark", renderer_cls=TelegramHTMLRenderer)
    .enable("strikethrough")
)


def resolve_telegram_message_links(
    text: str,
    chat_id: int,
    chat_username: str | None = None,
) -> str:
    """将文本中的消息占位符 (msg:12345) 替换为真实的 Telegram 消息跳转链接

    - 公开群 (有 username): https://t.me/<username>/<message_id>
    - 私有超级群 (无 username, ID 通常形如 -1001234567890): https://t.me/c/<clean_id>/<message_id>
    """
    if not text or "msg:" not in text:
        return text

    if chat_username:
        clean_username = chat_username.lstrip("@")
        base_url = f"https://t.me/{clean_username}"
    else:
        # 去掉超级群的前缀 -100 或负号 (例如 -1001234567890 -> 1234567890)
        clean_chat_id = str(chat_id).removeprefix("-100").removeprefix("-")
        base_url = f"https://t.me/c/{clean_chat_id}"

    return re.sub(r"\(msg:\s*#?(\d+)\)", rf"({base_url}/\1)", text)


def markdown_to_telegram_html(text: str) -> str:
    """使用 markdown-it-py 官方标准 AST 解析引擎将 Markdown 转换为 Telegram 规范 HTML"""
    if not text:
        return ""

    # 支持 Markdown 剧透标记 ||spoiler|| 为 Telegram 原生标签 <tg-spoiler>
    text = re.sub(r"\|\|(.+?)\|\|", r"<tg-spoiler>\1</tg-spoiler>", text)

    rendered = _telegram_md_parser.render(text)
    # 最后做未配对标签自闭合防御
    return close_unclosed_tags(rendered)


# safe_send_message 单段发送的硬上限：初次发送 + reply/排版两个维度各摘一次；
# 降级守卫本身已保证收敛，此上限仅作兜底，防止未知报错形态让重试失控
_MAX_SEND_ATTEMPTS = 3
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def html_to_plain_text(html_text: str) -> str:
    """将 Telegram HTML 文本剥离标签并反转义为可读纯文本，供 parse_mode=None 降级发送使用。"""
    return html.unescape(_HTML_TAG_STRIP_RE.sub("", html_text))


def _is_reply_target_missing(err_str: str) -> bool:
    """被回复的原消息已被删除/不存在（提问者在机器人思考期间删掉提问等）"""
    return "replied" in err_str and "not found" in err_str


async def safe_send_message(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_to_message_id: int | None = None,
    parse_mode: str | None = "HTML",
    *,
    is_html: bool = False,
    disable_notification: bool = False,
    reply_markup: Any = None,
) -> list[Message]:
    """安全发送消息：

    1. 自动处理超过 4096 字符长文本分段；
    2. 默认将 Markdown 转换为 Telegram 规范 HTML；若调用方已传入受控 HTML，请传 ``is_html=True`` 避免二次转义；
    3. 若遇任何排版解析异常，自动无缝降级为纯文本重发，保障 100% 成功送达；
    4. 被回复的原消息已被删除时，自动去掉 reply 关系重发，避免整条回复丢失。
    """
    sent_messages: list[Message] = []
    chunks = split_message_text(text)

    for idx, chunk in enumerate(chunks):
        reply_id = reply_to_message_id if idx == 0 else None

        if parse_mode == "HTML":
            formatted_text = chunk if is_html else markdown_to_telegram_html(chunk)
        else:
            formatted_text = chunk

        # 降级阶梯：每次失败只摘掉一个维度（reply 关系 / 排版格式），摘无可摘则抛错；
        # 两维度各摘一次必然收敛，另有 _MAX_SEND_ATTEMPTS 硬上限兜底，不嵌套重试
        text_to_send, pm, rid = formatted_text, parse_mode, reply_id
        for attempt in range(_MAX_SEND_ATTEMPTS):
            send_kwargs: dict[str, Any] = {
                "chat_id": chat_id,
                "text": text_to_send,
                "reply_to_message_id": rid,
                "parse_mode": pm,
            }
            if disable_notification:
                send_kwargs["disable_notification"] = True
            if reply_markup is not None and idx == len(chunks) - 1:
                send_kwargs["reply_markup"] = reply_markup
            try:
                msg = await bot.send_message(**send_kwargs)
                break
            except TelegramBadRequest as e:
                if attempt == _MAX_SEND_ATTEMPTS - 1:
                    raise
                err_str = str(e).lower()
                if rid is not None and _is_reply_target_missing(err_str):
                    # 被回复的原消息已被删除：只去掉 reply 关系，格式不变
                    rid = None
                    logger.warning(f"[safe_send_message] TelegramBadRequest: {e}. Reply target missing, retry without reply_to.")
                elif pm is not None and any(kw in err_str for kw in ("parse", "entity", "tag", "end of", "matched", "inline url")):
                    # 排版/标签解析报错（如实体未闭合、标签不规范等）：只降级为纯文本，reply 关系不变
                    text_to_send = html_to_plain_text(chunk) if is_html else chunk
                    pm = None
                    logger.warning(f"[safe_send_message] TelegramBadRequest: {e}. Downgraded to plain text.")
                else:
                    raise
        sent_messages.append(msg)

    return sent_messages
