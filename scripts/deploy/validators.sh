#!/usr/bin/env bash
# 配置字段格式校验与软性在线预检工具

# 校验单个 Telegram Bot Token 格式：<数字>:<至少20位字母数字_- >
validate_single_bot_token() {
    local token="$1"
    if [[ "$token" == "1234567890:ABCdefGHIjklMNOpqrSTUvwxYZ" ]]; then
        ui_warn "$(L "检测到 .env.example 中的示例占位 Token，请输入真实 Bot Token。" "Placeholder token from .env.example detected. Please enter a real Bot Token.")"
        return 1
    fi
    if [[ ! "$token" =~ ^[0-9]{5,15}:[A-Za-z0-9_-]{20,}$ ]]; then
        ui_warn "$(L "Bot Token 格式不正确（应类似 1234567890:AAH...）" "Invalid Bot Token format (expected e.g. 1234567890:AAH...)"): $(ui_mask_secret "$token")"
        return 1
    fi
    return 0
}

# 校验逗号分隔的一个或多个 Bot Token，去重并规范化后通过 REPLY 返回
validate_bot_tokens_csv() {
    local raw="$1"
    local normalized=""
    local count=0
    local tok=""
    local IFS=','

    for tok in $raw; do
        tok="$(str_trim "$tok")"
        [[ -z "$tok" ]] && continue
        validate_single_bot_token "$tok" || return 1
        case ",${normalized}," in
            *",${tok},"*) ;;
            *)
                normalized="${normalized:+${normalized},}${tok}"
                count=$((count + 1))
                ;;
        esac
    done

    if [[ "$count" -eq 0 ]]; then
        ui_warn "$(L "至少需要填写一个有效的 Telegram Bot Token。" "At least one valid Telegram Bot Token is required.")"
        return 1
    fi
    REPLY="$normalized"
    return 0
}

# 校验逗号分隔的超管 User ID（纯正整数）
validate_super_admin_ids() {
    local raw="$1"
    local normalized=""
    local count=0
    local uid=""
    local IFS=','

    for uid in $raw; do
        uid="$(str_trim "$uid")"
        [[ -z "$uid" ]] && continue
        if [[ ! "$uid" =~ ^[1-9][0-9]*$ ]]; then
            ui_warn "$(L "超管 ID 必须是正整数（可用 @userinfobot 获取），发现非法值: $uid" "Super Admin ID must be a positive integer (get via @userinfobot); invalid: $uid")"
            return 1
        fi
        case ",${normalized}," in
            *",${uid},"*) ;;
            *)
                normalized="${normalized:+${normalized},}${uid}"
                count=$((count + 1))
                ;;
        esac
    done

    if [[ "$count" -eq 0 ]]; then
        ui_warn "$(L "至少需要填写一个超级管理员 Telegram User ID。" "At least one Super Admin Telegram User ID is required.")"
        return 1
    fi
    REPLY="$normalized"
    return 0
}

# 校验 Fernet 密钥（32 字节 URL-safe Base64 -> 44 字符且末尾为 '='）
validate_fernet_key() {
    local key="$1"
    if [[ "${#key}" -ne 44 || ! "$key" =~ ^[A-Za-z0-9_-]{43}=$ ]]; then
        ui_warn "$(L "加密密钥格式无效：必须为 32 字节 URL-safe Base64 字符串（44 字符且以 '=' 结尾）。" "Invalid encryption key: must be a 32-byte URL-safe Base64 string (44 chars ending in '=').")"
        return 1
    fi
    if command -v python3 >/dev/null 2>&1; then
        if ! python3 - "$key" <<'PY' >/dev/null 2>&1
import base64, sys
raw = base64.urlsafe_b64decode(sys.argv[1].encode("ascii"))
sys.exit(0 if len(raw) == 32 else 1)
PY
        then
            ui_warn "$(L "加密密钥 Base64 解码长度不为 32 字节。" "Encryption key does not decode to 32 bytes.")"
            return 1
        fi
    fi
    return 0
}

# 校验向量维度（1..2000）
validate_embedding_dimensions() {
    local dim="$1"
    if [[ ! "$dim" =~ ^[0-9]+$ ]] || [[ "$dim" -lt 1 || "$dim" -gt 2000 ]]; then
        ui_warn "$(L "向量维度必须为 1 到 2000 之间的整数（pgvector HNSW 限制）。" "Embedding dimensions must be an integer between 1 and 2000 (pgvector HNSW limit).")"
        return 1
    fi
    return 0
}

