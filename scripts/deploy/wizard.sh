#!/usr/bin/env bash
# 交互式配置向导：加载已有 .env、引导必填/关键字段、折叠高级项并落盘

wizard_load_existing_env() {
    local env_file="$1"

    CFG_BOT_TOKENS="$(env_read_merged_bot_tokens "$env_file")"
    CFG_SUPER_ADMIN_IDS="$(env_read_value "$env_file" "SUPER_ADMIN_IDS")"
    # 过滤示例占位值
    [[ "$CFG_SUPER_ADMIN_IDS" == "123,321" ]] && CFG_SUPER_ADMIN_IDS=""

    CFG_ENCRYPTION_KEY="$(env_read_value "$env_file" "LLM_CONFIG_ENCRYPTION_KEY")"
    CFG_POSTGRES_USER="$(env_read_value "$env_file" "POSTGRES_USER")"
    CFG_POSTGRES_PASSWORD="$(env_read_value "$env_file" "POSTGRES_PASSWORD")"
    CFG_POSTGRES_HOST="$(env_read_value "$env_file" "POSTGRES_HOST")"
    CFG_POSTGRES_PORT="$(env_read_value "$env_file" "POSTGRES_PORT")"
    CFG_POSTGRES_DB="$(env_read_value "$env_file" "POSTGRES_DB")"
    CFG_EMBEDDING_DIMENSIONS="$(env_read_value "$env_file" "EMBEDDING_DIMENSIONS")"
    CFG_REDIS_HOST="$(env_read_value "$env_file" "REDIS_HOST")"
    CFG_REDIS_PORT="$(env_read_value "$env_file" "REDIS_PORT")"
    CFG_REDIS_PASSWORD="$(env_read_value "$env_file" "REDIS_PASSWORD")"

    CFG_POLLING_CONCURRENCY="$(env_read_value "$env_file" "POLLING_TASKS_CONCURRENCY_LIMIT")"
    CFG_REDIS_MAX_CONNECTIONS="$(env_read_value "$env_file" "REDIS_MAX_CONNECTIONS")"
    CFG_REDIS_POOL_TIMEOUT="$(env_read_value "$env_file" "REDIS_POOL_TIMEOUT")"
    CFG_REDIS_STREAM_KEY="$(env_read_value "$env_file" "REDIS_STREAM_KEY")"

    CFG_TELETHON_ENABLED="$(env_read_value "$env_file" "TELETHON_ENABLED")"
    CFG_TELETHON_API_ID="$(env_read_value "$env_file" "TELETHON_API_ID")"
    CFG_TELETHON_API_HASH="$(env_read_value "$env_file" "TELETHON_API_HASH")"
    CFG_TELETHON_SESSION="$(env_read_value "$env_file" "TELETHON_SESSION")"
    CFG_TELETHON_PHONE="$(env_read_value "$env_file" "TELETHON_PHONE")"
}

wizard_existing_env_is_complete() {
    [[ -n "$CFG_BOT_TOKENS" ]] || return 1
    [[ -n "$CFG_SUPER_ADMIN_IDS" ]] || return 1
    [[ -n "$CFG_ENCRYPTION_KEY" ]] || return 1
    validate_bot_tokens_csv "$CFG_BOT_TOKENS" >/dev/null 2>&1 || return 1
    validate_super_admin_ids "$CFG_SUPER_ADMIN_IDS" >/dev/null 2>&1 || return 1
    validate_fernet_key "$CFG_ENCRYPTION_KEY" >/dev/null 2>&1 || return 1
    return 0
}

wizard_print_summary() {
    local mode="$1"
    printf "\n%b---------------- 配置摘要 ----------------%b\n" "${C_BOLD}" "${C_RESET}"
    printf "  部署模式:       %s\n" "$mode"
    printf "  Bot Token(s):   %s\n" "$(ui_mask_secret "$CFG_BOT_TOKENS")"
    printf "  超管 User ID:   %s\n" "${CFG_SUPER_ADMIN_IDS}"
    printf "  Fernet 加密密钥: %s\n" "$(ui_mask_secret "$CFG_ENCRYPTION_KEY")"
    if [[ "$mode" == "docker" ]]; then
        printf "  PostgreSQL:     内置 PG18 (db=%s, user=%s, pwd=%s)\n" \
            "${CFG_POSTGRES_DB:-chimey}" "${CFG_POSTGRES_USER:-postgres}" "$(ui_mask_secret "$CFG_POSTGRES_PASSWORD")"
        printf "  Redis:          内置 Redis 7 (AOF 持久化)\n"
    else
        printf "  PostgreSQL:     %s:%s/%s (user=%s)\n" \
            "${CFG_POSTGRES_HOST:-localhost}" "${CFG_POSTGRES_PORT:-5432}" "${CFG_POSTGRES_DB:-chimey}" "${CFG_POSTGRES_USER:-postgres}"
        printf "  Redis:          %s:%s (auth=%s)\n" \
            "${CFG_REDIS_HOST:-localhost}" "${CFG_REDIS_PORT:-6379}" "$([[ -n "${CFG_REDIS_PASSWORD:-}" ]] && printf '已设置' || printf '无')"
    fi
    printf "  向量列维度:     %s\n" "${CFG_EMBEDDING_DIMENSIONS:-1024}"
    printf "  Telethon 监听:  %s\n" "${CFG_TELETHON_ENABLED:-false}"
    printf "%b------------------------------------------%b\n" "${C_BOLD}" "${C_RESET}"
}

