#!/usr/bin/env bash
# .env 安全读写、备份、密钥与随机密码生成工具（绝不直接 source .env）

# 安全读取指定键的值（不执行任何 shell 表达式，去除成对首尾引号）
env_read_value() {
    local env_file="$1"
    local key="$2"
    [[ -f "$env_file" ]] || return 0

    local raw=""
    raw="$(awk -v k="$key" '
        /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
        {
            line = $0
            sub(/^[[:space:]]+/, "", line)
            sub(/^export[[:space:]]+/, "", line)
            eq = index(line, "=")
            if (eq == 0) next
            name = substr(line, 1, eq - 1)
            gsub(/[[:space:]]+$/, "", name)
            if (name == k) {
                val = substr(line, eq + 1)
                found = 1
                result = val
            }
        }
        END {
            if (found) print result
        }
    ' "$env_file")"

    raw="$(str_trim "$raw")"
    local len="${#raw}"
    if [[ "$len" -ge 2 ]]; then
        local first="${raw:0:1}"
        local last="${raw:len-1:1}"
        if [[ "$first" == '"' && "$last" == '"' ]] || [[ "$first" == "'" && "$last" == "'" ]]; then
            raw="${raw:1:len-2}"
        fi
    fi
    printf '%s' "$raw"
}

# 读取已有配置中合并去重后的全部 Bot Token（逗号分隔）
env_read_merged_bot_tokens() {
    local env_file="$1"
    local single=""
    local multi=""
    single="$(env_read_value "$env_file" "TELEGRAM_BOT_TOKEN")"
    multi="$(env_read_value "$env_file" "TELEGRAM_BOT_TOKENS")"

    # 跳过示例占位符
    if [[ "$single" == "1234567890:ABCdefGHIjklMNOpqrSTUvwxYZ" ]]; then
        single=""
    fi

    local combined=""
    if [[ -n "$single" ]]; then
        combined="$single"
    fi
    if [[ -n "$multi" ]]; then
        if [[ -n "$combined" ]]; then
            combined="${combined},${multi}"
        else
            combined="$multi"
        fi
    fi

    # 简单去重（兼容 Bash 3.2）
    local out=""
    local token=""
    local IFS=','
    for token in $combined; do
        token="$(str_trim "$token")"
        [[ -z "$token" ]] && continue
        case ",${out}," in
            *",${token},"*) ;;
            *)
                if [[ -z "$out" ]]; then
                    out="$token"
                else
                    out="${out},${token}"
                fi
                ;;
        esac
    done
    printf '%s' "$out"
}

# 生成 32 字节 URL-safe Base64 Fernet 主密钥（44 字符，末尾 '='）
env_generate_fernet_key() {
    if command -v python3 >/dev/null 2>&1; then
        python3 -c 'import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'
        return 0
    fi
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -base64 32 | tr -d '\r\n' | tr '+/' '-_'
        printf '\n'
        return 0
    fi
    head -c 32 /dev/urandom | base64 | tr -d '\r\n' | tr '+/' '-_'
    printf '\n'
}

# 生成 24 位纯字母数字强密码（严格 URL 安全，避免 asyncpg DATABASE_URL 解析异常）
env_generate_pg_password() {
    if command -v python3 >/dev/null 2>&1; then
        python3 -c 'import secrets, string; alphabet = string.ascii_letters + string.digits; print("".join(secrets.choice(alphabet) for _ in range(24)))'
        return 0
    fi
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -base64 36 | tr -dc 'A-Za-z0-9' | head -c 24
        printf '\n'
        return 0
    fi
    LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 24
    printf '\n'
}

# 备份现有 .env 文件（保留 600 权限）
env_backup_file() {
    local env_file="$1"
    [[ -f "$env_file" ]] || return 0

    local ts=""
    ts="$(date '+%Y%m%d_%H%M%S')"
    local backup_path="${env_file}.bak.${ts}"
    cp -p "$env_file" "$backup_path"
    chmod 600 "$backup_path"
    ui_info "已备份原有配置至: ${backup_path}"
}

