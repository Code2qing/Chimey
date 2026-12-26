"""基于本地 jieba 的零成本群聊热词提取器（含防刷屏限频与占位符/停用词清洗）。"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable

from src.services.report.constants import (
    MAX_KEYWORD_LEN,
    MAX_WORD_COUNT_PER_MESSAGE,
    MIN_KEYWORD_LEN,
    REPORT_STOPWORDS,
    TOP_KEYWORDS_LIMIT,
)
from src.services.report.types import HotWordStat
from src.utils.tokenizer import _get_jieba

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_MENTION_OR_CMD_RE = re.compile(
    r"(?:^|\s)(?:/[A-Za-z0-9_]{1,64}(?:@[A-Za-z0-9_]{1,64})?|@[A-Za-z0-9_]{1,64})"
)
_MEDIA_PLACEHOLDER_RE = re.compile(r"\[(?:图片|贴纸|语音留言|视频|文档)[^\]]*\]")
_VALID_WORD_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+$")
_PURE_DIGITS_RE = re.compile(r"^\d+$")
_REPEATED_CHAR_RE = re.compile(r"^(.)\1+$")


def _clean_text_for_keywords(raw: str) -> str:
    """剔除 URL、@提及、命令与媒体占位符，保留真实自然语言正文。"""
    cleaned = _MEDIA_PLACEHOLDER_RE.sub(" ", raw)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _MENTION_OR_CMD_RE.sub(" ", cleaned)
    return cleaned.strip()


def _is_valid_keyword(token: str) -> bool:
    """校验切出的词项是否具备热词展示价值（过滤单字、纯数字、重复叠字与停用词）。"""
    length = len(token)
    if length < MIN_KEYWORD_LEN or length > MAX_KEYWORD_LEN:
        return False
    if token in REPORT_STOPWORDS:
        return False
    if _PURE_DIGITS_RE.match(token) or _REPEATED_CHAR_RE.match(token):
        return False
    if not _VALID_WORD_RE.match(token):
        return False
    # 纯英文词至少 3 个字符，避免大量 'go'/'to'/'do'/'ok' 噪声
    if token.isascii() and length < 3:
        return False
    return True


def extract_hot_keywords(
    texts: Iterable[str],
    *,
    limit: int = TOP_KEYWORDS_LIMIT,
) -> tuple[HotWordStat, ...]:
    """从消息文本集合中提取 Top N 热词（单条消息同词最多计 2 次防复读刷榜）。"""
    jieba = _get_jieba()
    global_counts: Counter[str] = Counter()

    for raw in texts:
        if not raw:
            continue
        cleaned = _clean_text_for_keywords(raw)
        if not cleaned:
            continue
        msg_counts: Counter[str] = Counter()
        for raw_tok in jieba.cut(cleaned, cut_all=False):
            tok = raw_tok.strip().lower()
            if _is_valid_keyword(tok):
                msg_counts[tok] += 1
        for tok, cnt in msg_counts.items():
            global_counts[tok] += min(cnt, MAX_WORD_COUNT_PER_MESSAGE)

    if not global_counts:
        return ()

    ranked = sorted(global_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    repeated = [HotWordStat(word=w, count=c) for w, c in ranked if c >= 2][:limit]
    if len(repeated) >= min(3, len(ranked)):
        return tuple(repeated)
    return tuple(HotWordStat(word=w, count=c) for w, c in ranked[:limit])
