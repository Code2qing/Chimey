"""仓库本地示例模板与厂商预设统一加载模块（Single Source of Truth）。"""

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

_DEFAULT_TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "templates"


@dataclass(frozen=True, slots=True)
class PersonaTemplate:
    """示例预设人设模板。"""

    name: str
    description: str | None
    prompt: str
    recommended_voice_name: str | None = None


@dataclass(frozen=True, slots=True)
class TTSVoiceTemplate:
    """TTS 示例音色模板。"""

    display_name: str
    model_key: str
    voice_id: str = ""
    emotion_syntax: str = "fish_s3"
    speed: float = 1.0
    response_format: str = "opus"
    price_per_m_bytes: float = 0.0


@dataclass(frozen=True, slots=True)
class TTSProviderTemplate:
    """TTS 厂商预设及其推荐音色列表。"""

    id: str
    name: str
    protocol: str
    api_base: str
    extra_headers: dict[str, str] = field(default_factory=dict)
    hint: str = ""
    voices: tuple[TTSVoiceTemplate, ...] = ()


@dataclass(frozen=True, slots=True)
class LLMProviderTemplate:
    """LLM 厂商预设模板。"""

    id: str
    name: str
    protocol: str
    api_base: str
    hint: str = ""
    example_models: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EmbeddingProviderTemplate:
    """Embedding 厂商接入向导模板。"""

    id: str
    name: str
    requires_account_id: bool
    api_base: str
    api_base_template: str
    default_model: str
    default_query_instruction: str = ""
    default_dimensions: int = 1024
    hint: str = ""

    def resolve_api_base(self, account_id: str | None = None) -> str:
        """按是否需要 Account ID 解析最终 API Base 地址。"""
        if self.requires_account_id and self.api_base_template:
            clean_id = (account_id or "").strip()
            return self.api_base_template.format(account_id=clean_id)
        return self.api_base


@dataclass(frozen=True, slots=True)
class RerankProviderTemplate:
    """Rerank 厂商接入向导模板。"""

    id: str
    name: str
    protocol: str
    requires_account_id: bool
    api_base: str
    api_base_template: str
    default_model: str
    hint: str = ""

    def resolve_api_base(self, account_id: str | None = None) -> str:
        """按是否需要 Account ID 解析最终 Rerank API Base 地址。"""
        if self.requires_account_id and self.api_base_template:
            clean_id = (account_id or "").strip()
            return self.api_base_template.format(account_id=clean_id)
        return self.api_base


def get_templates_dir() -> Path:
    """解析本地模板目录（优先环境变量 CHIMEY_TEMPLATES_DIR，默认仓库根 templates/）。"""
    override = os.environ.get("CHIMEY_TEMPLATES_DIR", "").strip()
    return Path(override) if override else _DEFAULT_TEMPLATES_DIR


def _load_json_file(filename: str) -> dict[str, Any]:
    path = get_templates_dir() / filename
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


@lru_cache(maxsize=8)
def _load_personas_cached(base_dir: str) -> tuple[PersonaTemplate, ...]:
    data = _load_json_file("personas.json")
    raw_items = data.get("personas", [])
    result: list[PersonaTemplate] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if not name or not prompt:
            continue
        desc_raw = item.get("description")
        desc = str(desc_raw).strip() if desc_raw is not None and str(desc_raw).strip() else None
        voice_raw = item.get("recommended_voice_name")
        voice = str(voice_raw).strip() if voice_raw is not None and str(voice_raw).strip() else None
        result.append(
            PersonaTemplate(
                name=name,
                description=desc,
                prompt=prompt,
                recommended_voice_name=voice,
            )
        )
    return tuple(result)


@lru_cache(maxsize=8)
def _load_tts_presets_cached(base_dir: str) -> tuple[TTSProviderTemplate, ...]:
    data = _load_json_file("tts_presets.json")
    providers: list[TTSProviderTemplate] = []
    for item in data.get("providers", []):
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        api_base = str(item.get("api_base") or "").strip()
        if not pid or not name or not api_base:
            continue
        voices = tuple(_parse_tts_voice_template(v) for v in item.get("voices", []) if isinstance(v, dict))
        valid_voices = tuple(v for v in voices if v is not None)
        headers = item.get("extra_headers")
        providers.append(
            TTSProviderTemplate(
                id=pid,
                name=name,
                protocol=str(item.get("protocol") or "openai_compat").strip(),
                api_base=api_base,
                extra_headers=dict(headers) if isinstance(headers, dict) else {},
                hint=str(item.get("hint") or "").strip(),
                voices=valid_voices,
            )
        )
    return tuple(providers)


def _parse_tts_voice_template(raw: dict[str, Any]) -> TTSVoiceTemplate | None:
    display_name = str(raw.get("display_name") or "").strip()
    model_key = str(raw.get("model_key") or "").strip()
    if not display_name or not model_key:
        return None
    return TTSVoiceTemplate(
        display_name=display_name,
        model_key=model_key,
        voice_id=str(raw.get("voice_id") or "").strip(),
        emotion_syntax=str(raw.get("emotion_syntax") or "fish_s3").strip(),
        speed=float(raw.get("speed", 1.0)),
        response_format=str(raw.get("response_format") or "opus").strip(),
        price_per_m_bytes=float(raw.get("price_per_m_bytes", 0.0)),
    )