# 格式化 .env 写入值（含空格、# 或引号时自动双引号包裹并转义）
env_format_value() {
    local val="$1"
    if [[ "$val" =~ [[:space:]#\"\'\\] ]]; then
        val="${val//\\/\\\\}"
        val="${val//\"/\\\"}"
        printf '"%s"' "$val"
    else
        printf '%s' "$val"
    fi
}

# 将逗号分隔的多 Bot Token 拆分为首 Token（CFG_PRIMARY_BOT_TOKEN）与附加列表（CFG_EXTRA_BOT_TOKENS）
env_split_bot_tokens() {
    CFG_PRIMARY_BOT_TOKEN=""
    CFG_EXTRA_BOT_TOKENS=""
    local tok=""
    local IFS=','
    for tok in ${CFG_BOT_TOKENS:-}; do
        tok="$(str_trim "$tok")"
        [[ -z "$tok" ]] && continue
        if [[ -z "$CFG_PRIMARY_BOT_TOKEN" ]]; then
            CFG_PRIMARY_BOT_TOKEN="$tok"
        elif [[ -z "$CFG_EXTRA_BOT_TOKENS" ]]; then
            CFG_EXTRA_BOT_TOKENS="$tok"
        else
            CFG_EXTRA_BOT_TOKENS="${CFG_EXTRA_BOT_TOKENS},${tok}"
        fi
    done
}

# 输出核心鉴权配置段
env_emit_core_section() {
    env_split_bot_tokens
    cat <<'EOF'
# =======================================================
# Chimey (轻铃) 启动环境变量配置（由 deploy.sh 生成）
# =======================================================
# 说明：
# - 本文件仅保留服务启动前必需的基础设施与鉴权配置；
# - 模型供应商、Embedding/Rerank、网络搜索、主动发言引擎、视觉/TTS 等运行期参数，
#   均在启动后通过超级管理员私聊控制台【⚙️ 全局配置】动态管理。

# Telegram Bot Token（纯 .env 声明管理，修改后重启生效）
EOF
    printf "TELEGRAM_BOT_TOKEN=%s\n" "$(env_format_value "$CFG_PRIMARY_BOT_TOKEN")"
    if [[ -n "$CFG_EXTRA_BOT_TOKENS" ]]; then
        printf "TELEGRAM_BOT_TOKENS=%s\n" "$(env_format_value "$CFG_EXTRA_BOT_TOKENS")"
    else
        printf "# TELEGRAM_BOT_TOKENS=\n"
    fi
    printf "\n# 超级管理员 ID 列表（必填，多个 ID 用逗号分隔）\n"
    printf "SUPER_ADMIN_IDS=%s\n" "$(env_format_value "${CFG_SUPER_ADMIN_IDS:-}")"
    printf "\n# 数据库敏感凭据的 Fernet 对称加密主密钥（必填，切勿随意更换）\n"
    printf "LLM_CONFIG_ENCRYPTION_KEY=%s\n" "$(env_format_value "${CFG_ENCRYPTION_KEY:-}")"
}

# 输出 PostgreSQL / 向量维度 / Redis 配置段
env_emit_infra_section() {
    printf "\n# PostgreSQL 18 配置（Docker 模式下 POSTGRES_HOST 会在 compose 中自动覆盖为 postgres）\n"
    printf "POSTGRES_USER=%s\n" "$(env_format_value "${CFG_POSTGRES_USER:-postgres}")"
    printf "POSTGRES_PASSWORD=%s\n" "$(env_format_value "${CFG_POSTGRES_PASSWORD:-postgres}")"
    printf "POSTGRES_HOST=%s\n" "$(env_format_value "${CFG_POSTGRES_HOST:-localhost}")"
    printf "POSTGRES_PORT=%s\n" "$(env_format_value "${CFG_POSTGRES_PORT:-5432}")"
    printf "POSTGRES_DB=%s\n" "$(env_format_value "${CFG_POSTGRES_DB:-chimey}")"
    printf "\n# 向量列维度（pgvector HNSW 上限 2000，仅首次建库时决定）\n"
    printf "EMBEDDING_DIMENSIONS=%s\n" "$(env_format_value "${CFG_EMBEDDING_DIMENSIONS:-1024}")"
    printf "\n# Redis 配置（Docker 模式下 REDIS_HOST 会在 compose 中自动覆盖为 redis）\n"
    printf "REDIS_HOST=%s\n" "$(env_format_value "${CFG_REDIS_HOST:-localhost}")"
    printf "REDIS_PORT=%s\n" "$(env_format_value "${CFG_REDIS_PORT:-6379}")"
    printf "REDIS_PASSWORD=%s\n" "$(env_format_value "${CFG_REDIS_PASSWORD:-}")"
}

# 输出单个可选调优键值（空值时输出注释默认值）
env_emit_optional_kv() {
    local key="$1"
    local val="$2"
    local default_val="$3"
    if [[ -n "$val" ]]; then
        printf "%s=%s\n" "$key" "$(env_format_value "$val")"
    else
        printf "# %s=%s\n" "$key" "$default_val"
    fi
}

# 输出可选启动调优与 Telethon 配置段
env_emit_optional_section() {
    printf "\n# -------------------------------------------------------\n"
    printf "# 可选启动调优与旁路监听\n"
    printf "# -------------------------------------------------------\n"
    env_emit_optional_kv "POLLING_TASKS_CONCURRENCY_LIMIT" "${CFG_POLLING_CONCURRENCY:-}" "200"
    env_emit_optional_kv "REDIS_MAX_CONNECTIONS" "${CFG_REDIS_MAX_CONNECTIONS:-}" "50"
    env_emit_optional_kv "REDIS_POOL_TIMEOUT" "${CFG_REDIS_POOL_TIMEOUT:-}" "20.0"
    env_emit_optional_kv "REDIS_STREAM_KEY" "${CFG_REDIS_STREAM_KEY:-}" "tg:stream:messages"
    printf "\n# Telethon Userbot 可选配置\n"
    printf "TELETHON_ENABLED=%s\n" "$(env_format_value "${CFG_TELETHON_ENABLED:-false}")"
    printf "TELETHON_API_ID=%s\n" "$(env_format_value "${CFG_TELETHON_API_ID:-}")"
    printf "TELETHON_API_HASH=%s\n" "$(env_format_value "${CFG_TELETHON_API_HASH:-}")"
    printf "TELETHON_SESSION=%s\n" "$(env_format_value "${CFG_TELETHON_SESSION:-chimey_userbot}")"
    printf "TELETHON_PHONE=%s\n" "$(env_format_value "${CFG_TELETHON_PHONE:-}")"
}

# 按 .env.example 结构原子写入 .env 并设置 600 权限
env_write_file() {
    local env_file="$1"
    local tmp_file="${env_file}.tmp.$$"

    umask 077
    {
        env_emit_core_section
        env_emit_infra_section
        env_emit_optional_section
    } > "$tmp_file"

    chmod 600 "$tmp_file"
    mv "$tmp_file" "$env_file"
    chmod 600 "$env_file"
}