wizard_prompt_bot_tokens() {
    ui_step "配置 Telegram Bot Token（必填）"
    ui_info "向 @BotFather 发送 /newbot 获取；支持填写多个 Token（以英文逗号分隔）。"

    while true; do
        local masked=""
        [[ -n "$CFG_BOT_TOKENS" ]] && masked="$(ui_mask_secret "$CFG_BOT_TOKENS")"
        ui_read_visible_token "请输入 TELEGRAM_BOT_TOKEN（多 Bot 用逗号分隔）" "$masked"
        local raw="${REPLY}"
        if [[ -z "$raw" && -n "$CFG_BOT_TOKENS" ]]; then
            raw="$CFG_BOT_TOKENS"
        fi
        if ! validate_bot_tokens_csv "$raw"; then
            continue
        fi
        local normalized="$REPLY"
        if verify_bot_tokens_soft "$normalized"; then
            CFG_BOT_TOKENS="$normalized"
            return 0
        fi
    done
}

wizard_prompt_super_admins() {
    ui_step "配置超级管理员 User ID（必填）"
    ui_info "向 @userinfobot 或 @RawDataBot 发送任意消息获取纯数字 ID；多个 ID 用英文逗号分隔。"

    while true; do
        ui_read_line "请输入 SUPER_ADMIN_IDS" "$CFG_SUPER_ADMIN_IDS"
        if validate_super_admin_ids "$REPLY"; then
            CFG_SUPER_ADMIN_IDS="$REPLY"
            ui_ok "超级管理员 ID: $CFG_SUPER_ADMIN_IDS"
            return 0
        fi
    done
}

wizard_prompt_encryption_key() {
    ui_step "配置数据库敏感凭据加密主密钥 (LLM_CONFIG_ENCRYPTION_KEY)"

    if [[ -n "$CFG_ENCRYPTION_KEY" ]] && validate_fernet_key "$CFG_ENCRYPTION_KEY" >/dev/null 2>&1; then
        ui_info "检测到已有合法加密密钥: $(ui_mask_secret "$CFG_ENCRYPTION_KEY")"
        ui_warn "提示：若数据库已有保存的 LLM/TTS API Key，更换主密钥会导致旧密钥无法解密！"
        if ! ui_confirm "是否更换加密主密钥？" "n"; then
            ui_ok "已保留原有加密主密钥。"
            return 0
        fi
    fi

    if ui_confirm "是否自动生成安全的随机 Fernet 加密主密钥？" "y"; then
        CFG_ENCRYPTION_KEY="$(env_generate_fernet_key | tr -d '\r\n')"
        ui_ok "已自动生成 Fernet 加密主密钥: $(ui_mask_secret "$CFG_ENCRYPTION_KEY")"
        return 0
    fi

    while true; do
        ui_read_visible_token "请粘贴 44 位 URL-safe Base64 Fernet 密钥"
        if validate_fernet_key "$REPLY"; then
            CFG_ENCRYPTION_KEY="$REPLY"
            ui_ok "已保存自定义加密主密钥。"
            return 0
        fi
    done
}

wizard_prompt_docker_db() {
    ui_step "配置内置 PostgreSQL 18 凭据"
    CFG_POSTGRES_USER="${CFG_POSTGRES_USER:-postgres}"
    CFG_POSTGRES_DB="${CFG_POSTGRES_DB:-chimey}"
    CFG_POSTGRES_HOST="localhost"
    CFG_POSTGRES_PORT="5432"
    CFG_REDIS_HOST="localhost"
    CFG_REDIS_PORT="6379"
    CFG_REDIS_PASSWORD=""

    if [[ -n "$CFG_POSTGRES_PASSWORD" && "$CFG_POSTGRES_PASSWORD" != "postgres" ]]; then
        ui_ok "已保留现有 PostgreSQL 密码 ($(ui_mask_secret "$CFG_POSTGRES_PASSWORD"))，避免与已初始化数据卷冲突。"
        return 0
    fi

    CFG_POSTGRES_PASSWORD="$(env_generate_pg_password | tr -d '\r\n')"
    ui_ok "已为首次部署自动生成 24 位强随机 PostgreSQL 密码: $(ui_mask_secret "$CFG_POSTGRES_PASSWORD")"
}

