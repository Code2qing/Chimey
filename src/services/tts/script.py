"""TTS 情绪控制提示词构造、LLM `<tts>` 尾块解析、情绪标签剥离与双阈值判定。"""

import re
from typing import Literal

from src.i18n import t
from src.services.tts.types import ResolvedTTSConfig, TTSTriggerDecision

# 匹配完整 <tts ...>...</tts> 块（兼容额外属性），再由 _MODE_ATTR_RE 提取 mode
_TTS_BLOCK_RE = re.compile(r"<tts\b([^>]*)>(.*?)</tts>", re.IGNORECASE | re.DOTALL)
_MODE_ATTR_RE = re.compile(r"""mode\s*=\s*["']?(auto|explicit)["']?""", re.IGNORECASE)
# 仅剥离文末未闭合的 <tts ...> 尾部残留（配合代码块保护，避免误伤正文中出现的示例）
_TRAILING_UNCLOSED_TTS_RE = re.compile(r"(?:^|\n)\s*<tts\b[^>]*>[\s\S]*\Z", re.IGNORECASE)

# 用于掩码 Markdown 围栏代码块与行内代码，避免剥离代码中的字面量 `<tts>`
_CODE_SPAN_MASK_RE = re.compile(r"```[\s\S]*?```|`[^`\n]+`")

# Fish Audio S3 Pro 情绪与风格控制语法
_FISH_BRACKET_CUE_RE = re.compile(r"\[[^\[\]\r\n]{1,120}\]")
_FISH_SCOPED_TAG_RE = re.compile(
    r"</?(?:whisper|emphasis|soft|fast|slow|stress|forceful)\b[^>]*>",
    re.IGNORECASE,
)

# 清洗 Markdown / 链接 / 代码以计算真实可朗读文本
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]+\)")
_BARE_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_MD_FORMAT_RE = re.compile(r"(?:\*\*|__|~~|\|\||[*_#>])")
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z0-9-]+(?:\s+[^>]*)?>")
_EMPTY_PARENS_RE = re.compile(r"[（(]\s*[)）]")
_WHITESPACE_RE = re.compile(r"\s+")


def build_tts_prompt_section(tts_cfg: ResolvedTTSConfig) -> str:
    """根据群组生效的 TTS 能力与双阈值构造注入主 Agent 的系统提示词片段。"""
    auto_rule = (
        f"- Automatic short-text voice: When your reply is brief, conversational, and natural to speak aloud "
        f"(spoken text <= {tts_cfg.auto_max_chars} chars, without code blocks, long lists, or URLs), "
        f'append `<tts mode="auto">...</tts>` at the end of your reply.'
        if tts_cfg.auto_max_chars > 0
        else "- Automatic short-text voice: Disabled for this group. Output `<tts>` ONLY when the user explicitly asks for voice."
    )
    if tts_cfg.emotion_syntax == "fish_s3":
        emotion_rule = (
            "- Emotion & prosody control (natural-language cues): Inside `<tts>`, you may use bracketed natural-language cues "
            "like `[gentle, warm tone]`, `[playful, chuckling softly]`, `[sighs lightly]`, or `[excited]`, "
            "plus scoped tags `<whisper>...</whisper>`, `<soft>...</soft>`, `<emphasis>...</emphasis>`, `<slow>...</slow>`, and `<fast>...</fast>`. "
            "Keep cues natural, restrained, and aligned with the group persona — never spam tags on every word."
        )
    else:
        emotion_rule = (
            "- Spoken script format: The active TTS engine does not support inline emotion markers. "
            "Write clean, natural spoken text inside `<tts>` with NO `[...]` cues or `<whisper>` tags."
        )

    return (
        "\n[Voice Synthesis (TTS) Output Specification]:\n"
        "Voice replies are enabled in this group. Strictly separate the visible text reply from the spoken TTS script:\n"
        "1. [100% Clean Visible Text]: NEVER include emotion markers like `[happy]`, `[whispers]`, or `<whisper>` in your visible text reply, and never mention the `<tts>` tag itself.\n"
        "2. [When to Append `<tts>`]:\n"
        f"{auto_rule}\n"
        f'- Explicit voice request: When the user explicitly asks you to send a voice note, read aloud, or speak in a specific tone, append `<tts mode="explicit">...</tts>` at the very end '
        f'(max {tts_cfg.explicit_max_chars} spoken chars; if the requested passage is longer, keep the full visible text and still output the spoken text inside `<tts mode="explicit">` so the system can validate and notify cleanly).\n'
        "- Do NOT trigger for long explanations, group-history search lists, statistics, or code tutorials.\n"
        "3. [Inside `<tts>`]:\n"
        "- Write natural spoken prose in the same language as your reply, stripping Markdown formatting, URLs, `[view original](msg:...)` links, and code blocks.\n"
        f"{emotion_rule}\n"
    )


