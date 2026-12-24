#!/usr/bin/env bash
# Docker Compose 部署、健康检查与运维子命令

docker_compose_file() {
    if [[ -f "${PROJECT_DIR}/docker-compose.yml" ]]; then
        printf '%s' "${PROJECT_DIR}/docker-compose.yml"
    else
        printf '%s' "${PROJECT_DIR}/docker-compose.example.yml"
    fi
}

docker_run_compose() {
    local compose_file=""
    compose_file="$(docker_compose_file)"
    if [[ "${DOCKER_USE_SUDO:-0}" -eq 1 ]]; then
        sudo docker compose --project-directory "$PROJECT_DIR" -f "$compose_file" "$@"
    else
        docker compose --project-directory "$PROJECT_DIR" -f "$compose_file" "$@"
    fi
}

docker_run_raw() {
    if [[ "${DOCKER_USE_SUDO:-0}" -eq 1 ]]; then
        sudo docker "$@"
    else
        docker "$@"
    fi
}

docker_prepare_workspace() {
    mkdir -p "${PROJECT_DIR}/data" "${PROJECT_DIR}/logs" "${PROJECT_DIR}/sessions"

    if [[ ! -f "${PROJECT_DIR}/docker-compose.yml" ]]; then
        cp "${PROJECT_DIR}/docker-compose.example.yml" "${PROJECT_DIR}/docker-compose.yml"
        ui_ok "$(L "已从 docker-compose.example.yml 生成本地 docker-compose.yml。" "Created docker-compose.yml from docker-compose.example.yml.")"
    else
        ui_info "$(L "检测到已有 docker-compose.yml，保留你的本地编排配置。" "Existing docker-compose.yml detected; keeping your local compose config.")"
    fi
}

docker_container_status() {
    local service="$1"
    local cid=""
    cid="$(docker_run_compose ps -q "$service" 2>/dev/null || true)"
    [[ -z "$cid" ]] && printf 'missing' && return 0
    docker_run_raw inspect -f '{{.State.Status}}{{if .State.Health}}:{{.State.Health.Status}}{{end}}' "$cid" 2>/dev/null || printf 'unknown'
}

docker_wait_service_healthy() {
    local service="$1"
    local timeout_sec="$2"
    local elapsed=0

    while [[ "$elapsed" -lt "$timeout_sec" ]]; do
        local st=""
        st="$(docker_container_status "$service")"
        if [[ "$st" == "running:healthy" || "$st" == "running" ]]; then
            ui_ok "$(L "服务 ${service} 已就绪 (${st})。" "Service ${service} is ready (${st}).")"
            return 0
        fi
        sleep 2
        elapsed=$((elapsed + 2))
    done

    ui_warn "$(L "等待服务 ${service} 健康检查超时（当前状态: $(docker_container_status "$service")）。" "Timed out waiting for ${service} health check (status: $(docker_container_status "$service")).")"
    return 1
}

docker_verify_app_alive() {
    ui_info "$(L "正在验证 app 主服务启动状态（等待数据库迁移与连接预热）..." "Verifying app service startup (waiting for DB migrations and warm-up)...")"
    local checks=0
    while [[ "$checks" -lt 6 ]]; do
        sleep 2
        checks=$((checks + 1))
        local st=""
        st="$(docker_container_status "app")"
        if [[ "$st" == exited* || "$st" == dead* || "$st" == restarting* ]]; then
            ui_err "$(L "app 容器启动异常（状态: ${st}），最近日志如下：" "app container failed to start (status: ${st}). Recent logs:")"
            docker_run_compose logs --tail=50 app || true
            return 1
        fi
    done

    local final_st=""
    final_st="$(docker_container_status "app")"
    if [[ "$final_st" == running* ]]; then
        ui_ok "$(L "app 主服务运行正常 (${final_st})。" "app service is running (${final_st}).")"
        ui_info "$(L "最近启动日志预览：" "Recent startup logs:")"
        docker_run_compose logs --tail=15 app || true
        return 0
    fi

    ui_err "$(L "app 容器状态异常: ${final_st}" "Unexpected app container status: ${final_st}")"
    docker_run_compose logs --tail=50 app || true
    return 1
}

docker_deploy_start() {
    ui_step "$(L "构建并启动 Docker Compose 服务" "Building and starting Docker Compose services")"
    docker_prepare_workspace
    ui_info "$(L "首次构建 PostgreSQL 18 扩展（pg_textsearch / pg_bigm）与 App 镜像可能需要 2~5 分钟，请耐心等待..." "First build of PostgreSQL 18 extensions (pg_textsearch / pg_bigm) and the App image may take 2–5 minutes...")"
    docker_run_compose up -d --build

    docker_wait_service_healthy "postgres" 90 || true
    docker_wait_service_healthy "redis" 30 || true
    docker_verify_app_alive

    state_save "docker"
}

docker_cmd_status() {
    deps_ensure_docker
    ui_step "$(L "Docker Compose 服务状态" "Docker Compose Service Status")"
    docker_run_compose ps
}

docker_cmd_logs() {
    deps_ensure_docker
    local target="${1:-app}"
    ui_info "$(L "正在跟踪 ${target} 日志（按 Ctrl+C 退出查看，不影响后台运行）..." "Following logs for ${target} (press Ctrl+C to stop viewing; services keep running)...")"
    docker_run_compose logs -f --tail=100 "$target"
}

docker_cmd_restart() {
    deps_ensure_docker
    ui_step "$(L "重启 Chimey 服务" "Restarting Chimey Service")"
    docker_run_compose restart app
    docker_verify_app_alive
}

docker_cmd_stop() {
    deps_ensure_docker
    ui_step "$(L "停止 Docker Compose 服务" "Stopping Docker Compose Services")"
    docker_run_compose down
    ui_ok "$(L "服务已停止（数据库与 Redis 数据卷已安全保留）。" "Services stopped (PostgreSQL and Redis data volumes preserved).")"
}

docker_cmd_update() {
    deps_ensure_git
    deps_ensure_docker
    ui_step "$(L "拉取最新代码并重建启动 (Docker 模式)" "Pulling latest code and rebuilding (Docker mode)")"
    git -C "$PROJECT_DIR" pull --ff-only
    docker_deploy_start
    ui_ok "$(L "更新部署完成。" "Update complete.")"
}
