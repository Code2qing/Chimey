#!/usr/bin/env bash
# ==============================================================================
# Chimey (轻铃) Interactive Deploy & Ops CLI
#
# Usage:
#   1. Remote one-liner install:
#      curl -fsSL https://raw.githubusercontent.com/Code2qing/Chimey/main/deploy.sh | bash
#   2. Local repo run:
#      ./deploy.sh [deploy|status|logs|restart|stop|update|help] [options]
# ==============================================================================
set -euo pipefail

CHIMEY_REPO_URL="${CHIMEY_REPO_URL:-https://github.com/Code2qing/Chimey.git}"
CHIMEY_BRANCH="${CHIMEY_BRANCH:-main}"
DEFAULT_INSTALL_DIR="${CHIMEY_DIR:-./Chimey}"

# ---- 极简自举日志与语言探测（加载 scripts/deploy/i18n.sh 前使用） ----
boot_info() { printf "[INFO] %s\n" "$*"; }
boot_warn() { printf "[WARN] %s\n" "$*" >&2; }
boot_err()  { printf "[ERROR] %s\n" "$*" >&2; }

boot_detect_lang() {
    local raw="${CHIMEY_LANG:-${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}}"
    local lower=""
    lower="$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]')"
    case "$lower" in
        zh*) printf 'zh' ;;
        *)   printf 'en' ;;
    esac
}

boot_L() {
    if [[ "${BOOT_LANG:-en}" == "zh" ]]; then
        printf '%s' "$1"
    else
        printf '%s' "$2"
    fi
}

# 解析脚本所在目录（支持 curl | bash 时 BASH_SOURCE 为空）
detect_script_dir() {
    local src="${BASH_SOURCE[0]:-}"
    if [[ -n "$src" && -f "$src" ]]; then
        (cd "$(dirname "$src")" && pwd)
    else
        printf ''
    fi
}

# 从参数中提取 --dir 值，供远端自举阶段使用
extract_dir_arg() {
    while [[ "$#" -gt 0 ]]; do
        case "$1" in
            --dir)
                [[ "$#" -ge 2 ]] && printf '%s' "$2"
                return 0
                ;;
            --dir=*)
                printf '%s' "${1#*=}"
                return 0
                ;;
        esac
        shift
    done
}

# 从参数中提取 --lang 值（提前识别以便 --help 与自举阶段即时生效）
extract_lang_arg() {
    while [[ "$#" -gt 0 ]]; do
        case "$1" in
            --lang)
                [[ "$#" -ge 2 ]] && printf '%s' "$2"
                return 0
                ;;
            --lang=*)
                printf '%s' "${1#*=}"
                return 0
                ;;
        esac
        shift
    done
}

# 远端自举阶段确保 git 可用
bootstrap_ensure_git() {
    command -v git >/dev/null 2>&1 && return 0
    boot_warn "$(boot_L "未检测到 git，克隆 Chimey 仓库需要先安装 git。" "git not found. git is required to clone the Chimey repository.")"
    if [[ "$(uname -s)" == "Linux" && -r /dev/tty ]]; then
        local ans=""
        printf "%s [Y/n]: " "$(boot_L "是否尝试自动安装 git？" "Attempt to install git automatically?")" > /dev/tty
        IFS= read -r ans < /dev/tty || exit 130
        ans="$(printf '%s' "$ans" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
        if [[ -z "$ans" || "$ans" == "y" || "$ans" == "yes" ]]; then
            local sudo_cmd=""
            [[ "${EUID:-$(id -u)}" -ne 0 ]] && command -v sudo >/dev/null 2>&1 && sudo_cmd="sudo"
            if command -v apt-get >/dev/null 2>&1; then
                $sudo_cmd apt-get update -y && $sudo_cmd apt-get install -y git
            elif command -v dnf >/dev/null 2>&1; then
                $sudo_cmd dnf install -y git
            elif command -v yum >/dev/null 2>&1; then
                $sudo_cmd yum install -y git
            elif command -v pacman >/dev/null 2>&1; then
                $sudo_cmd pacman -Sy --noconfirm git
            elif command -v apk >/dev/null 2>&1; then
                $sudo_cmd apk add --no-cache git
            fi
        fi
    fi
    command -v git >/dev/null 2>&1 || { boot_err "$(boot_L "请先安装 git 后重试。" "Please install git and try again.")"; exit 1; }
}