wizard_prompt_local_db_and_redis() {
    ui_step "配置外部 PostgreSQL 18 与 Redis 连接（本地 uv 模式）"

    ui_read_line "PostgreSQL 主机 (POSTGRES_HOST)" "${CFG_POSTGRES_HOST:-localhost}"
    CFG_POSTGRES_HOST="$(str_trim "$REPLY")"

    while true; do
        ui_read_line "PostgreSQL 端口 (POSTGRES_PORT)" "${CFG_POSTGRES_PORT:-5432}"
        if validate_port "$REPLY"; then
            CFG_POSTGRES_PORT="$REPLY"
            break
        fi
    done

    ui_read_line "PostgreSQL 用户名 (POSTGRES_USER)" "${CFG_POSTGRES_USER:-postgres}"
    CFG_POSTGRES_USER="$(str_trim "$REPLY")"

    while true; do
        local masked=""
        [[ -n "$CFG_POSTGRES_PASSWORD" ]] && masked="$(ui_mask_secret "$CFG_POSTGRES_PASSWORD")"
        ui_read_secret "PostgreSQL 密码 (POSTGRES_PASSWORD)" "$masked"
        local pwd="${REPLY:-$CFG_POSTGRES_PASSWORD}"
        if [[ -z "$pwd" ]]; then
            ui_warn "PostgreSQL 密码不能为空。"
            continue
        fi
        if ! check_url_safe_password_warn "PostgreSQL 密码" "$pwd"; then
            ui_confirm "仍要使用该密码吗？" "n" || continue
        fi
        CFG_POSTGRES_PASSWORD="$pwd"
        break
    done

    ui_read_line "PostgreSQL 数据库名 (POSTGRES_DB)" "${CFG_POSTGRES_DB:-chimey}"
    CFG_POSTGRES_DB="$(str_trim "$REPLY")"

    ui_read_line "Redis 主机 (REDIS_HOST)" "${CFG_REDIS_HOST:-localhost}"
    CFG_REDIS_HOST="$(str_trim "$REPLY")"

    while true; do
        ui_read_line "Redis 端口 (REDIS_PORT)" "${CFG_REDIS_PORT:-6379}"
        if validate_port "$REPLY"; then
            CFG_REDIS_PORT="$REPLY"
            break
        fi
    done

    local redis_hint=""
    [[ -n "$CFG_REDIS_PASSWORD" ]] && redis_hint="$(ui_mask_secret "$CFG_REDIS_PASSWORD")"
    ui_read_secret "Redis 密码 (REDIS_PASSWORD，无密码直接回车)" "$redis_hint"
    if [[ -n "$REPLY" ]]; then
        check_url_safe_password_warn "Redis 密码" "$REPLY" || true
        CFG_REDIS_PASSWORD="$REPLY"
    fi
}

wizard_prompt_embedding_dim() {
    ui_step "配置向量列维度 (EMBEDDING_DIMENSIONS)"
    ui_info "仅首次建库时决定列维度（pgvector HNSW 上限 2000，日后可用 scripts/rebuild_embedding_dimension.py 调整）。"

    local current="${CFG_EMBEDDING_DIMENSIONS:-1024}"
    local default_idx=1
    case "$current" in
        1024) default_idx=1 ;;
        1536) default_idx=2 ;;
        768)  default_idx=3 ;;
        512)  default_idx=4 ;;
        *)    default_idx=5 ;;
    esac

    ui_select "请选择向量维度（当前: ${current}）" "$default_idx" \
        "1024 — Qwen3-Embedding / BGE-M3 / Jina v3 / text-embedding-v4" \
        "1536 — OpenAI text-embedding-3-small" \
        "768  — 常见轻量多语言模型" \
        "512  — 紧凑型向量模型" \
        "自定义维度 (1 ~ 2000)"

    case "$REPLY" in
        1) CFG_EMBEDDING_DIMENSIONS="1024" ;;
        2) CFG_EMBEDDING_DIMENSIONS="1536" ;;
        3) CFG_EMBEDDING_DIMENSIONS="768" ;;
        4) CFG_EMBEDDING_DIMENSIONS="512" ;;
        5)
            while true; do
                ui_read_line "请输入自定义向量维度 (1 ~ 2000)" "$current"
                if validate_embedding_dimensions "$REPLY"; then
                    CFG_EMBEDDING_DIMENSIONS="$REPLY"
                    break
                fi
            done
            ;;
    esac
    ui_ok "向量列维度已设为: $CFG_EMBEDDING_DIMENSIONS"
}

