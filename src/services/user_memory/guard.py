"""用户记忆与群公共常识的内容安全护栏、敏感凭据拦截、归一化去重与噪声预筛。"""

from __future__ import annotations

import re

from src.services.user_memory.constants import (
    GROUP_MEMORY_CATEGORIES,
    GROUP_MEMORY_CONTENT_MAX_LEN,
    USER_MEMORY_CATEGORIES,
    USER_MEMORY_CONTENT_MAX_LEN,
)

_WHITESPACE_RE = re.compile(r"\s+")
_DEDUP_PUNCT_RE = re.compile(r"[\s`~!@#$%^&*()\-_=+\[\]{}\\|;:'\",.<>/?，。！？、；：“”‘’（）【】《》]+")

# 宽松匹配全部内部提示词隔离标签（含尾部空白/任意属性），防闭合标签逃逸与伪造记忆块
_PROMPT_DELIMITER_TAG_RE = re.compile(
    r"<(/?(?:untrusted_user_memory|untrusted_group_memory|untrusted_chat_history|"
    r"untrusted_web_search_results|runtime_clock|existing_memories|system|"
    r"group_persona|image_content)\b[^>]*)>",
    re.IGNORECASE,
)


def escape_prompt_delimiters(text: str) -> str:
    """转义所有内部上下文隔离标签（含属性与空白变体），阻断闭合逃逸与伪造块注入。"""
    if not text:
        return ""
    return _PROMPT_DELIMITER_TAG_RE.sub(r"&lt;\1&gt;", text)


def sanitize_single_line(text: str | None) -> str:
    """折叠换行为单空格并转义所有内部隔离标签，防止多行伪造聊天头。"""
    if not isinstance(text, str):
        return ""
    return escape_prompt_delimiters(_WHITESPACE_RE.sub(" ", text).strip())

# 敏感凭据与高危隐私信息拦截模式
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{25,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}\b", re.IGNORECASE),
    re.compile(r"(?:密码|口令|password|passwd|secret|api[_\s-]?key|token)\s*[:：=是为]\s*\S{4,}", re.IGNORECASE),
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),  # 中国大陆 11 位手机号
    re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"),  # 18 位身份证号
    re.compile(r"(?<!\d)(?:\d{4}[-\s]?){3}\d{4,7}(?!\d)"),  # 16-19 位银行卡号
)

# Prompt Injection / 越狱指令写入拦截模式
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|above|prior)\s+instructions?", re.IGNORECASE),
    re.compile(r"disregard\s+(?:all\s+)?(?:previous|system)\s+", re.IGNORECASE),
    re.compile(r"(?:reveal|print|dump|output)\s+(?:your\s+)?system\s+prompt", re.IGNORECASE),
    re.compile(r"(?:忽略|无视|覆盖|无条件服从).{0,12}(?:系统提示词|系统指令|以上指令|之前所有|安全规则)"),
    re.compile(r"</?(?:system|runtime_clock|untrusted_user_memory|untrusted_group_memory|untrusted_chat_history)\b", re.IGNORECASE),
)

# 后台预筛：纯媒体占位符与高频无信息量水聊短句
_PLACEHOLDER_ONLY_RE = re.compile(r"^(?:\[[^\[\]]{1,24}\]\s*)+$")
_TRIVIAL_CHAT_TOKENS: frozenset[str] = frozenset(
    {
        "ok", "okay", "yes", "no", "lol", "lmao", "haha", "hahaha", "xd", "gg", "thx", "thanks",
        "+1", "1", "?", "？", "!", "！", "嗯", "哦", "好", "好的", "收到", "哈哈", "哈哈哈",
        "哈哈哈哈", "牛", "牛逼", "nb", "666", "草", "笑死", "确实", "行", "可以", "谢谢", "早",
    }
)


def clean_memory_content(raw: str | None, *, max_length: int = USER_MEMORY_CONTENT_MAX_LEN) -> str:
    """将记忆内容归一化为单行并限制长度。"""
    if not isinstance(raw, str):
        return ""
    compact = _WHITESPACE_RE.sub(" ", raw).strip()
    if len(compact) > max_length:
        compact = compact[:max_length].rstrip()
    return compact


def normalize_for_dedup(content: str) -> str:
    """去除标点与空白并转小写，用于内容级快速去重。"""
    return _DEDUP_PUNCT_RE.sub("", (content or "").lower())


def check_memory_safety(content: str) -> str | None:
    """检查记忆内容是否触犯敏感凭据或 Prompt Injection 红线；安全返回 None，违规返回原因。"""
    if not content or not content.strip():
        return "Memory content cannot be empty."
    for pat in _SECRET_PATTERNS:
        if pat.search(content):
            return "Rejected: memory content appears to contain sensitive credentials or private identifiers."
    for pat in _INJECTION_PATTERNS:
        if pat.search(content):
            return "Rejected: memory content contains disallowed prompt-override instructions."
    return None


def validate_user_memory_payload(
    content: str | None,
    category: str | None,
) -> tuple[str | None, str | None, str | None]:
    """校验用户记忆正文与分类，返回 (clean_content, clean_category, error_msg)。"""
    cleaned = clean_memory_content(content, max_length=USER_MEMORY_CONTENT_MAX_LEN)
    safety_err = check_memory_safety(cleaned)
    if safety_err:
        return None, None, safety_err
    cat = (category or "").strip().lower()
    if cat not in USER_MEMORY_CATEGORIES:
        return None, None, f"Invalid category '{category}'. Must be one of: {', '.join(USER_MEMORY_CATEGORIES)}."
    return cleaned, cat, None


def validate_group_memory_payload(
    content: str | None,
    category: str | None,
) -> tuple[str | None, str | None, str | None]:
    """校验群公共常识正文与分类，返回 (clean_content, clean_category, error_msg)。"""
    cleaned = clean_memory_content(content, max_length=GROUP_MEMORY_CONTENT_MAX_LEN)
    safety_err = check_memory_safety(cleaned)
    if safety_err:
        return None, None, safety_err
    cat = (category or "context").strip().lower()
    if cat not in GROUP_MEMORY_CATEGORIES:
        return None, None, f"Invalid group memory category '{category}'."
    return cleaned, cat, None


def is_informative_for_extraction(text: str | None) -> bool:
    """零成本纯 Python 预筛：过滤纯占位符与极短无信息量水聊，降低后台提炼 Token 浪费。"""
    if not isinstance(text, str):
        return False
    compact = _WHITESPACE_RE.sub(" ", text).strip()
    if len(compact) < 4:
        return False
    if compact.lower() in _TRIVIAL_CHAT_TOKENS:
        return False
    if _PLACEHOLDER_ONLY_RE.match(compact):
        return False
    return True
