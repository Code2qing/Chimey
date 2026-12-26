# syntax=docker/dockerfile:1

# ==========================================
# 阶段 1：Builder（编译与依赖安装阶段）
# ==========================================
FROM python:3.12-slim AS builder

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

# 锁定 uv 版本，避免 latest 带来的构建不确定性
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

# 安装编译期系统依赖（仅留在 builder 阶段，不进入最终镜像）
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    python3-dev \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# 1. 挂载 lock 文件与缓存目录，预先安装第三方依赖（镜像内零缓存残留）
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-project

# 2. 拷贝项目代码并安装项目本身
COPY . /app
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev


# ==========================================
# 阶段 2：Runtime（纯净运行阶段，零额外 apt 包；卡片字体已随仓库内置于 src/assets/fonts/）
# ==========================================
FROM python:3.12-slim AS runtime

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

# 直接从 builder 阶段拷贝虚拟环境与代码，并在拷贝时顺带赋予脚本执行权限
COPY --from=builder /app /app

EXPOSE 8000

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["python", "-m", "src.main"]