def strip_emotion_markers(script: str) -> str:
    """剔除 Fish S3 自然语言方括号指令与成对作用域标签，保留实际朗读正文。"""
    text = _FISH_SCOPED_TAG_RE.sub("", script)
    text = _FISH_BRACKET_CUE_RE.sub("", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def sanitize_text_for_plain_tts(text: str) -> str:
    """将 Markdown/Telegram 展示正文清洗为适合直接朗读的纯口语文本。"""
    cleaned = _CODE_FENCE_RE.sub("", text)
    cleaned = _MD_LINK_RE.sub(lambda m: "" if "(msg:" in m.group(0) else m.group(1), cleaned)
    cleaned = _BARE_URL_RE.sub("", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = _MD_FORMAT_RE.sub("", cleaned)
    cleaned = strip_emotion_markers(cleaned)
    cleaned = _EMPTY_PARENS_RE.sub("", cleaned)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def count_spoken_chars(script: str) -> int:
    """统计实际朗读字数（剔除情绪控制标签与多余空白字符）。"""
    spoken = strip_emotion_markers(script)
    compact = re.sub(r"\s+", "", spoken)
    return len(compact)


def _mask_code_spans(text: str) -> tuple[str, list[str]]:
    """临时用占位符替换围栏代码块与行内代码，保护代码示例中的字面 `<tts>`。"""
    saved: list[str] = []

    def _repl(match: re.Match[str]) -> str:
        idx = len(saved)
        saved.append(match.group(0))
        return f"\x00CODE{idx}\x00"

    return _CODE_SPAN_MASK_RE.sub(_repl, text), saved


def _restore_code_spans(text: str, saved: list[str]) -> str:
    for idx, block in enumerate(saved):
        text = text.replace(f"\x00CODE{idx}\x00", block)
    return text


def _parse_mode_attr(attrs: str) -> Literal["auto", "explicit"]:
    m = _MODE_ATTR_RE.search(attrs or "")
    if m and m.group(1).strip().lower() == "explicit":
        return "explicit"
    return "auto"


def _extract_tts_blocks(raw_reply: str) -> tuple[str, Literal["auto", "explicit"] | None, str]:
    """在保护代码块的前提下提取 `<tts>` 块并从展示正文剥离；若正文被掏空则用纯朗读文本兜底。"""
    masked, saved_code = _mask_code_spans(raw_reply)
    matches = list(_TTS_BLOCK_RE.finditer(masked))
    mode: Literal["auto", "explicit"] | None = None
    script = ""
    if matches:
        last = matches[-1]
        mode = _parse_mode_attr(last.group(1))
        script = _restore_code_spans((last.group(2) or "").strip(), saved_code)
    display_masked = _TTS_BLOCK_RE.sub("", masked)
    display_masked = _TRAILING_UNCLOSED_TTS_RE.sub("", display_masked)
    display = _restore_code_spans(display_masked, saved_code).strip()
    if not display and script:
        display = strip_emotion_markers(script)
    return display, mode, script


def _prepare_final_script(script: str, emotion_syntax: str) -> str:
    if emotion_syntax == "fish_s3":
        return _WHITESPACE_RE.sub(" ", script).strip()
    return strip_emotion_markers(script)


def _build_auto_fallback_decision(
    display_text: str, auto_max_chars: int
) -> TTSTriggerDecision:
    """LLM 未输出 `<tts>` 块时的短文本自动语音兜底判定。"""
    if auto_max_chars <= 0:
        return TTSTriggerDecision(should_synthesize=False, skip_reason="fallback_auto_disabled")
    if not display_text:
        return TTSTriggerDecision(should_synthesize=False, skip_reason="fallback_empty_text")
    if "```" in display_text:
        return TTSTriggerDecision(should_synthesize=False, skip_reason="fallback_code_block")
    plain = sanitize_text_for_plain_tts(display_text)
    char_count = len(re.sub(r"\s+", "", plain))
    if char_count == 0:
        return TTSTriggerDecision(
            should_synthesize=False, spoken_char_count=0, skip_reason="fallback_empty_spoken"
        )
    if char_count > auto_max_chars:
        return TTSTriggerDecision(
            should_synthesize=False,
            spoken_char_count=char_count,
            skip_reason="fallback_over_limit",
        )
    return TTSTriggerDecision(
        should_synthesize=True,
        mode="auto",
        script=plain,
        spoken_char_count=char_count,
    )


def parse_tts_directive(
    raw_reply: str,
    tts_cfg: ResolvedTTSConfig | None,
    *,
    locale: str | None = None,
) -> tuple[str, TTSTriggerDecision]:
    """从原始 LLM 输出中剥离 `<tts>` 块，并依据双阈值给出最终合成决策。"""
    display_text, mode, raw_script = _extract_tts_blocks(raw_reply or "")
    if tts_cfg is None:
        return display_text, TTSTriggerDecision(should_synthesize=False, skip_reason="tts_disabled")

    if mode is None:
        return display_text, _build_auto_fallback_decision(display_text, tts_cfg.auto_max_chars)

    spoken_count = count_spoken_chars(raw_script)
    if spoken_count == 0:
        return display_text, TTSTriggerDecision(
            should_synthesize=False, mode=mode, skip_reason="empty_spoken_text"
        )

    if mode == "explicit":
        if spoken_count > tts_cfg.explicit_max_chars:
            notice = t(
                "tts.explicit_over_limit",
                locale,
                spoken=spoken_count,
                limit=tts_cfg.explicit_max_chars,
            )
            return display_text, TTSTriggerDecision(
                should_synthesize=False,
                mode="explicit",
                spoken_char_count=spoken_count,
                notice=notice,
                skip_reason="explicit_over_limit",
            )
        final_script = _prepare_final_script(raw_script, tts_cfg.emotion_syntax)
        return display_text, TTSTriggerDecision(
            should_synthesize=bool(final_script),
            mode="explicit",
            script=final_script,
            spoken_char_count=spoken_count,
            skip_reason=None if final_script else "empty_final_script",
        )

    if tts_cfg.auto_max_chars <= 0:
        return display_text, TTSTriggerDecision(
            should_synthesize=False,
            mode="auto",
            spoken_char_count=spoken_count,
            skip_reason="auto_disabled",
        )
    if spoken_count > tts_cfg.auto_max_chars:
        return display_text, TTSTriggerDecision(
            should_synthesize=False,
            mode="auto",
            spoken_char_count=spoken_count,
            skip_reason="auto_over_limit",
        )
    final_script = _prepare_final_script(raw_script, tts_cfg.emotion_syntax)
    return display_text, TTSTriggerDecision(
        should_synthesize=bool(final_script),
        mode="auto",
        script=final_script,
        spoken_char_count=spoken_count,
        skip_reason=None if final_script else "empty_final_script",
    )
