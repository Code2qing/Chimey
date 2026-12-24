#!/usr/bin/env bash
# 部署脚本双语辅助工具（兼容 Bash 3.2+ / macOS / Linux）
# 优先级：--lang / CHIMEY_LANG > LC_ALL / LC_MESSAGES / LANG（zh* -> zh，其余 -> en）

deploy_normalize_lang() {
    local raw=""
    raw="$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]' | tr '_' '-')"
    case "$raw" in
        zh|zh-*) printf 'zh' ;;
        en|en-*) printf 'en' ;;
        *)       printf '' ;;
    esac
}

deploy_detect_system_lang() {
    local locale_raw="${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}"
    local lower=""
    lower="$(printf '%s' "$locale_raw" | tr '[:upper:]' '[:lower:]')"
    case "$lower" in
        zh*) printf 'zh' ;;
        *)   printf 'en' ;;
    esac
}

deploy_init_lang() {
    local explicit="${1:-}"
    local resolved=""
    if [[ -n "$explicit" ]]; then
        resolved="$(deploy_normalize_lang "$explicit")"
        if [[ -z "$resolved" ]]; then
            printf "[ERROR] Unsupported language: %s (expected: en or zh)\n" "$explicit" >&2
            exit 1
        fi
        DEPLOY_LANG_EXPLICIT=1
    elif [[ -n "${CHIMEY_LANG:-}" ]]; then
        resolved="$(deploy_normalize_lang "$CHIMEY_LANG")"
        [[ -n "$resolved" ]] && DEPLOY_LANG_EXPLICIT=1
    fi

    if [[ -z "$resolved" ]]; then
        resolved="$(deploy_detect_system_lang)"
        DEPLOY_LANG_EXPLICIT="${DEPLOY_LANG_EXPLICIT:-0}"
    fi

    DEPLOY_LANG="$resolved"
    export DEPLOY_LANG CHIMEY_LANG="$resolved"
}

# 按当前 DEPLOY_LANG 输出中文或英文：L "<zh>" "<en>"
L() {
    if [[ "${DEPLOY_LANG:-en}" == "zh" ]]; then
        printf '%s' "$1"
    else
        printf '%s' "$2"
    fi
}

# 将 DEPLOY_LANG 映射为后端 DEFAULT_LANGUAGE 值（zh-CN / en）
deploy_default_bot_language() {
    if [[ "${DEPLOY_LANG:-en}" == "zh" ]]; then
        printf 'zh-CN'
    else
        printf 'en'
    fi
}

if [[ -z "${DEPLOY_LANG:-}" ]]; then
    deploy_init_lang ""
fi