@lru_cache(maxsize=8)
def _load_llm_presets_cached(base_dir: str) -> tuple[LLMProviderTemplate, ...]:
    data = _load_json_file("llm_providers.json")
    providers: list[LLMProviderTemplate] = []
    for item in data.get("providers", []):
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        api_base = str(item.get("api_base") or "").strip()
        if not pid or not name or not api_base:
            continue
        examples = tuple(str(m).strip() for m in item.get("example_models", []) if str(m).strip())
        providers.append(
            LLMProviderTemplate(
                id=pid,
                name=name,
                protocol=str(item.get("protocol") or "openai_compat").strip(),
                api_base=api_base,
                hint=str(item.get("hint") or "").strip(),
                example_models=examples,
            )
        )
    return tuple(providers)


@lru_cache(maxsize=8)
def _load_retrieval_presets_cached(
    base_dir: str,
) -> tuple[tuple[EmbeddingProviderTemplate, ...], tuple[RerankProviderTemplate, ...]]:
    data = _load_json_file("retrieval_providers.json")
    embed_items: list[EmbeddingProviderTemplate] = []
    for item in data.get("embedding", []):
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not pid or not name:
            continue
        embed_items.append(
            EmbeddingProviderTemplate(
                id=pid,
                name=name,
                requires_account_id=bool(item.get("requires_account_id", False)),
                api_base=str(item.get("api_base") or "").strip(),
                api_base_template=str(item.get("api_base_template") or "").strip(),
                default_model=str(item.get("default_model") or "").strip(),
                default_query_instruction=str(item.get("default_query_instruction") or ""),
                default_dimensions=int(item.get("default_dimensions", 1024)),
                hint=str(item.get("hint") or "").strip(),
            )
        )

    rerank_items: list[RerankProviderTemplate] = []
    for item in data.get("rerank", []):
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not pid or not name:
            continue
        rerank_items.append(
            RerankProviderTemplate(
                id=pid,
                name=name,
                protocol=str(item.get("protocol") or "standard").strip(),
                requires_account_id=bool(item.get("requires_account_id", False)),
                api_base=str(item.get("api_base") or "").strip(),
                api_base_template=str(item.get("api_base_template") or "").strip(),
                default_model=str(item.get("default_model") or "").strip(),
                hint=str(item.get("hint") or "").strip(),
            )
        )
    return tuple(embed_items), tuple(rerank_items)


def load_persona_templates() -> tuple[PersonaTemplate, ...]:
    return _load_personas_cached(str(get_templates_dir()))


def load_tts_provider_templates() -> tuple[TTSProviderTemplate, ...]:
    return _load_tts_presets_cached(str(get_templates_dir()))


def get_tts_provider_template(template_id: str) -> TTSProviderTemplate | None:
    for tpl in load_tts_provider_templates():
        if tpl.id == template_id:
            return tpl
    return None


def match_tts_provider_template_by_base(api_base: str) -> TTSProviderTemplate | None:
    """按供应商 API Base 尝试匹配对应的 TTS 预设模板，未命中返回 None。"""
    norm = (api_base or "").strip().rstrip("/").lower()
    if not norm:
        return None
    for tpl in load_tts_provider_templates():
        if tpl.api_base.rstrip("/").lower() == norm:
            return tpl
    if "fish.audio" in norm:
        return get_tts_provider_template("fish_audio")
    if "openai.com" in norm:
        return get_tts_provider_template("openai_tts")
    return None


def load_llm_provider_templates() -> tuple[LLMProviderTemplate, ...]:
    return _load_llm_presets_cached(str(get_templates_dir()))


def get_llm_provider_template(template_id: str) -> LLMProviderTemplate | None:
    for tpl in load_llm_provider_templates():
        if tpl.id == template_id:
            return tpl
    return None


def load_embedding_provider_templates() -> tuple[EmbeddingProviderTemplate, ...]:
    return _load_retrieval_presets_cached(str(get_templates_dir()))[0]


def get_embedding_provider_template(template_id: str) -> EmbeddingProviderTemplate | None:
    for tpl in load_embedding_provider_templates():
        if tpl.id == template_id:
            return tpl
    return None


def load_rerank_provider_templates() -> tuple[RerankProviderTemplate, ...]:
    return _load_retrieval_presets_cached(str(get_templates_dir()))[1]


def get_rerank_provider_template(template_id: str) -> RerankProviderTemplate | None:
    for tpl in load_rerank_provider_templates():
        if tpl.id == template_id:
            return tpl
    return None


def clear_template_caches() -> None:
    """清空模板加载缓存（用于测试或热重载）。"""
    _load_personas_cached.cache_clear()
    _load_tts_presets_cached.cache_clear()
    _load_llm_presets_cached.cache_clear()
    _load_retrieval_presets_cached.cache_clear()
