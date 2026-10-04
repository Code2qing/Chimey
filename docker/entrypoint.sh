#!/bin/bash
# MemoFlow 容器入口脚本
#
# 1. 把容器内所有控制台输出（stdout/stderr，包括 logging、print、
#    traceback、第三方库直写）同时分流到宿主机挂载的日志文件，
#    容器重建后历史日志不丢失；
# 2. 执行数据库迁移；
# 3. exec "$@" 让应用进程直接成为本脚本的子进程（无中间 sh -c 包裹），
#    配合 compose 的 init: true（tini 做 PID 1），SIGTERM/SIGINT 能被
#    tini 转发到应用进程，docker stop 可正常停机，不会卡 10 秒再 SIGKILL。
set -euo pipefail

LOG_DIR="${LOG_DIR:-/app/logs}"
mkdir -p "$LOG_DIR"

# 清理 30 天前的旧控制台日志，防止磁盘被占满
find "$LOG_DIR" -maxdepth 1 -name "console-*.log" -mtime +30 -delete 2>/dev/null || true

# 按天切分（容器内时间为 UTC）；同一天内重启容器则追加到同一文件
LOG_FILE="$LOG_DIR/console-$(date +%F).log"

# 此后本进程及 exec 之后进程的所有 stdout/stderr 都经 tee 分流：
# 一份照常输出到容器 stdout（docker compose logs 可见），一份追加写入文件
exec > >(tee -a "$LOG_FILE") 2>&1

echo "[entrypoint] console output -> $LOG_FILE"

# 数据库迁移（失败则因 set -e 直接退出，避免带病启动）
echo "[entrypoint] running database migrations..."
alembic upgrade head

echo "[entrypoint] starting: $*"
exec "$@"
