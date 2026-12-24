#!/usr/bin/env bash
# 终端输出样式与 TTY 安全的交互式输入工具（兼容 Bash 3.2+ / macOS / Linux）

if ! type L >/dev/null 2>&1; then
    _UI_MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    # shellcheck source=scripts/deploy/i18n.sh
    source "${_UI_MOD_DIR}/i18n.sh"
fi

# 颜色初始化：非交互终端或设置 NO_COLOR 时自动禁用
ui_init_colors() {
    if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
        C_RESET='\033[0m'
        C_BOLD='\033[1m'
        C_DIM='\033[2m'
        C_RED='\033[31m'
        C_GREEN='\033[32m'
        C_YELLOW='\033[33m'
        C_BLUE='\033[34m'
        C_CYAN='\033[36m'
    else
        C_RESET=''
        C_BOLD=''
        C_DIM=''
        C_RED=''
        C_GREEN=''
        C_YELLOW=''
        C_BLUE=''
        C_CYAN=''
    fi
}

ui_init_colors

ui_info() {
    printf "%b[INFO]%b %s\n" "${C_BLUE}" "${C_RESET}" "$*"
}

ui_ok() {
    printf "%b[OK]%b %s\n" "${C_GREEN}" "${C_RESET}" "$*"
}

ui_warn() {
    printf "%b[WARN]%b %s\n" "${C_YELLOW}" "${C_RESET}" "$*" >&2
}

ui_err() {
    printf "%b[ERROR]%b %s\n" "${C_RED}" "${C_RESET}" "$*" >&2
}

ui_step() {
    printf "\n%b==> %s%b\n" "${C_BOLD}${C_CYAN}" "$*" "${C_RESET}"
}

ui_banner() {
    printf "%b\n" "${C_BOLD}${C_CYAN}"
    printf "============================================================\n"
    printf "  %s\n" "$(L "Chimey (轻铃) 一键部署与运维脚本" "Chimey — Interactive Deploy & Ops CLI")"
    printf "============================================================%b\n" "${C_RESET}"
}

# 检测当前是否存在可交互的终端（支持 curl | bash 场景通过 /dev/tty 读取）
ui_require_tty() {
    if [[ ! -r /dev/tty ]]; then
        ui_err "$(L "当前环境没有可交互终端 (/dev/tty 不可读)，无法启动配置向导。" "No interactive terminal detected (/dev/tty is not readable); cannot start setup wizard.")"
        ui_info "$(L "请在交互式终端中运行，或提前准备好 .env 后使用相应子命令。" "Run inside an interactive terminal, or prepare .env in advance and run lifecycle subcommands.")"
        exit 1
    fi
}

# 读取一行普通输入：ui_read_line <提示语> [默认值]
# 结果通过全局变量 REPLY 返回（避免子壳吞掉终端提示）
ui_read_line() {
    local prompt="$1"
    local default_val="${2:-}"
    local input=""

    if [[ -n "$default_val" ]]; then
        printf "%b%s%b [%b%s%b]: " "${C_BOLD}" "$prompt" "${C_RESET}" "${C_DIM}" "$default_val" "${C_RESET}" > /dev/tty
    else
        printf "%b%s%b: " "${C_BOLD}" "$prompt" "${C_RESET}" > /dev/tty
    fi

    if ! IFS= read -r input < /dev/tty; then
        printf "\n" > /dev/tty
        ui_err "$(L "输入已中断。" "Input interrupted.")"
        exit 130
    fi

    if [[ -z "$input" ]]; then
        REPLY="$default_val"
    else
        REPLY="$input"
    fi
}

# 读取一行可见输入（用于 Token / 密钥粘贴：已有值仅展示脱敏提示，新输入正常回显便于核对）
ui_read_visible_token() {
    local prompt="$1"
    local masked_hint="${2:-}"
    local input=""

    if [[ -n "$masked_hint" ]]; then
        printf "%b%s%b [%s: %b%s%b, %s]: " \
            "${C_BOLD}" "$prompt" "${C_RESET}" \
            "$(L "当前" "current")" "${C_DIM}" "$masked_hint" "${C_RESET}" \
            "$(L "回车保留" "Enter to keep")" > /dev/tty
    else
        printf "%b%s%b: " "${C_BOLD}" "$prompt" "${C_RESET}" > /dev/tty
    fi

    if ! IFS= read -r input < /dev/tty; then
        printf "\n" > /dev/tty
        ui_err "$(L "输入已中断。" "Input interrupted.")"
        exit 130
    fi
    REPLY="$input"
}

