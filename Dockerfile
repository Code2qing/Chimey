# 基础镜像使用轻量级 Python 3.12 Slim
FROM python:3.12-slim

# 设置工作目录与环境变量
WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

# 安装基础系统依赖（包括编译 asyncpg 与 pgvector 所需工具）
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    gcc \
    python3-dev \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# 从官方镜像拷贝 uv 高性能包管理器
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# 1. 拷贝依赖定义文件（利用 Docker 分层缓存机制）
COPY pyproject.toml uv.lock ./

# 2. 预先安装项目所有第三方依赖到 /app/.venv（只要 lock 文件没改，修改业务代码绝不会重新下载依赖）
RUN uv sync --frozen --no-dev --no-install-project

# 3. 拷贝项目全部代码
COPY . .

# 4. 安装项目本身
RUN uv sync --frozen --no-dev

# 暴露端口（如后续有 Webhook 或监控）
EXPOSE 8000

# 容器入口：分流所有控制台输出到挂载的日志目录（容器重建不丢日志），
# 最后 exec "$@" 执行下面的 CMD，保持信号透传
RUN chmod +x /app/docker/entrypoint.sh
ENTRYPOINT ["/app/docker/entrypoint.sh"]

# 默认启动命令（exec 格式：无中间 sh 包裹，ENTRYPOINT 会先做日志分流与数据库迁移，
# 再 exec 本命令；配合 init: true 使应用进程能收到停止信号）
CMD ["python", "-m", "src.main"]
