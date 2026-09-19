# 基础镜像使用轻量级 Python 3.12 Slim
FROM python:3.12-slim

# 设置工作目录与环境变量
WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_SYSTEM_PYTHON=1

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

# 拷贝依赖定义文件
COPY pyproject.toml uv.lock* ./

# 安装项目所有依赖（不包含开发测试依赖）
RUN uv pip install --no-cache -r pyproject.toml

# 拷贝项目全部代码
COPY . .

# 暴露端口（如后续有 Webhook 或监控）
EXPOSE 8000

# 默认启动命令：运行 Alembic 数据库迁移后启动 Memoflow 主服务
CMD ["sh", "-c", "uv run alembic upgrade head && python -m src.main"]