# 远端 curl | bash 入口：克隆仓库后移交仓库内 deploy.sh 执行
bootstrap_remote_repo() {
    local arg_lang=""
    arg_lang="$(extract_lang_arg "$@")"
    if [[ -n "$arg_lang" ]]; then
        local lower_arg=""
        lower_arg="$(printf '%s' "$arg_lang" | tr '[:upper:]' '[:lower:]')"
        case "$lower_arg" in
            zh*) BOOT_LANG="zh" ;;
            *)   BOOT_LANG="en" ;;
        esac
    else
        BOOT_LANG="$(boot_detect_lang)"
    fi

    bootstrap_ensure_git
    local target_dir=""
    target_dir="$(extract_dir_arg "$@")"

    if [[ -z "$target_dir" ]]; then
        if [[ -r /dev/tty ]]; then
            local input=""
            printf "%s [%s]: " "$(boot_L "请输入 Chimey 安装目录" "Enter Chimey installation directory")" "$DEFAULT_INSTALL_DIR" > /dev/tty
            IFS= read -r input < /dev/tty || exit 130
            target_dir="${input:-$DEFAULT_INSTALL_DIR}"
        else
            target_dir="$DEFAULT_INSTALL_DIR"
        fi
    fi

    if [[ -d "$target_dir/.git" && -f "$target_dir/scripts/deploy/wizard.sh" ]]; then
        boot_info "$(boot_L "目录 ${target_dir} 已存在 Chimey 仓库，直接复用..." "Chimey repo already exists in ${target_dir}, reusing...")"
    elif [[ -e "$target_dir" ]]; then
        boot_err "$(boot_L "目标目录已存在且不是 Chimey 仓库: ${target_dir}" "Target directory exists and is not a Chimey repository: ${target_dir}")"
        exit 1
    else
        boot_info "$(boot_L "正在克隆 Chimey 仓库 (${CHIMEY_BRANCH}) 至 ${target_dir}..." "Cloning Chimey (${CHIMEY_BRANCH}) into ${target_dir}...")"
        git clone --branch "$CHIMEY_BRANCH" "$CHIMEY_REPO_URL" "$target_dir"
    fi

    local abs_dir=""
    abs_dir="$(cd "$target_dir" && pwd)"
    boot_info "$(boot_L "正在进入 ${abs_dir} 启动部署向导..." "Entering ${abs_dir} and launching deployment wizard...")"
    if [[ -r /dev/tty ]]; then
        exec bash "${abs_dir}/deploy.sh" "$@" < /dev/tty
    else
        exec bash "${abs_dir}/deploy.sh" "$@"
    fi
}

# 加载模块化部署库
load_deploy_modules() {
    local mod_dir="${PROJECT_DIR}/scripts/deploy"
    # shellcheck source=scripts/deploy/i18n.sh
    source "${mod_dir}/i18n.sh"
    # shellcheck source=scripts/deploy/ui.sh
    source "${mod_dir}/ui.sh"
    # shellcheck source=scripts/deploy/state.sh
    source "${mod_dir}/state.sh"
    # shellcheck source=scripts/deploy/env_file.sh
    source "${mod_dir}/env_file.sh"
    # shellcheck source=scripts/deploy/validators.sh
    source "${mod_dir}/validators.sh"
    # shellcheck source=scripts/deploy/deps.sh
    source "${mod_dir}/deps.sh"
    # shellcheck source=scripts/deploy/wizard.sh
    source "${mod_dir}/wizard.sh"
    # shellcheck source=scripts/deploy/docker_ops.sh
    source "${mod_dir}/docker_ops.sh"
    # shellcheck source=scripts/deploy/local_ops.sh
    source "${mod_dir}/local_ops.sh"
}

print_usage() {
    if [[ "${DEPLOY_LANG:-en}" == "zh" ]]; then
        cat <<'EOF'
用法:
  ./deploy.sh [命令] [选项]

命令:
  deploy            交互式引导配置并部署启动服务（默认）
  status            查看当前服务运行状态
  logs [service]    查看并跟踪实时日志（Docker 模式默认 app，可传 postgres/redis）
  restart           重启 Chimey 服务
  stop              停止 Chimey 服务
  update            拉取最新代码、同步依赖/重建镜像并重启
  help              显示本帮助信息

选项:
  --mode <docker|local>   指定部署模式（Docker Compose 或本地 uv 源码）
  --lang <en|zh>          指定交互界面语言（默认自动检测，也支持 CHIMEY_LANG 环境变量）
  --reconfigure           即使已存在 .env，也强制重新进入配置向导
  --no-start              仅完成依赖检查与 .env 生成，不启动服务
  --dir <path>            远端 curl | bash 安装时指定目标目录（默认 ./Chimey）
  -h, --help              显示本帮助信息

远端一键部署示例:
  curl -fsSL https://raw.githubusercontent.com/Code2qing/Chimey/main/deploy.sh | bash
EOF
    else
        cat <<'EOF'
Usage:
  ./deploy.sh [command] [options]

Commands:
  deploy            Interactive setup wizard and service deployment (default)
  status            Show current service status
  logs [service]    Follow live logs (Docker mode defaults to app; supports postgres/redis)
  restart           Restart Chimey service
  stop              Stop Chimey service
  update            Pull latest code, rebuild/sync dependencies, and restart
  help              Show this help message

Options:
  --mode <docker|local>   Choose deployment mode (Docker Compose or local uv source)
  --lang <en|zh>          Set CLI language (auto-detected by default; also supports CHIMEY_LANG)
  --reconfigure           Force re-running the setup wizard even if .env exists
  --no-start              Check dependencies and generate .env without starting services
  --dir <path>            Target directory for remote curl | bash install (default: ./Chimey)
  -h, --help              Show this help message

Remote one-liner example:
  curl -fsSL https://raw.githubusercontent.com/Code2qing/Chimey/main/deploy.sh | bash
EOF
    fi
}

