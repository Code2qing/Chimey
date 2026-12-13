# ==============================================================================
# MemoFlow Custom PostgreSQL 18 Image
# Base: pgvector/pgvector:pg18 (PostgreSQL 18 + pgvector + btree_gin)
# Added OSS Extensions (100% Pure C, PostgreSQL License):
#   - pg_textsearch (PostgreSQL License): BM25 full-text search (Block-Max WAND)
#   - pg_bigm       (PostgreSQL License): 2-gram GIN index for CJK LIKE queries
# Note: Chinese tokenization for BM25 runs locally in Python (jieba) into
#       dialogue_chunks.search_text and uses Postgres built-in 'simple' config.
# ==============================================================================
FROM pgvector/pgvector:pg18 AS builder

ARG PG_TEXTSEARCH_VERSION=v1.6.1
ARG PG_BIGM_VERSION=v1.2-20261118

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        -o Acquire::Retries=5 \
        build-essential \
        ca-certificates \
        git \
        libicu-dev \
        postgresql-server-dev-18 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /tmp/build

# 1. Build pg_textsearch (BM25)
RUN git clone --depth 1 --branch "${PG_TEXTSEARCH_VERSION}" \
        https://github.com/timescale/pg_textsearch.git \
    && cd pg_textsearch \
    && make -j"$(nproc)" \
    && make install

# 2. Build pg_bigm (2-gram GIN for CJK LIKE)
RUN git clone --depth 1 --branch "${PG_BIGM_VERSION}" \
        https://github.com/pgbigm/pg_bigm.git \
    && cd pg_bigm \
    && make USE_PGXS=1 -j"$(nproc)" \
    && make USE_PGXS=1 install

# ------------------------------------------------------------------------------
# Runtime Stage (clean image without build toolchain)
# ------------------------------------------------------------------------------
FROM pgvector/pgvector:pg18

COPY --from=builder /usr/lib/postgresql/18/lib/pg_textsearch.so /usr/lib/postgresql/18/lib/
COPY --from=builder /usr/lib/postgresql/18/lib/pg_bigm.so /usr/lib/postgresql/18/lib/

COPY --from=builder /usr/share/postgresql/18/extension/pg_textsearch* /usr/share/postgresql/18/extension/
COPY --from=builder /usr/share/postgresql/18/extension/pg_bigm* /usr/share/postgresql/18/extension/

# pg_textsearch requires loading via shared_preload_libraries at server startup
CMD ["postgres", "-c", "shared_preload_libraries=pg_textsearch"]
