"""TTS 情绪控制提示词构造、LLM `<tts>` 尾块解析、情绪标签剥离与双阈值判定。"""

import re
from typing import Literal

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
        f"- 短文本自动语音：当你的回答本身是简短、自然、适合口语朗读的日常交流或短评（纯口语正文不超过 {tts_cfg.auto_max_chars} 字，且不含代码块、长清单、网址链接）时，在回复末尾附加 `<tts mode=\"auto\">...</tts>`。"
        if tts_cfg.auto_max_chars > 0
        else "- 短文本自动语音：本群当前未开启自动短文本语音，请仅在用户明确要求语音时才输出 `<tts>` 块。"
    )
    if tts_cfg.emotion_syntax == "fish_s3":
        emotion_rule = (
            "- 情绪与语气控制（自然语言指令）：在 `<tts>` 内部，可用英文或中文方括号 `[自然语言描述]` 指挥语调、情绪与呼吸感"
            "（例如 `[gentle, warm tone]`、`[playful, chuckling softly]`、`[sighs lightly]`、`[excited]`），"
            "并可对局部词语使用成对标签 `<whisper>...</whisper>`、`<soft>...</soft>`、`<emphasis>...</emphasis>`、`<slow>...</slow>`、`<fast>...</fast>`。"
            "情绪控制应贴合当前群人设与语境，自然克制，切忌逐词堆砌。"
        )
    else:
        emotion_rule = (
            "- 语音稿格式：当前语音引擎不支持内联情绪标记，`<tts>` 内部请仅写自然流畅的纯口语文本，严禁添加任何 `[...]` 或 `<whisper>` 等控制标签。"
        )

    return (
        "\n【语音生成（TTS）输出规范】：\n"
        "本群已启用语音回复功能。请严格遵循以下展示正文与语音稿分离规则：\n"
        "1. 【正文 100% 干净】：你的正常文字回复严禁混入任何 `[happy]`、`[whispers]`、`<whisper>` 等情绪控制标签，也不要提及 `<tts>` 标签的存在。\n"
        "2. 【何时附加 `<tts>` 尾块】：\n"
        f"{auto_rule}\n"
        f"- 主动要求语音：当用户明确要求你发语音、念出来、用某种语气说话或朗读内容时，在回复最末尾附加 `<tts mode=\"explicit\">...</tts>`（实际朗读字数上限 {tts_cfg.explicit_max_chars} 字；若用户要求朗读的内容本身超长，请保持正文完整，并在 `<tts mode=\"explicit\">` 中按实际待朗读正文输出以便系统统一校验与提示）。\n"
        "- 不触发场景：普通长文本解答、群历史检索清单、数据统计、代码教程等，不要输出 `<tts>` 块。\n"
        "3. 【`<tts>` 内部写法】：\n"
        "- 写成自然口语，剔除 Markdown 标记、网址 URL、`[查看原文](msg:...)` 链接与代码块。\n"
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
            notice = (
                f"🔇 语音内容较长（约 {spoken_count} 字，超过本群 {tts_cfg.explicit_max_chars} 字上限），"
                "本次仅以文字回复。"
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
