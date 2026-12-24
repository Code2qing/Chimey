#!/usr/bin/env bash
# 本地 uv 源码模式：依赖同步、软性预检、数据库迁移、多种启动方式与运维子命令

local_sync_deps() {
    ui_step "$(L "同步 Python 依赖 (uv sync)" "Syncing Python dependencies (uv sync)")"
    if ! (cd "$PROJECT_DIR" && uv sync --frozen); then
        ui_warn "$(L "uv sync --frozen 失败，尝试执行 uv sync..." "uv sync --frozen failed, retrying with uv sync...")"
        (cd "$PROJECT_DIR" && uv sync)
    fi
    ui_ok "$(L "Python 依赖同步完成。" "Python dependencies synced.")"
}

local_run_preflight() {
    ui_step "$(L "执行 PostgreSQL 扩展与 Redis 连通性预检" "Running PostgreSQL extension & Redis preflight checks")"
    local script="${PROJECT_DIR}/scripts/deploy/preflight_check.py"
    if (cd "$PROJECT_DIR" && CHIMEY_LANG="${DEPLOY_LANG:-en}" uv run python "$script"); then
        ui_ok "$(L "数据库与 Redis 预检全部通过。" "Database and Redis preflight checks passed.")"
        return 0
    fi

    ui_warn "$(L "基础设施预检发现上述问题（常见原因：服务未启动或缺少 PG 扩展）。" "Preflight check reported issues above (common causes: services stopped or missing PG extensions).")"
    if ui_confirm "$(L "是否忽略预检告警并继续执行数据库迁移与启动？" "Ignore preflight warnings and continue with migrations and startup?")" "n"; then
        ui_warn "$(L "已选择继续执行。" "Continuing despite preflight warnings.")"
        return 0
    fi
    ui_info "$(L "请按上方指引修复后重新运行 ./deploy.sh。" "Please resolve the issues above and re-run ./deploy.sh.")"
    exit 1
}

local_run_migrations() {
    ui_step "$(L "执行 Alembic 数据库迁移" "Running Alembic database migrations")"
    (cd "$PROJECT_DIR" && uv run alembic upgrade head)
    ui_ok "$(L "数据库迁移完成。" "Database migrations complete.")"
}