# 校验端口号（1..65535）
validate_port() {
    local port="$1"
    if [[ ! "$port" =~ ^[0-9]+$ ]] || [[ "$port" -lt 1 || "$port" -gt 65535 ]]; then
        ui_warn "$(L "端口号必须为 1 到 65535 之间的整数。" "Port number must be an integer between 1 and 65535.")"
        return 1
    fi
    return 0
}

# 校验非负或正整数：validate_int_range <值> <最小值> [最大值]
validate_int_range() {
    local val="$1"
    local min_v="$2"
    local max_v="${3:-}"
    if [[ ! "$val" =~ ^-?[0-9]+$ ]] || [[ "$val" -lt "$min_v" ]]; then
        return 1
    fi
    if [[ -n "$max_v" && "$val" -gt "$max_v" ]]; then
        return 1
    fi
    return 0
}

# 检查密码是否包含可能破坏 DATABASE_URL / REDIS_URL 解析的保留字符
check_url_safe_password_warn() {
    local label="$1"
    local pwd="$2"
    if [[ "$pwd" =~ [@:/\?#%] ]]; then
        ui_warn "$(L "${label} 包含 URL 保留字符（@ : / ? # %），可能导致 asyncpg/Redis 连接 URL 解析异常，建议使用字母数字组合。" "${label} contains URL-reserved chars (@ : / ? # %) which may break asyncpg/Redis URL parsing; alphanumeric characters are recommended.")"
        return 1
    fi
    return 0
}

# 软性在线校验单个 Bot Token（调用 Telegram getMe，6 秒超时）
# 返回码：0=验证通过，1=Token 被 Telegram 明确拒绝(401/ok:false)，2=网络不可达或未安装 curl
verify_single_bot_token_online() {
    local token="$1"
    if ! command -v curl >/dev/null 2>&1; then
        return 2
    fi

    local resp=""
    if ! resp="$(curl -fsS --connect-timeout 4 --max-time 6 "https://api.telegram.org/bot${token}/getMe" 2>/dev/null)"; then
        local http_code=""
        http_code="$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 4 --max-time 6 "https://api.telegram.org/bot${token}/getMe" 2>/dev/null || printf '000')"
        if [[ "$http_code" == "401" || "$http_code" == "404" ]]; then
            return 1
        fi
        return 2
    fi

    if [[ "$resp" != *'"ok":true'* ]]; then
        return 1
    fi

    local username=""
    username="$(printf '%s' "$resp" | sed -n 's/.*"username":"\([^"]*\)".*/\1/p')"
    if [[ -n "$username" ]]; then
        ui_ok "$(L "Token 在线校验通过" "Token verified online"): @${username} ($(ui_mask_secret "$token"))"
    else
        ui_ok "$(L "Token 在线校验通过" "Token verified online"): $(ui_mask_secret "$token")"
    fi
    return 0
}

# 对逗号分隔的全部 Bot Token 执行软性在线验证
verify_bot_tokens_soft() {
    local tokens_csv="$1"
    local tok=""
    local rejected=0
    local unreachable=0
    local IFS=','

    ui_info "$(L "正在尝试在线校验 Telegram Bot Token（超时 6 秒，若网络受限可跳过）..." "Verifying Telegram Bot Token online (6s timeout; skipped if network is restricted)...")"
    for tok in $tokens_csv; do
        tok="$(str_trim "$tok")"
        [[ -z "$tok" ]] && continue
        local rc=0
        verify_single_bot_token_online "$tok" || rc=$?
        if [[ "$rc" -eq 1 ]]; then
            ui_warn "$(L "Telegram API 拒绝了该 Token（可能拼写错误或已吊销）" "Telegram API rejected this token (possible typo or revoked)"): $(ui_mask_secret "$tok")"
            rejected=$((rejected + 1))
        elif [[ "$rc" -eq 2 ]]; then
            unreachable=$((unreachable + 1))
        fi
    done

    if [[ "$rejected" -gt 0 ]]; then
        if ui_confirm "$(L "检测到 ${rejected} 个 Token 被 Telegram 拒绝，是否重新输入？" "${rejected} token(s) rejected by Telegram. Re-enter?")" "y"; then
            return 1
        fi
        ui_warn "$(L "已选择跳过 Token 校验错误并继续。" "Skipping token verification error and continuing.")"
        return 0
    fi

    if [[ "$unreachable" -gt 0 ]]; then
        ui_warn "$(L "无法连接 api.telegram.org（可能是网络/代理限制），已跳过在线验证，仅保留格式校验。" "Cannot reach api.telegram.org (network/proxy restriction); skipped online check, format validated only.")"
    fi
    return 0
}