# 读取密码类敏感输入（不回显）：ui_read_secret <提示语> [已存在时的脱敏展示]
ui_read_secret() {
    local prompt="$1"
    local masked_hint="${2:-}"
    local input=""

    if [[ -n "$masked_hint" ]]; then
        printf "%b%s%b [%s: %b%s%b, %s]: " \
            "${C_BOLD}" "$prompt" "${C_RESET}" \
            "$(L "当前" "current")" "${C_DIM}" "$masked_hint" "${C_RESET}" \
            "$(L "回车保留；输入不回显" "Enter to keep; hidden input")" > /dev/tty
    else
        printf "%b%s%b %b(%s)%b: " \
            "${C_BOLD}" "$prompt" "${C_RESET}" \
            "${C_DIM}" "$(L "输入不回显，粘贴/输入后按回车" "hidden input; type/paste and press Enter")" "${C_RESET}" > /dev/tty
    fi

    if ! IFS= read -rs input < /dev/tty; then
        printf "\n" > /dev/tty
        ui_err "$(L "输入已中断。" "Input interrupted.")"
        exit 130
    fi
    printf "\n" > /dev/tty
    REPLY="$input"
}

# 是/否确认：ui_confirm <问题> [y|n，默认 n]
# 返回 0 表示 Yes，返回 1 表示 No
ui_confirm() {
    local prompt="$1"
    local default_ans="${2:-n}"
    local hint="[y/N]"
    local ans=""

    if [[ "$default_ans" == "y" || "$default_ans" == "Y" ]]; then
        hint="[Y/n]"
    fi

    while true; do
        printf "%b%s%b %s: " "${C_BOLD}" "$prompt" "${C_RESET}" "$hint" > /dev/tty
        if ! IFS= read -r ans < /dev/tty; then
            printf "\n" > /dev/tty
            exit 130
        fi
        ans="$(printf '%s' "$ans" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
        if [[ -z "$ans" ]]; then
            [[ "$default_ans" == "y" || "$default_ans" == "Y" ]] && return 0 || return 1
        fi
        case "$ans" in
            y|yes) return 0 ;;
            n|no)  return 1 ;;
            *)     ui_warn "$(L "请输入 y 或 n。" "Please enter y or n.")" ;;
        esac
    done
}

# 数字菜单选择：ui_select <标题> <默认序号(1-based)> <选项1> <选项2> ...
# 选中序号（1-based）存入全局变量 REPLY
ui_select() {
    local title="$1"
    local default_idx="$2"
    shift 2
    local total="$#"
    local idx=1
    local choice=""
    local default_tag=""
    default_tag="$(L "默认" "default")"

    printf "\n%b%s%b\n" "${C_BOLD}" "$title" "${C_RESET}" > /dev/tty
    for item in "$@"; do
        if [[ "$idx" -eq "$default_idx" ]]; then
            printf "  %b%d)%b %s %b(%s)%b\n" "${C_CYAN}" "$idx" "${C_RESET}" "$item" "${C_DIM}" "$default_tag" "${C_RESET}" > /dev/tty
        else
            printf "  %b%d)%b %s\n" "${C_CYAN}" "$idx" "${C_RESET}" "$item" > /dev/tty
        fi
        idx=$((idx + 1))
    done

    while true; do
        printf "%s [1-%d] (%s %d): " "$(L "请选择" "Select")" "$total" "$default_tag" "$default_idx" > /dev/tty
        if ! IFS= read -r choice < /dev/tty; then
            printf "\n" > /dev/tty
            exit 130
        fi
        choice="$(printf '%s' "$choice" | tr -d '[:space:]')"
        if [[ -z "$choice" ]]; then
            REPLY="$default_idx"
            return 0
        fi
        if [[ "$choice" =~ ^[0-9]+$ ]] && [[ "$choice" -ge 1 && "$choice" -le "$total" ]]; then
            REPLY="$choice"
            return 0
        fi
        ui_warn "$(L "无效选项，请输入 1 到 ${total} 之间的数字。" "Invalid choice. Enter a number between 1 and ${total}.")"
    done
}

# 去除字符串首尾空白
str_trim() {
    local val="$1"
    val="${val#"${val%%[![:space:]]*}"}"
    val="${val%"${val##*[![:space:]]}"}"
    printf '%s' "$val"
}

# 敏感字符串脱敏（前 4 后 4）
ui_mask_secret() {
    local val="${1:-}"
    local len="${#val}"
    if [[ "$len" -eq 0 ]]; then
        L "未设置" "Not set"
    elif [[ "$len" -le 8 ]]; then
        printf '****'
    else
        printf '%s…%s' "${val:0:4}" "${val:len-4:4}"
    fi
}
