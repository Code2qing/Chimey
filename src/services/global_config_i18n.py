"""全局配置分类与参数元数据的本地化文本解析辅助函数。"""

from __future__ import annotations

from src.i18n import t
from src.services.global_config_specs import ConfigCategoryMeta, ConfigSpec

_UNIT_KEYS: dict[str, str] = {
    "轮": "gcfg.unit.rounds",
    "天": "gcfg.unit.days",
    "条": "gcfg.unit.items",
    "字": "gcfg.unit.chars",
}


def get_category_title(meta: ConfigCategoryMeta, locale: str | None = None) -> str:
    return t(f"gcfg.cat.{meta.key}.title", locale)


def get_category_short_label(meta: ConfigCategoryMeta, locale: str | None = None) -> str:
    return t(f"gcfg.cat.{meta.key}.short", locale)


def get_category_description(meta: ConfigCategoryMeta, locale: str | None = None) -> str:
    return t(f"gcfg.cat.{meta.key}.desc", locale)


def get_category_parent_label(meta: ConfigCategoryMeta, locale: str | None = None) -> str | None:
    if not meta.parent_label:
        return None
    key = f"gcfg.cat.{meta.key}.parent"
    rendered = t(key, locale)
    return meta.parent_label if rendered == key else rendered


def get_spec_label(spec: ConfigSpec, locale: str | None = None) -> str:
    return t(f"gcfg.spec.{spec.key}.label", locale)


def get_spec_hint(spec: ConfigSpec, locale: str | None = None) -> str:
    return t(f"gcfg.spec.{spec.key}.hint", locale)


def get_spec_unit(spec: ConfigSpec, locale: str | None = None) -> str:
    if not spec.unit:
        return ""
    unit_key = _UNIT_KEYS.get(spec.unit)
    return t(unit_key, locale) if unit_key else spec.unit
