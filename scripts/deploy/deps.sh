#!/usr/bin/env bash
# 运行环境检测与缺失依赖交互式安装（git / Docker / Docker Compose / uv）

DOCKER_USE_SUDO=0

deps_detect_os() {
    case "$(uname -s)" in
        Linux*)  printf 'linux' ;;
        Darwin*) printf 'macos' ;;
        *)       printf 'other' ;;
    esac
}

deps_run_privileged() {
    if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
        "$@"
        return $?
    fi
    if command -v sudo >/dev/null 2>&1; then
        sudo "$@"
        return $?
    fi
    ui_err "$(L "当前非 root 用户且未找到 sudo，请使用 root 权限执行或手动安装依赖。" "Not running as root and sudo is unavailable. Run as root or install dependencies manually.")"
    return 1
}

deps_refresh_uv_path() {
    local dir=""
    for dir in "${HOME}/.local/bin" "${HOME}/.cargo/bin"; do
        if [[ -d "$dir" && ":${PATH}:" != *":${dir}:"* ]]; then
            export PATH="${dir}:${PATH}"
        fi
    done
}

deps_install_linux_pkg() {
    local pkg="$1"
    if command -v apt-get >/dev/null 2>&1; then
        deps_run_privileged apt-get update -y && deps_run_privileged apt-get install -y "$pkg"
    elif command -v dnf >/dev/null 2>&1; then
        deps_run_privileged dnf install -y "$pkg"
    elif command -v yum >/dev/null 2>&1; then
        deps_run_privileged yum install -y "$pkg"
    elif command -v pacman >/dev/null 2>&1; then
        deps_run_privileged pacman -Sy --noconfirm "$pkg"
    elif command -v apk >/dev/null 2>&1; then
        deps_run_privileged apk add --no-cache "$pkg"
    else
        ui_err "$(L "未识别的 Linux 包管理器，请手动安装: $pkg" "Unrecognized Linux package manager. Please install manually: $pkg")"
        return 1
    fi
}

deps_ensure_git() {
    if command -v git >/dev/null 2>&1; then
        return 0
    fi
    local os_type=""
    os_type="$(deps_detect_os)"
    ui_warn "$(L "未检测到 git。" "git not detected.")"

    if [[ "$os_type" == "linux" ]]; then
        if ui_confirm "$(L "是否自动安装 git？" "Install git automatically?")" "y"; then
            deps_install_linux_pkg git
            ui_ok "$(L "git 安装完成" "git installed"): $(git --version)"
            return 0
        fi
    else
        ui_info "$(L "macOS 请运行: xcode-select --install  或  brew install git" "On macOS, run: xcode-select --install  or  brew install git")"
    fi

    ui_err "$(L "缺少 git，无法继续。" "git is required to continue.")"
    exit 1
}

deps_install_docker_linux() {
    if ! command -v curl >/dev/null 2>&1; then
        deps_install_linux_pkg curl
    fi
    ui_info "$(L "正在通过 Docker 官方安装脚本安装 Docker Engine 与 Compose 插件..." "Installing Docker Engine & Compose plugin via official script...")"
    curl -fsSL https://get.docker.com | deps_run_privileged sh

    if command -v systemctl >/dev/null 2>&1; then
        deps_run_privileged systemctl enable --now docker || true
    fi
    if [[ "${EUID:-$(id -u)}" -ne 0 ]] && getent group docker >/dev/null 2>&1; then
        deps_run_privileged usermod -aG docker "$USER" || true
        ui_info "$(L "已将当前用户 ($USER) 加入 docker 组（重登终端后可免 sudo 使用 docker）。" "Added $USER to the docker group (re-login to run docker without sudo).")"
    fi
}