local_pid_is_running() {
    local pid_file="${PROJECT_DIR}/${LOCAL_PID_FILE}"
    [[ -f "$pid_file" ]] || return 1
    local pid=""
    pid="$(tr -d '[:space:]' < "$pid_file")"
    [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null
}

local_stop_background() {
    local pid_file="${PROJECT_DIR}/${LOCAL_PID_FILE}"
    if ! local_pid_is_running; then
        rm -f "$pid_file"
        return 0
    fi

    local pid=""
    pid="$(tr -d '[:space:]' < "$pid_file")"
    ui_info "$(L "正在停止旧的 Chimey 后台进程 (PID=${pid})..." "Stopping previous Chimey background process (PID=${pid})...")"
    kill "$pid" 2>/dev/null || true

    local waited=0
    while kill -0 "$pid" 2>/dev/null && [[ "$waited" -lt 10 ]]; do
        sleep 1
        waited=$((waited + 1))
    done
    if kill -0 "$pid" 2>/dev/null; then
        ui_warn "$(L "进程未在 10 秒内退出，发送 SIGKILL..." "Process did not exit within 10s, sending SIGKILL...")"
        kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$pid_file"
}

local_start_background() {
    local_stop_background
    mkdir -p "${PROJECT_DIR}/logs" "${PROJECT_DIR}/data" "${PROJECT_DIR}/sessions"

    local log_path="${PROJECT_DIR}/${LOCAL_LOG_FILE}"
    local pid_path="${PROJECT_DIR}/${LOCAL_PID_FILE}"

    ui_info "$(L "正在以后台模式启动 Chimey（日志写入: ${LOCAL_LOG_FILE}）..." "Starting Chimey in background (logs: ${LOCAL_LOG_FILE})...")"
    (
        cd "$PROJECT_DIR"
        nohup uv run python -m src.main >> "$log_path" 2>&1 < /dev/null &
        printf '%s\n' "$!" > "$pid_path"
    )

    sleep 3
    if local_pid_is_running; then
        local pid=""
        pid="$(tr -d '[:space:]' < "$pid_path")"
        state_save "local" "background"
        ui_ok "$(L "Chimey 已在后台运行 (PID=${pid})。" "Chimey is running in background (PID=${pid}).")"
        ui_info "$(L "最近日志预览：" "Recent log preview:")"
        tail -n 15 "$log_path" 2>/dev/null || true
        return 0
    fi

    ui_err "$(L "Chimey 后台启动后立即退出，最近日志如下：" "Chimey exited immediately after background start. Recent logs:")"
    tail -n 40 "$log_path" 2>/dev/null || true
    rm -f "$pid_path"
    exit 1
}

local_start_systemd() {
    if [[ "$(deps_detect_os)" != "linux" ]] || ! command -v systemctl >/dev/null 2>&1; then
        ui_err "$(L "systemd 仅适用于包含 systemctl 的 Linux 系统。" "systemd is only available on Linux systems with systemctl.")"
        exit 1
    fi

    local uv_bin=""
    uv_bin="$(command -v uv)"
    local run_user="${USER:-$(id -un)}"
    local unit_path="/etc/systemd/system/${SYSTEMD_SERVICE_NAME}.service"

    ui_info "$(L "正在生成 systemd 服务单元: ${unit_path}" "Generating systemd unit: ${unit_path}")"
    local tmp_unit=""
    tmp_unit="$(mktemp)"
    cat > "$tmp_unit" <<EOF
[Unit]
Description=Chimey Telegram AI Group Assistant
After=network-online.target postgresql.service redis.service
Wants=network-online.target

[Service]
Type=simple
User=${run_user}
WorkingDirectory=${PROJECT_DIR}
Environment="PATH=$(dirname "$uv_bin"):/usr/local/bin:/usr/bin:/bin"
ExecStart=${uv_bin} run python -m src.main
Restart=on-failure
RestartSec=5
KillSignal=SIGINT
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
EOF

    deps_run_privileged install -m 644 "$tmp_unit" "$unit_path"
    rm -f "$tmp_unit"
    deps_run_privileged systemctl daemon-reload
    deps_run_privileged systemctl enable --now "${SYSTEMD_SERVICE_NAME}"

    sleep 3
    if systemctl is-active --quiet "${SYSTEMD_SERVICE_NAME}"; then
        state_save "local" "systemd"
        ui_ok "$(L "systemd 服务 ${SYSTEMD_SERVICE_NAME}.service 已启用并正常运行。" "systemd service ${SYSTEMD_SERVICE_NAME}.service is enabled and running.")"
        return 0
    fi

    ui_err "$(L "systemd 服务启动失败，最近日志如下：" "systemd service failed to start. Recent logs:")"
    deps_run_privileged journalctl -u "${SYSTEMD_SERVICE_NAME}" -n 40 --no-pager || true
    exit 1
}

local_deploy_start() {
    local_sync_deps
    local_run_preflight
    local_run_migrations

    ui_step "$(L "选择本地服务启动方式" "Choose local startup mode")"
    local os_type=""
    os_type="$(deps_detect_os)"

    if [[ "$os_type" == "linux" ]] && command -v systemctl >/dev/null 2>&1; then
        ui_select "$(L "请选择 Chimey 启动方式" "How would you like to start Chimey?")" 1 \
            "$(L "前台直接运行（实时输出日志，按 Ctrl+C 停止）" "Foreground (live logs, Ctrl+C to stop)")" \
            "$(L "后台常驻运行（nohup + PID 文件，日志输出至 ./logs/chimey.log）" "Background daemon (nohup + PID file, logs in ./logs/chimey.log)")" \
            "$(L "注册并启动 systemd 系统服务（chimey.service，支持开机自启）" "Install & start systemd service (chimey.service, auto-start on boot)")"
    else
        ui_select "$(L "请选择 Chimey 启动方式" "How would you like to start Chimey?")" 1 \
            "$(L "前台直接运行（实时输出日志，按 Ctrl+C 停止）" "Foreground (live logs, Ctrl+C to stop)")" \
            "$(L "后台常驻运行（nohup + PID 文件，日志输出至 ./logs/chimey.log）" "Background daemon (nohup + PID file, logs in ./logs/chimey.log)")"
    fi

    case "$REPLY" in
        1)
            state_save "local" "foreground"
            print_post_deploy_checklist "local"
            ui_info "$(L "正在前台启动 Chimey（按 Ctrl+C 优雅停止）..." "Starting Chimey in foreground (press Ctrl+C for graceful shutdown)...")"
            cd "$PROJECT_DIR"
            exec uv run python -m src.main
            ;;
        2)
            local_start_background
            ;;
        3)
            local_start_systemd
            ;;
    esac
}

