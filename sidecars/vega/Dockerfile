# syntax=docker/dockerfile:1

ARG TORCH_BACKEND=cpu

# ==========================================
# 阶段 1：Builder（独立安装 vegaml[serve] 与 PyTorch）
# ==========================================
FROM python:3.12-slim AS builder

ARG TORCH_BACKEND
WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

COPY pyproject.toml .python-version README.md protocol.py fit.py server.py ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv --python 3.12 /app/.venv \
    && uv pip install --python /app/.venv/bin/python \
       --torch-backend="${TORCH_BACKEND}" \
       --no-cache .

# ==========================================
# 阶段 2：Runtime（独立 Pure vegaml Sidecar）
# ==========================================
FROM python:3.12-slim AS runtime

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    TORCH_DISABLE_NATIVE_JIT=1 \
    TOKENIZERS_PARALLELISM=false \
    HF_HOME=/app/.cache/huggingface \
    VEGA_MODEL="" \
    VEGA_BACKBONE="" \
    VEGA_THREADS="1" \
    VEGA_QUANTIZE="" \
    VEGA_POLICY_DIR=""

COPY --from=builder /app /app

EXPOSE 8001

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8001"]