deps_check_docker_daemon() {
    if docker info >/dev/null 2>&1; then
        DOCKER_USE_SUDO=0
        return 0
    fi
    if [[ "$(deps_detect_os)" == "linux" ]] && command -v sudo >/dev/null 2>&1 && sudo docker info >/dev/null 2>&1; then
        DOCKER_USE_SUDO=1
        ui_info "$(L "当前会话尚未刷新 docker 用户组权限，本次部署将自动通过 sudo 调用 Docker。" "Current session has not picked up docker group permissions; using sudo docker for this run.")"
        return 0
    fi
    ui_err "$(L "Docker 守护进程未运行或当前用户无访问权限。" "Docker daemon is not running or not accessible by the current user.")"
    if [[ "$(deps_detect_os)" == "macos" ]]; then
        ui_info "$(L "请先启动 Docker Desktop / OrbStack / Colima 后重试。" "Please start Docker Desktop / OrbStack / Colima and try again.")"
    else
        ui_info "$(L "请执行: sudo systemctl start docker  并确认当前用户在 docker 组中。" "Run: sudo systemctl start docker  and ensure your user is in the docker group.")"
    fi
    exit 1
}

deps_ensure_docker() {
    local os_type=""
    os_type="$(deps_detect_os)"

    if ! command -v docker >/dev/null 2>&1; then
        ui_warn "$(L "未检测到 Docker。" "Docker not detected.")"
        if [[ "$os_type" == "linux" ]]; then
            if ui_confirm "$(L "是否使用官方安装脚本 (https://get.docker.com) 自动安装 Docker？" "Install Docker automatically via https://get.docker.com?")" "y"; then
                deps_install_docker_linux
            else
                ui_info "$(L "请参考 https://docs.docker.com/engine/install/ 手动安装后重试。" "See https://docs.docker.com/engine/install/ to install manually, then retry.")"
                exit 1
            fi
        else
            ui_info "$(L "macOS 请安装 Docker Desktop（brew install --cask docker）或 OrbStack 后启动重试。" "On macOS, install Docker Desktop (brew install --cask docker) or OrbStack, start it, and retry.")"
            exit 1
        fi
    fi

    deps_check_docker_daemon

    local compose_ok=0
    if [[ "$DOCKER_USE_SUDO" -eq 1 ]]; then
        sudo docker compose version >/dev/null 2>&1 && compose_ok=1
    else
        docker compose version >/dev/null 2>&1 && compose_ok=1
    fi

    if [[ "$compose_ok" -ne 1 ]]; then
        ui_warn "$(L "未检测到 Docker Compose v2 插件 (docker compose)。" "Docker Compose v2 plugin (docker compose) not detected.")"
        if [[ "$os_type" == "linux" ]] && ui_confirm "$(L "是否尝试安装 docker-compose-plugin？" "Install docker-compose-plugin?")" "y"; then
            deps_install_linux_pkg docker-compose-plugin
        else
            ui_info "$(L "请参考 https://docs.docker.com/compose/install/ 安装 Docker Compose v2 后重试。" "See https://docs.docker.com/compose/install/ to install Docker Compose v2, then retry.")"
            exit 1
        fi
    fi

    ui_ok "$(L "Docker 与 Docker Compose 环境就绪。" "Docker and Docker Compose are ready.")"
}

deps_ensure_uv() {
    deps_refresh_uv_path
    if command -v uv >/dev/null 2>&1; then
        ui_ok "$(L "uv 已就绪" "uv is ready"): $(uv --version)"
        return 0
    fi

    ui_warn "$(L "未检测到 uv 包管理器。" "uv package manager not detected.")"
    if ui_confirm "$(L "是否使用官方脚本自动安装 uv (https://astral.sh/uv/install.sh)？" "Install uv automatically via https://astral.sh/uv/install.sh?")" "y"; then
        if ! command -v curl >/dev/null 2>&1; then
            ui_err "$(L "安装 uv 需要 curl，请先安装 curl 或手动安装 uv。" "curl is required to install uv. Please install curl or install uv manually.")"
            exit 1
        fi
        curl -LsSf https://astral.sh/uv/install.sh | sh
        deps_refresh_uv_path
        if command -v uv >/dev/null 2>&1; then
            ui_ok "$(L "uv 安装完成" "uv installed"): $(uv --version)"
            return 0
        fi
        ui_err "$(L "uv 安装后未在 PATH 中找到，请重新打开终端或执行: source \"\$HOME/.local/bin/env\"" "uv was installed but not found in PATH. Reopen your shell or run: source \"\$HOME/.local/bin/env\"")"
        exit 1
    fi

    ui_info "$(L "请手动安装 uv 后重试:" "Please install uv manually and retry:")"
    ui_info "  curl -LsSf https://astral.sh/uv/install.sh | sh"
    exit 1
}
