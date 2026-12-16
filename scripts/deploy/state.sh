#!/usr/bin/env bash
# 部署模式状态记录与自动推断（保存于 gitignore 的 .deploy_mode）

DEPLOY_STATE_FILE=".deploy_mode"
LOCAL_PID_FILE=".chimey.pid"
LOCAL_LOG_FILE="logs/chimey.log"
SYSTEMD_SERVICE_NAME="chimey"

state_save() {
    local mode="$1"
    local local_runner="${2:-}"
    local state_path="${PROJECT_DIR}/${DEPLOY_STATE_FILE}"

    {
        printf "DEPLOY_MODE=%s\n" "$mode"
        if [[ -n "$local_runner" ]]; then
            printf "LOCAL_RUNNER=%s\n" "$local_runner"
        fi
    } > "$state_path"
}

state_read_key() {
    local key="$1"
    local state_path="${PROJECT_DIR}/${DEPLOY_STATE_FILE}"
    [[ -f "$state_path" ]] || return 0
    awk -F'=' -v k="$key" '$1 == k { sub(/^[^=]*=/, ""); print; exit }' "$state_path"
}

# 推断当前部署模式：命令行显式指定 > 状态文件 > 环境特征自动探测
state_resolve_mode() {
    local explicit_mode="${1:-}"
    if [[ -n "$explicit_mode" ]]; then
        printf '%s' "$explicit_mode"
        return 0
    fi

    local saved=""
    saved="$(state_read_key "DEPLOY_MODE")"
    if [[ "$saved" == "docker" || "$saved" == "local" ]]; then
        printf '%s' "$saved"
        return 0
    fi

    if [[ -f "${PROJECT_DIR}/${LOCAL_PID_FILE}" ]]; then
        printf 'local'
        return 0
    fi
    if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files "${SYSTEMD_SERVICE_NAME}.service" >/dev/null 2>&1; then
        if systemctl is-enabled "${SYSTEMD_SERVICE_NAME}" >/dev/null 2>&1 || systemctl is-active "${SYSTEMD_SERVICE_NAME}" >/dev/null 2>&1; then
            printf 'local'
            return 0
        fi
    fi
    if [[ -f "${PROJECT_DIR}/docker-compose.yml" ]] && command -v docker >/dev/null 2>&1; then
        printf 'docker'
        return 0
    fi

    printf ''
}

state_resolve_local_runner() {
    local saved=""
    saved="$(state_read_key "LOCAL_RUNNER")"
    if [[ -n "$saved" ]]; then
        printf '%s' "$saved"
        return 0
    fi
    if command -v systemctl >/dev/null 2>&1 && systemctl is-active "${SYSTEMD_SERVICE_NAME}" >/dev/null 2>&1; then
        printf 'systemd'
        return 0
    fi
    if [[ -f "${PROJECT_DIR}/${LOCAL_PID_FILE}" ]]; then
        printf 'background'
        return 0
    fi
    printf 'background'
}