wizard_prompt_advanced() {
    printf "\n"
    if ! ui_confirm "是否配置可选高级项（Telethon Userbot 旁路监听 / 连接池调优）？" "n"; then
        CFG_TELETHON_ENABLED="${CFG_TELETHON_ENABLED:-false}"
        CFG_TELETHON_SESSION="${CFG_TELETHON_SESSION:-chimey_userbot}"
        return 0
    fi

    ui_step "可选高级配置"
    local tel_default="n"
    [[ "${CFG_TELETHON_ENABLED:-false}" == "true" ]] && tel_default="y"

    if ui_confirm "是否启用 Telethon Userbot MTProto 旁路监听？" "$tel_default"; then
        CFG_TELETHON_ENABLED="true"
        while true; do
            ui_read_line "TELETHON_API_ID（纯数字，在 my.telegram.org 申请）" "$CFG_TELETHON_API_ID"
            if validate_int_range "$REPLY" 1; then
                CFG_TELETHON_API_ID="$REPLY"
                break
            fi
            ui_warn "TELETHON_API_ID 必须是正整数。"
        done
        ui_read_visible_token "TELETHON_API_HASH" "$([[ -n "$CFG_TELETHON_API_HASH" ]] && ui_mask_secret "$CFG_TELETHON_API_HASH")"
        [[ -n "$REPLY" ]] && CFG_TELETHON_API_HASH="$REPLY"
        ui_read_line "TELETHON_SESSION 文件名" "${CFG_TELETHON_SESSION:-chimey_userbot}"
        CFG_TELETHON_SESSION="$(str_trim "$REPLY")"
        ui_read_line "TELETHON_PHONE（含国际区号，如 +8613800138000）" "$CFG_TELETHON_PHONE"
        CFG_TELETHON_PHONE="$(str_trim "$REPLY")"
    else
        CFG_TELETHON_ENABLED="false"
        CFG_TELETHON_SESSION="${CFG_TELETHON_SESSION:-chimey_userbot}"
    fi

    if ui_confirm "是否自定义并发/Redis 连接池调优参数？" "n"; then
        ui_read_line "POLLING_TASKS_CONCURRENCY_LIMIT（<=0 不限制）" "${CFG_POLLING_CONCURRENCY:-200}"
        CFG_POLLING_CONCURRENCY="$(str_trim "$REPLY")"
        ui_read_line "REDIS_MAX_CONNECTIONS（最小 10）" "${CFG_REDIS_MAX_CONNECTIONS:-50}"
        CFG_REDIS_MAX_CONNECTIONS="$(str_trim "$REPLY")"
        ui_read_line "REDIS_POOL_TIMEOUT（秒）" "${CFG_REDIS_POOL_TIMEOUT:-20.0}"
        CFG_REDIS_POOL_TIMEOUT="$(str_trim "$REPLY")"
        ui_read_line "REDIS_STREAM_KEY" "${CFG_REDIS_STREAM_KEY:-tg:stream:messages}"
        CFG_REDIS_STREAM_KEY="$(str_trim "$REPLY")"
    fi
}

# 主向导入口：wizard_run <deploy_mode> <force_reconfigure:0|1>
wizard_run() {
    local mode="$1"
    local force_reconfigure="${2:-0}"
    local env_file="${PROJECT_DIR}/.env"

    wizard_load_existing_env "$env_file"

    if [[ -f "$env_file" && "$force_reconfigure" -eq 0 ]] && wizard_existing_env_is_complete; then
        ui_info "检测到目录中已存在有效的 .env 配置文件。"
        wizard_print_summary "$mode"
        ui_select "请选择配置处理方式" 1 \
            "沿用现有 .env 配置直接部署" \
            "重新进入向导修改配置（自动备份旧 .env，默认保留未改动项）"
        if [[ "$REPLY" -eq 1 ]]; then
            chmod 600 "$env_file"
            ui_ok "已沿用现有 .env 配置。"
            return 0
        fi
    fi

    [[ -f "$env_file" ]] && env_backup_file "$env_file"

    wizard_prompt_bot_tokens
    wizard_prompt_super_admins
    wizard_prompt_encryption_key

    if [[ "$mode" == "docker" ]]; then
        wizard_prompt_docker_db
    else
        wizard_prompt_local_db_and_redis
    fi

    wizard_prompt_embedding_dim
    wizard_prompt_advanced

    wizard_print_summary "$mode"
    env_write_file "$env_file"
    ui_ok "已生成 .env 配置并设置安全权限 (chmod 600)。"
}
