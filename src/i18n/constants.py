"""国际化常量与支持语言定义（Single Source of Truth）。"""

LOCALE_ZH_CN = "zh-CN"
LOCALE_EN = "en"

SUPPORTED_LOCALES: tuple[str, ...] = (LOCALE_ZH_CN, LOCALE_EN)
DEFAULT_FALLBACK_LOCALE: str = LOCALE_ZH_CN

LOCALE_DIR_NAMES: dict[str, str] = {
    LOCALE_ZH_CN: "zh_CN",
    LOCALE_EN: "en",
}

LOCALE_DISPLAY_NAMES: dict[str, str] = {
    LOCALE_ZH_CN: "简体中文",
    LOCALE_EN: "English",
}

# 全局配置项 `default_language` 的合法小写枚举值
GLOBAL_LANGUAGE_CHOICES: tuple[str, ...] = ("auto", "zh-cn", "en")
