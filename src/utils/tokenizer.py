"""本地中文检索分词与对话分块噪声清洗工具（索引侧搜索模式 + 查询侧精确模式）。"""

import logging
import re
import threading
import warnings
from collections.abc import Iterable, Mapping
from typing import Any

# 行首元数据前缀：[message_id: 123] [reply_to: 456] [2026-09-18 10:00:00]
_CHUNK_LINE_PREFIX_RE = re.compile(
    r"^(?:\[message_id:\s*\d+\]\s*)?"
    r"(?:\[reply_to:\s*\d+\]\s*)?"
    r"\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\]\s*"
)
_TRUNCATED_SUFFIX_RE = re.compile(r"\.\.\.\[已截断\]")

# 匹配任意 Unicode 字母或数字（保留中/英/日/韩/俄/重音拉丁，过滤纯空白、标点、下划线与 emoji）
_HAS_ALNUM_RE = re.compile(r"[^\W_]", re.UNICODE)

# 保守停用词表：仅过滤高频虚词/语气词，避免误伤 '吃'、'饭'、'不'、'没' 等有意义短词
_STOPWORDS: frozenset[str] = frozenset(
    {
        "的",
        "了",
        "和",
        "是",
        "在",
        "也",
        "都",
        "就",
        "这",
        "那",
        "啊",
        "呢",
        "吧",
        "吗",
        "哦",
        "嗯",
        "嘛",
        "呀",
        "哇",
        "哈",
        "哈哈",
        "哈哈哈",
        "the",
        "a",
        "an",
        "is",
        "are",
        "to",
        "of",
        "in",
        "on",
        "for",
        "and",
        "or",
    }
)

_jieba_module: Any | None = None
_jieba_lock = threading.Lock()


def _get_jieba() -> Any:
    """线程安全地惰性加载并初始化 jieba（含 finalseg），避免运行期首次切词告警或竞态。"""
    global _jieba_module
    if _jieba_module is not None:
        return _jieba_module
    with _jieba_lock:
        if _jieba_module is None:
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore", category=SyntaxWarning, module=r"^jieba(\.|$)"
                )
                import jieba
                import jieba.finalseg  # noqa: F401 - 预加载以在锁内捕获其正则转义告警

            jieba.setLogLevel(logging.WARNING)
            jieba.initialize()
            _jieba_module = jieba
    return _jieba_module


def clean_chunk_raw_content(raw_content: str) -> str:
    """剥离 dialogue_chunks.raw_content 中的 message_id、reply_to、时间戳与截断占位符。"""
    if not raw_content:
        return ""
    cleaned_lines: list[str] = []
    for line in raw_content.splitlines():
        stripped = _CHUNK_LINE_PREFIX_RE.sub("", line)
        stripped = _TRUNCATED_SUFFIX_RE.sub("", stripped).strip()
        if stripped:
            cleaned_lines.append(stripped)
    return "\n".join(cleaned_lines)


def tokenize_for_search(
    text: str,
    *,
    search_mode: bool = True,
    fallback_without_stopwords: bool = False,
) -> str:
    """切词并生成以单空格分隔的小写词项串，供 PG simple BM25 索引使用。

    - ``search_mode=True``（文档索引侧）：使用 ``jieba.cut_for_search`` 细分复合词以提升短词召回；
    - ``search_mode=False``（查询侧）：使用 ``jieba.cut`` 精确模式，避免长词拆出跨边界噪声与权重膨胀。
    """
    if not text or not text.strip():
        return ""
    jieba = _get_jieba()
    cutter = jieba.cut_for_search if search_mode else jieba.cut

    raw_tokens: list[str] = []
    filtered_tokens: list[str] = []

    for raw_tok in cutter(text):
        tok = raw_tok.strip().lower()
        if not tok or not _HAS_ALNUM_RE.search(tok):
            continue
        raw_tokens.append(tok)
        if tok not in _STOPWORDS:
            filtered_tokens.append(tok)

    if filtered_tokens:
        return " ".join(filtered_tokens)
    if fallback_without_stopwords and raw_tokens:
        return " ".join(raw_tokens)
    return ""


def _extract_message_fields(message: Any, max_message_length: int) -> tuple[str, str]:
    """从 ORM Message 对象或字典提取发言人与按配置截断的正文（不带时间戳/ID 与截断后缀）。"""
    if isinstance(message, Mapping):
        speaker = str(message.get("full_name") or message.get("username") or "")
        body = str(message.get("text") or "")
    else:
        speaker = str(
            getattr(message, "full_name", None) or getattr(message, "username", None) or ""
        )
        body = str(getattr(message, "text", None) or "")
    if max_message_length > 0 and len(body) > max_message_length:
        body = body[:max_message_length]
    return speaker, body


def tokenize_messages_for_search(
    messages: Iterable[Any],
    *,
    max_message_length: int = 500,
) -> str:
    """直接从结构化消息列表生成 search_text（单条按 max_message_length 截断，整块不设上限）。"""
    parts: list[str] = []
    for msg in messages:
        speaker, body = _extract_message_fields(msg, max_message_length)
        if speaker and body:
            parts.append(f"{speaker} {body}")
        elif body:
            parts.append(body)
        elif speaker:
            parts.append(speaker)
    return tokenize_for_search("\n".join(parts), search_mode=True)


def tokenize_chunk_for_search(raw_content: str) -> str:
    """清洗历史分块 raw_content 元数据并生成 search_text（供旧数据回填与兜底使用）。"""
    return tokenize_for_search(clean_chunk_raw_content(raw_content), search_mode=True)


def tokenize_query_for_search(query: str) -> str:
    """对检索查询执行精确模式切词（与索引侧 cut_for_search 配合，兼顾召回与多词权重均衡）。"""
    return tokenize_for_search(
        query.strip(), search_mode=False, fallback_without_stopwords=True
    )