print_post_deploy_checklist() {
    local mode="$1"
    printf "\n%b============================================================\n" "${C_GREEN}${C_BOLD}"
    printf "  %s\n" "$(L "Chimey 部署就绪！首次使用请完成以下 3 步：" "Chimey is ready! Complete these 3 steps to get started:")"
    printf "============================================================%b\n" "${C_RESET}"
    printf "  1. %s\n" "$(L "将 Bot 拉入目标群组（推荐直接设为群管理员；或到 @BotFather 关闭 Privacy Mode）。" "Add the Bot to your Telegram group (recommended: make it admin, or disable Privacy Mode in @BotFather).")"
    printf "  2. %s\n" "$(L "用超管账号私聊 Bot 发送 /start →【⚙️ 全局配置】配置模型供应商与默认主模型。" "DM the Bot from your Super Admin account, send /start → [⚙️ Global Config] to configure an LLM provider and default model.")"
    printf "  3. %s\n\n" "$(L "在超管私聊发送 /activate <群组ID>（或在【📋 群组管理】中）启用目标群组。" "Send /activate <chat_id> in Super Admin DM (or enable the group in [📋 Groups]).")"
    printf "  %s (%s: %s):\n" "$(L "常用运维命令" "Common ops commands")" "$(L "当前模式" "mode")" "$mode"
    printf "    ./deploy.sh status    # %s\n" "$(L "查看运行状态" "Check service status")"
    printf "    ./deploy.sh logs      # %s\n" "$(L "跟踪实时日志" "Follow live logs")"
    printf "    ./deploy.sh restart   # %s\n" "$(L "重启服务" "Restart service")"
    printf "    ./deploy.sh update    # %s\n" "$(L "拉取代码并更新部署" "Pull updates and redeploy")"
    printf "    ./deploy.sh stop      # %s\n\n" "$(L "停止服务" "Stop service")"
}

select_wizard_language() {
    if [[ "${DEPLOY_LANG_EXPLICIT:-0}" -eq 1 ]]; then
        return 0
    fi
    local default_idx=1
    [[ "${DEPLOY_LANG:-en}" == "zh" ]] && default_idx=2
    ui_select "Language / 选择语言" "$default_idx" \
        "English" \
        "简体中文"
    if [[ "$REPLY" -eq 2 ]]; then
        deploy_init_lang "zh"
    else
        deploy_init_lang "en"
    fi
}

select_deploy_mode() {
    local explicit_mode="${1:-}"
    if [[ "$explicit_mode" == "docker" || "$explicit_mode" == "local" ]]; then
        REPLY="$explicit_mode"
        return 0
    fi
    if [[ -n "$explicit_mode" ]]; then
        ui_err "$(L "不支持的部署模式: ${explicit_mode}（仅支持 docker 或 local）。" "Unsupported deploy mode: ${explicit_mode} (expected docker or local).")"
        exit 1
    fi

    local default_idx=1
    local saved_mode=""
    saved_mode="$(state_resolve_mode "")"
    [[ "$saved_mode" == "local" ]] && default_idx=2

    ui_select "$(L "请选择部署方式" "Choose deployment mode")" "$default_idx" \
        "$(L "Docker Compose 一键部署（推荐：自动拉起内置 PG18 扩展镜像 + Redis + App）" "Docker Compose one-click deploy (Recommended: bundled PG18 + Redis + App)")" \
        "$(L "本地 uv 源码部署（连接你自建的 PostgreSQL 17/18 与 Redis 7.2+）" "Local uv source deploy (connect to your own PostgreSQL 17/18 & Redis 7.2+)")"

    if [[ "$REPLY" -eq 1 ]]; then
        REPLY="docker"
    else
        REPLY="local"
    fi
}

