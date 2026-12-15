#!/bin/bash
# Chimey 容器入口脚本
#
# 1. 把容器内所有控制台输出（stdout/stderr，包括 logging、print、
#    traceback、第三方库直写）经 Python 轮转分流脚本实时镜像输出到 stdout
#    并按天 + 单文件体积上限自动切割至宿主机挂载目录，运行期无需重启即自动轮转与清理；
# 2. 执行数据库迁移；
# 3. exec "$@" 让应用进程直接成为本脚本的子进程（无中间 sh -c 包裹），
#    配合 compose 的 init: true（tini 做 PID 1），SIGTERM/SIGINT 能被
#    tini 转发到应用进程，docker stop 可正常停机，不会卡 10 秒再 SIGKILL。
set -euo pipefail

export LOG_DIR="${LOG_DIR:-/app/logs}"
export LOG_MAX_BYTES="${LOG_MAX_BYTES:-52428800}"
export LOG_RETENTION_DAYS="${LOG_RETENTION_DAYS:-30}"
mkdir -p "$LOG_DIR"

# 此后本进程及 exec 之后进程的所有 stdout/stderr 都经 log_rotator.py 实时分流：
# 一份照常输出到容器 stdout（docker compose logs 可见），一份运行期自动按天/按大小轮转写入文件
exec > >(python3 /app/docker/log_rotator.py) 2>&1

echo "[entrypoint] console rotating output -> $LOG_DIR (max_bytes=$LOG_MAX_BYTES, retention_days=$LOG_RETENTION_DAYS)"

# 数据库迁移（失败则因 set -e 直接退出，避免带病启动）
echo "[entrypoint] running database migrations..."
alembic upgrade head

echo "[entrypoint] starting: $*"
exec "$@"