local_cmd_status() {
    local runner=""
    runner="$(state_resolve_local_runner)"
    ui_step "$(L "本地服务状态 (${runner})" "Local Service Status (${runner})")"

    if [[ "$runner" == "systemd" ]] && command -v systemctl >/dev/null 2>&1; then
        systemctl status "${SYSTEMD_SERVICE_NAME}" --no-pager || true
        return 0
    fi
    if local_pid_is_running; then
        local pid=""
        pid="$(tr -d '[:space:]' < "${PROJECT_DIR}/${LOCAL_PID_FILE}")"
        ui_ok "$(L "Chimey 后台进程运行中 (PID=${pid})。" "Chimey background process is running (PID=${pid}).")"
        ps -p "$pid" -o pid,ppid,etime,command || true
    else
        ui_warn "$(L "未检测到运行中的 Chimey 后台进程。" "No running Chimey background process detected.")"
    fi
}

local_cmd_logs() {
    local runner=""
    runner="$(state_resolve_local_runner)"
    if [[ "$runner" == "systemd" ]] && command -v journalctl >/dev/null 2>&1; then
        deps_run_privileged journalctl -u "${SYSTEMD_SERVICE_NAME}" -f -n 100
        return 0
    fi
    local log_path="${PROJECT_DIR}/${LOCAL_LOG_FILE}"
    if [[ ! -f "$log_path" ]]; then
        ui_warn "$(L "尚未找到日志文件: ${log_path}" "Log file not found yet: ${log_path}")"
        return 1
    fi
    tail -f -n 100 "$log_path"
}

local_cmd_restart() {
    deps_ensure_uv
    local runner=""
    runner="$(state_resolve_local_runner)"
    ui_step "$(L "重启本地 Chimey 服务 (${runner})" "Restarting local Chimey service (${runner})")"

    if [[ "$runner" == "systemd" ]] && command -v systemctl >/dev/null 2>&1; then
        deps_run_privileged systemctl restart "${SYSTEMD_SERVICE_NAME}"
        sleep 2
        if systemctl is-active --quiet "${SYSTEMD_SERVICE_NAME}"; then
            ui_ok "$(L "systemd 服务重启成功。" "systemd service restarted.")"
        else
            ui_err "$(L "systemd 服务重启失败。" "Failed to restart systemd service.")"
        fi
    else
        local_start_background
    fi
}

local_cmd_stop() {
    local runner=""
    runner="$(state_resolve_local_runner)"
    ui_step "$(L "停止本地 Chimey 服务 (${runner})" "Stopping local Chimey service (${runner})")"

    if [[ "$runner" == "systemd" ]] && command -v systemctl >/dev/null 2>&1; then
        deps_run_privileged systemctl stop "${SYSTEMD_SERVICE_NAME}"
        ui_ok "$(L "systemd 服务已停止。" "systemd service stopped.")"
    else
        local_stop_background
        ui_ok "$(L "本地后台进程已停止。" "Local background process stopped.")"
    fi
}

local_cmd_update() {
    deps_ensure_git
    deps_ensure_uv
    ui_step "$(L "拉取最新代码、同步依赖并重启 (本地 uv 模式)" "Pulling latest code, syncing deps, and restarting (local uv mode)")"
    git -C "$PROJECT_DIR" pull --ff-only
    local_sync_deps
    local_run_migrations

    local runner=""
    runner="$(state_resolve_local_runner)"
    if [[ "$runner" == "systemd" ]] && command -v systemctl >/dev/null 2>&1; then
        deps_run_privileged systemctl restart "${SYSTEMD_SERVICE_NAME}"
        ui_ok "$(L "已重启 systemd 服务。" "Restarted systemd service.")"
    elif [[ "$runner" == "background" ]]; then
        local_start_background
    else
        ui_ok "$(L "更新与迁移完成，请执行 ./deploy.sh 或 uv run python -m src.main 启动服务。" "Update and migrations complete. Run ./deploy.sh or uv run python -m src.main to start.")"
    fi
}
