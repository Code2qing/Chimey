"""TTS 情绪提示词构造、`<tts>` 解析剥离、字数统计与双阈值判定单元测试。"""

from src.services.tts.script import (
    build_tts_prompt_section,
    count_spoken_chars,
    parse_tts_directive,
    strip_emotion_markers,
)
from src.services.tts.types import ResolvedTTSConfig


def _make_cfg(
    *,
    emotion_syntax: str = "fish_s3",
    auto_max_chars: int = 80,
    explicit_max_chars: int = 300,
) -> ResolvedTTSConfig:
    return ResolvedTTSConfig(
        provider_name="Fish Audio",
        protocol="openai_compat",
        api_base="https://api.fish.audio/compat/v1",
        api_key="sk-fish",
        extra_headers={},
        voice_db_id=1,
        voice_display_name="温柔女声",
        voice_source="global",
        model_key="fish-audio/s3-pro",
        voice_id="v1",
        emotion_syntax=emotion_syntax,
        speed=1.0,
        response_format="opus",
        price_per_m_bytes=0.0,
        auto_max_chars=auto_max_chars,
        explicit_max_chars=explicit_max_chars,
    )


def test_build_tts_prompt_section_adapts_to_emotion_syntax_and_auto_mode():
    s3_prompt = build_tts_prompt_section(_make_cfg(emotion_syntax="fish_s3", auto_max_chars=60))
    assert "natural-language cues" in s3_prompt
    assert "<whisper>" in s3_prompt
    assert "60 chars" in s3_prompt

    plain_prompt = build_tts_prompt_section(_make_cfg(emotion_syntax="none", auto_max_chars=0))
    assert "Disabled for this group" in plain_prompt
    assert "NO `[...]` cues" in plain_prompt


def test_strip_emotion_markers_and_spoken_char_count():
    script = "[whispers sweetly] 别告诉别人哦！<whisper>我真的很开心</whisper> [chuckling softly]"
    assert strip_emotion_markers(script) == "别告诉别人哦！我真的很开心"
    assert count_spoken_chars(script) == len("别告诉别人哦！我真的很开心")


def test_parse_explicit_tts_within_and_over_limit():
    cfg = _make_cfg(auto_max_chars=20, explicit_max_chars=50)
    raw_ok = (
        "辛苦啦，早点休息哦！\n"
        '<tts mode="explicit">[gentle, warm tone] 辛苦啦，<soft>早点休息哦</soft>！</tts>'
    )
    display, dec = parse_tts_directive(raw_ok, cfg)
    assert display == "辛苦啦，早点休息哦！"
    assert dec.should_synthesize is True
    assert dec.mode == "explicit"
    assert "[gentle, warm tone]" in dec.script
    assert dec.notice is None

    long_spoken = "啊" * 55
    raw_over = f"这是完整长文本。\n<tts mode=\"explicit\">[excited] {long_spoken}</tts>"
    display2, dec2 = parse_tts_directive(raw_over, cfg)
    assert display2 == "这是完整长文本。"
    assert dec2.should_synthesize is False
    assert dec2.mode == "explicit"
    assert dec2.skip_reason == "explicit_over_limit"
    assert dec2.notice is not None and "50 字上限" in dec2.notice


def test_parse_auto_tts_and_fallback_behavior():
    cfg = _make_cfg(auto_max_chars=30, explicit_max_chars=200)

    # 1. 短文本带 <tts mode="auto"> 正常触发
    display, dec = parse_tts_directive('笑死我了！\n<tts mode="auto">[laughing] 笑死我了！</tts>', cfg)
    assert display == "笑死我了！"
    assert dec.should_synthesize is True
    assert dec.mode == "auto"

    # 2. 短文本漏写 <tts> 块 -> 自动兜底合成干净纯文本
    display_fb, dec_fb = parse_tts_directive("今天天气**真不错**（[查看原文](msg:100)）", cfg)
    assert display_fb == "今天天气**真不错**（[查看原文](msg:100)）"
    assert dec_fb.should_synthesize is True
    assert dec_fb.mode == "auto"
    assert "msg:100" not in dec_fb.script
    assert "**" not in dec_fb.script

    # 3. 含代码块不触发自动兜底
    _, dec_code = parse_tts_directive("```python\nprint(1)\n```", cfg)
    assert dec_code.should_synthesize is False

    # 4. auto 超出字数上限时静默跳过并标记 auto_over_limit
    long_auto = "哈" * 35
    display_over, dec_over = parse_tts_directive(f'正文\n<tts mode="auto">[happy] {long_auto}</tts>', cfg)
    assert display_over == "正文"
    assert dec_over.should_synthesize is False
    assert dec_over.skip_reason == "auto_over_limit"

    # 5. auto_max_chars=0 时仅主动模式生效
    cfg_explicit_only = _make_cfg(auto_max_chars=0, explicit_max_chars=200)
    _, dec_disabled = parse_tts_directive('早安！<tts mode="auto">[happy] 早安！</tts>', cfg_explicit_only)
    assert dec_disabled.should_synthesize is False


def test_parse_strips_unclosed_tts_tag_and_sanitizes_none_syntax():
    cfg_none = _make_cfg(emotion_syntax="none")
    raw = '你好呀！\n<tts mode="explicit">[happy] <whisper>你好呀</whisper>！</tts>'
    display, dec = parse_tts_directive(raw, cfg_none)
    assert display == "你好呀！"
    assert dec.should_synthesize is True
    assert dec.script == "你好呀！"

    raw_unclosed = "正文内容\n<tts mode=\"auto\">[happy] 漏了闭合"
    display_u, _ = parse_tts_directive(raw_unclosed, cfg_none)
    assert display_u == "正文内容"


def test_parse_preserves_code_blocks_handles_extra_attrs_and_empty_body_fallback():
    cfg = _make_cfg(emotion_syntax="fish_s3", auto_max_chars=50, explicit_max_chars=200)

    # 1. 代码块与行内代码中的 <tts> 字面示例不受影响
    code_reply = "你可以这样写 `<tts>` 标签：\n```xml\n<tts mode=\"auto\">示例</tts>\n```"
    display_code, dec_code = parse_tts_directive(code_reply, cfg)
    assert display_code == code_reply
    assert dec_code.should_synthesize is False

    # 2. 兼容 <tts> 额外属性，且全回复仅有 <tts> 块时自动用纯文本兜底避免空消息崩溃
    only_tts = '<tts mode="explicit" lang="zh">[gentle, warm tone] 晚安，好梦！</tts>'
    display_only, dec_only = parse_tts_directive(only_tts, cfg)
    assert display_only == "晚安，好梦！"
    assert dec_only.should_synthesize is True
    assert dec_only.mode == "explicit"

    # 3. tts_cfg=None 时也安全剥离标签且不触发合成
    display_off, dec_off = parse_tts_directive('你好\n<tts mode="auto">你好</tts>', None)
    assert display_off == "你好"
    assert dec_off.should_synthesize is False

    # 4. 清洗 [查看原文](msg:...) 后不残留空括号，且纯链接不触发兜底
    _, dec_fb = parse_tts_directive("今天很开心（[查看原文](msg:42)）", cfg)
    assert dec_fb.should_synthesize is True
    assert dec_fb.script == "今天很开心"

    _, dec_url = parse_tts_directive("https://example.com/docs", cfg)
    assert dec_url.should_synthesize is False