run_deploy_command() {
    local explicit_mode="$1"
    local reconfigure="$2"
    local no_start="$3"

    ui_require_tty
    select_wizard_language
    ui_banner
    select_deploy_mode "$explicit_mode"
    local mode="$REPLY"

    ui_step "$(L "检查运行环境依赖 (${mode} 模式)" "Checking runtime dependencies (${mode} mode)")"
    if [[ "$mode" == "docker" ]]; then
        deps_ensure_docker
    else
        deps_ensure_uv
    fi

    wizard_run "$mode" "$reconfigure"

    if [[ "$no_start" -eq 1 ]]; then
        state_save "$mode"
        ui_ok "$(L "已完成配置准备（--no-start 模式，未启动服务）。" "Configuration ready (--no-start enabled; services were not started).")"
        return 0
    fi

    if [[ "$mode" == "docker" ]]; then
        docker_deploy_start
        print_post_deploy_checklist "docker"
    else
        local_deploy_start
        print_post_deploy_checklist "local"
    fi
}

run_lifecycle_command() {
    local cmd="$1"
    local explicit_mode="$2"
    local extra_arg="${3:-}"

    local mode=""
    mode="$(state_resolve_mode "$explicit_mode")"
    if [[ -z "$mode" ]]; then
        ui_err "$(L "未能识别当前部署模式，请先运行 ./deploy.sh 部署，或通过 --mode docker|local 显式指定。" "Unable to detect deployment mode. Run ./deploy.sh first or pass --mode docker|local.")"
        exit 1
    fi

    case "${mode}:${cmd}" in
        docker:status)  docker_cmd_status ;;
        docker:logs)    docker_cmd_logs "$extra_arg" ;;
        docker:restart) docker_cmd_restart ;;
        docker:stop)    docker_cmd_stop ;;
        docker:update)  docker_cmd_update ;;
        local:status)   local_cmd_status ;;
        local:logs)     local_cmd_logs ;;
        local:restart)  local_cmd_restart ;;
        local:stop)     local_cmd_stop ;;
        local:update)   local_cmd_update ;;
        *)
            ui_err "$(L "不支持的命令组合: ${mode}:${cmd}" "Unsupported command combination: ${mode}:${cmd}")"
            exit 1
            ;;
    esac
}

main() {
    local script_dir=""
    script_dir="$(detect_script_dir)"

    if [[ -z "$script_dir" || ! -f "${script_dir}/scripts/deploy/ui.sh" ]]; then
        bootstrap_remote_repo "$@"
        return 0
    fi

    PROJECT_DIR="$script_dir"
    load_deploy_modules

    local pre_lang=""
    pre_lang="$(extract_lang_arg "$@")"
    deploy_init_lang "$pre_lang"

    local cmd="deploy"
    local explicit_mode=""
    local reconfigure=0
    local no_start=0
    local extra_arg=""

    if [[ "$#" -gt 0 ]]; then
        case "$1" in
            deploy|status|logs|restart|stop|update|help)
                cmd="$1"
                shift
                ;;
            -h|--help)
                cmd="help"
                shift
                ;;
        esac
    fi

    while [[ "$#" -gt 0 ]]; do
        case "$1" in
            --mode)
                [[ "$#" -ge 2 ]] || { ui_err "$(L "--mode 需要参数 (docker 或 local)" "--mode requires a value (docker or local)")"; exit 1; }
                explicit_mode="$2"
                shift 2
                ;;
            --mode=*)
                explicit_mode="${1#*=}"
                shift
                ;;
            --lang)
                [[ "$#" -ge 2 ]] || { ui_err "$(L "--lang 需要参数 (en 或 zh)" "--lang requires a value (en or zh)")"; exit 1; }
                deploy_init_lang "$2"
                shift 2
                ;;
            --lang=*)
                deploy_init_lang "${1#*=}"
                shift
                ;;
            --reconfigure)
                reconfigure=1
                shift
                ;;
            --no-start)
                no_start=1
                shift
                ;;
            --dir)
                shift 2
                ;;
            --dir=*)
                shift
                ;;
            -h|--help)
                print_usage
                exit 0
                ;;
            *)
                if [[ "$cmd" == "logs" && -z "$extra_arg" ]]; then
                    extra_arg="$1"
                    shift
                else
                    ui_err "$(L "未知参数: $1" "Unknown argument: $1")"
                    print_usage
                    exit 1
                fi
                ;;
        esac
    done

    case "$cmd" in
        help)
            print_usage
            ;;
        deploy)
            run_deploy_command "$explicit_mode" "$reconfigure" "$no_start"
            ;;
        status|logs|restart|stop|update)
            run_lifecycle_command "$cmd" "$explicit_mode" "$extra_arg"
            ;;
    esac
}

main "$@"
