# PostgreSQL 16 → PostgreSQL 18 生产环境迁移指南

本指南适用于将存量 MemoFlow 生产数据库（`pgvector/pgvector:pg16` + `pg_trgm`）安全升级至 **PostgreSQL 18** 自定义镜像（`memoflow-postgres:pg18`，内置纯 C 扩展 `pgvector`、`pg_textsearch`、`pg_bigm`；中文分词由应用侧本地 `jieba` 写入 `dialogue_chunks.search_text` 列），并完成 `0019_pg18_bm25_and_bigm_search` 索引切换。

> [!IMPORTANT]
> 1. **大版本不兼容数据目录**：PostgreSQL 16 与 18 的数据目录二进制格式不兼容，且 PG 18 官方镜像已将默认挂载点从 `/var/lib/postgresql/data` 变更为 `/var/lib/postgresql`（实际 `PGDATA=/var/lib/postgresql/18/docker`）。**切勿直接复用旧卷目录启动 PG 18**。
> 2. **保留旧卷与旧配置兜底回滚**：本流程采用**独立新卷（`memoflow_postgres18_data`）+ 逻辑备份恢复（`pg_dump` / `pg_restore`）**，迁移完成并验收前绝不删除旧卷 `memoflow_postgres_data` 和备份的 `docker-compose.pg16.bak.yml`，异常可在 1 分钟内切回 PG 16。
> 3. **针对百万级以上数据优化**：步骤中通过只读挂载 `./backups` 避免 `docker cp` 重复占盘、用 `pg_restore -L` 跳过即将被 `0019` 废弃的两张旧 `pg_trgm` 索引，并显式配置 `shm_size` 与内存分级参数，防止 500 万行并行建索引触发 Docker 默认 64 MB `/dev/shm` 上限或 OOM。

---

## 一、迁移前检查清单

1. **磁盘空间预估**（以 500 万条 `messages` + ~30 万条 `dialogue_chunks` 为例）：
   - 备份文件（`pg_dump -Fc` 压缩格式）：约旧库体积的 `30%~50%`；
   - PG 18 新卷：与旧库相当（约 `1.0x~1.2x`）；
   - 建议宿主机可用磁盘空间至少为当前 PG 16 卷体积的 **`2 倍`**。
2. **记录当前代码 commit 并备份 `docker-compose.yml`（用于一键回滚）**：
   ```bash
   mkdir -p ./backups
   git rev-parse HEAD > ./backups/pre_pg18_commit.txt
   cp docker-compose.yml ./backups/docker-compose.pg16.bak.yml
   ```
3. **确认当前数据库迁移版本**（`docker compose exec` 直接进入已运行容器，不会触发 `entrypoint.sh`）：
   ```bash
   docker compose exec app alembic current
   ```
   确保旧代码下已处于 `0018_drop_bot_accounts_table`（若早于 `0018`，`pg_restore` 后统一跑 `alembic upgrade head` 也会按顺序补齐）。
4. **预构建 PG 18 镜像（不停服，提前完成编译）**：
   先拉取最新代码并构建 `memoflow-postgres:pg18`，避免把镜像编译时间算进停服窗口：
   ```bash
   docker build -t memoflow-postgres:pg18 -f docker/postgres/Dockerfile docker/postgres
   ```
   *(首次编译需下载 Debian 构建依赖并编译纯 C 扩展 `pg_textsearch`、`pg_bigm`，约需 2~5 分钟。)*

---

## 二、停服与全量逻辑备份（PG 16）

> [!NOTE]
> 以下所有 `psql` / `pg_dump` / `pg_restore` 命令均在**容器内部**通过 `sh -c` 读取 `$POSTGRES_USER` 和 `$POSTGRES_DB`，确保即使宿主机 shell 未 `source .env`、且 `.env` 自定义了用户名或库名，也 100% 指向正确的数据库。

### 1. 停止应用写入（保持 PG 16 运行）

```bash
docker compose stop app
# 确认无运行中的 importer 等写入容器
```

### 2. 核对并记录旧库关键行数（用于迁移后对账）

```bash
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT 'chats' AS tbl, count(*) FROM chats
UNION ALL SELECT 'users', count(*) FROM users
UNION ALL SELECT 'messages', count(*) FROM messages
UNION ALL SELECT 'dialogue_chunks', count(*) FROM dialogue_chunks
ORDER BY tbl;
SQL
```

### 3. 导出压缩格式全量备份（`-Fc`）并校验完整性

```bash
mkdir -p ./backups
BACKUP_NAME="memoflow_pg16_$(date +%F_%H%M).dump"
BACKUP_FILE="./backups/${BACKUP_NAME}"

docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --verbose' \
  > "$BACKUP_FILE"

# 必须校验备份文件非空且 TOC 目录可正常解析，确认无误后再停旧库！
ls -lh "$BACKUP_FILE"
docker compose exec -T postgres pg_restore -l < "$BACKUP_FILE" | head -n 20
```

### 4. 停止旧 PG 16 容器（保留旧卷不动！）

```bash
docker compose stop postgres
docker compose rm -f postgres
```

> [!CAUTION]
> **切勿执行 `docker compose down -v`**！`-v` 会永久删除旧的 `memoflow_postgres_data` 数据卷。

---

## 三、更新 `docker-compose.yml` 并启动 PG 18 新库

### 1. 按宿主机内存选择迁移期参数

并行 `pg_restore -j N` 同时运行 N 条建索引任务时，峰值内存约为 `N × maintenance_work_mem` + `shared_buffers`，且需要足够的 `/dev/shm`（Docker 默认仅 64 MB，并行建索引会直接报 `No space left on device`）：

| 宿主机可用内存 | 建议 `shm_size` | 建议 `maintenance_work_mem` | 建议 `max_parallel_maintenance_workers` | 建议 `pg_restore -j` |
| :--- | :--- | :--- | :--- | :--- |
| **4 GB** | `512m` | `512MB` | `2` | `-j 2` |
| **8 GB** | `1g` | `1GB` | `2` | `-j 2` |
| **≥ 16 GB** | `2g` | `2GB` | `4` | `-j 4` |

### 2. 修改本地 `docker-compose.yml`

对照 [docker-compose.example.yml](../docker-compose.example.yml)，将 `postgres` 服务与底部 `volumes` 调整如下（关键变更：**独立新卷** + **挂载点 `/var/lib/postgresql`** + **`shm_size`** + **只读挂载 `./backups:/backups:ro`**）：

```yaml
services:
  postgres:
    build:
      context: ./docker/postgres
      dockerfile: Dockerfile
    image: memoflow-postgres:pg18
    container_name: memoflow-postgres
    restart: unless-stopped
    shm_size: 2g # 按上表根据宿主机内存调整
    command:
      - postgres
      - -c
      - shared_preload_libraries=pg_textsearch
      - -c
      - maintenance_work_mem=2GB
      - -c
      - max_parallel_maintenance_workers=4
    environment:
      POSTGRES_USER: ${POSTGRES_USER:-postgres}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-postgres}
      POSTGRES_DB: ${POSTGRES_DB:-memoflow}
    volumes:
      # PG 18+ 挂载点必须为 /var/lib/postgresql（实际数据在 18/docker 子目录）
      - postgres18_data:/var/lib/postgresql
      # 迁移期临时只读挂载宿主机备份目录（避免 docker cp 把数 GB 备份再复制进容器层）
      - ./backups:/backups:ro
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER:-postgres} -d ${POSTGRES_DB:-memoflow}"]
      interval: 5s
      timeout: 5s
      retries: 5

volumes:
  postgres18_data:
    name: memoflow_postgres18_data
  redis_data:
    name: memoflow_redis_data
```

### 3. 仅启动 PG 18 容器（先不要起 `app`）

> [!WARNING]
> `app` 容器入口脚本 [entrypoint.sh](../docker/entrypoint.sh) 会在启动时自动执行 `alembic upgrade head`，因此必须先完成数据恢复，最后再启动 `app`。

```bash
docker compose up -d postgres
```

等待健康检查通过，并验证 PG 18 版本、`/dev/shm` 大小与 `shared_preload_libraries`：

```bash
docker compose exec postgres sh -c '
  df -h /dev/shm
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT version(); SHOW shared_preload_libraries;"
'
```

预期应看到 `PostgreSQL 18.x`、`shared_preload_libraries` 为 `pg_textsearch`，且 `/dev/shm` 与配置的 `shm_size` 一致。

---

## 四、高效恢复数据（跳过废弃 `pg_trgm` 索引并延后 HNSW 重建）

这里通过 `pg_restore -L` 清单过滤同时跳过两类索引：
1. **即将被 `0019` 废弃的 `pg_trgm` 索引**（`idx_messages_text_trgm`、`idx_chunks_chat_raw_trgm`），避免白建十几分钟又被删除；
2. **`idx_chunks_embedding`（1024 维 HNSW 向量索引）**：紧接着第五步会对全部 30 万行 `dialogue_chunks` 执行 `search_text` 回填 `UPDATE`。由于刚恢复的堆页填充率接近 100% 无法走 HOT 更新，如果此时先建好 HNSW，30 万次 `UPDATE` 会全部触发 HNSW 实时向量重插，导致耗时暴涨且索引膨胀近 2 倍。延后到回填 + `VACUUM ANALYZE` 之后单次并行重建最省时、图质量最好。

### 1. 生成恢复清单并过滤旧 `trgm` 与 HNSW 索引

```bash
docker compose exec -e BACKUP_NAME="${BACKUP_NAME:?请先设置 BACKUP_NAME，例如 export BACKUP_NAME=memoflow_pg16_xxxx.dump}" postgres sh -c '
  pg_restore -l "/backups/${BACKUP_NAME}" > /tmp/restore.list
  sed -i.bak -E \
    "/INDEX.*(idx_messages_text_trgm|idx_chunks_chat_raw_trgm|idx_chunks_raw_trgm|idx_chunks_embedding)/ s/^/;/" \
    /tmp/restore.list
  echo "=== 已跳过/延后的索引条目 ==="
  grep -E "^;.*INDEX" /tmp/restore.list || true
'
```

### 2. 并行恢复数据与其余索引（按上表设置 `-j 2` 或 `-j 4`）

```bash
docker compose exec -e BACKUP_NAME="${BACKUP_NAME:?请先设置 BACKUP_NAME}" postgres sh -c '
  pg_restore \
    -U "$POSTGRES_USER" \
    -d "$POSTGRES_DB" \
    -L /tmp/restore.list \
    --no-owner \
    --no-privileges \
    -j 4 \
    --verbose \
    "/backups/${BACKUP_NAME}"
'
```

> [!NOTE]
> - 恢复过程中如果出现 `pg_trgm` 扩展相关的 `already exists` 或 `comment on extension` 轻微提示属于正常现象；若出现表数据或主外键报错，请先排查日志不要直接继续。
> - `idx_chunks_embedding` 将在第五步完成 `search_text` 回填后一次性并行重建。

恢复完成后清理容器内临时清单：

```bash
docker compose exec postgres rm -f /tmp/restore.list /tmp/restore.list.bak
```

---

## 五、执行 Alembic `0019` 迁移、回填 `search_text` 与全库 `ANALYZE`

### 1. 重新构建 `app` 镜像（包含本地 `jieba` 分词器、新检索代码与 `0019` 迁移脚本）

```bash
docker compose build app
```

### 2. 单独执行数据库迁移（绕过 `entrypoint.sh`，避免执行两次迁移）

```bash
docker compose run --rm --no-deps --entrypoint alembic app upgrade head
```

这一步会启用 `pg_textsearch`、`pg_bigm` 扩展，给 `dialogue_chunks` 新增 `search_text` 列，并构建：
- `idx_chunks_search_bm25`：`dialogue_chunks(search_text)` 的 BM25 索引（PG 原生 `text_config = 'simple'`）；
- `idx_messages_chat_text_bigm`：`messages(chat_id, lower(text) gin_bigm_ops)` 复合 GIN 索引。

### 3. 回填存量 `dialogue_chunks.search_text` 并单次并行重建 BM25 索引

`0019` 刚新增的 `search_text` 列对存量数据默认为空串，必须执行回填脚本清洗 `[message_id: ...]` / `[reply_to: ...]` / 时间戳并用本地 `jieba` 切词写入。传入 `--rebuild-index --workers 4` 会先临时删掉空 BM25 索引、多进程并行切词批量回填并 `VACUUM ANALYZE` 后再单次并行重建 BM25 索引（30 万行分块单进程约 15~25 分钟，4 核 `--workers 4` 约 5~8 分钟；如中途意外中断，直接重新执行同一命令即可续传并自动补建索引）：

```bash
docker compose run --rm --no-deps --entrypoint python app \
  scripts/backfill_chunk_search_text.py --rebuild-index --workers 4
```

### 4. 单次并行重建 HNSW 向量索引（避免回填期间的索引膨胀）

在所有 `dialogue_chunks` 更新与 `VACUUM ANALYZE` 完成后，再一次性构建 HNSW 索引：

```bash
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
CREATE INDEX IF NOT EXISTS idx_chunks_embedding
ON dialogue_chunks USING hnsw (embedding vector_cosine_ops)
WITH (m = 16, ef_construction = 64);
SQL
```

### 5. 全库收集统计信息（重要！）

逻辑恢复不会迁移 `pg_statistic`，务必对**全库所有表**并行执行 `ANALYZE`，确保规划器掌握完整统计信息：

```bash
docker compose exec postgres sh -c 'vacuumdb -U "$POSTGRES_USER" -d "$POSTGRES_DB" --analyze-only -j 4 --verbose'
```

---

## 六、验收测试（务必全部核对）

### 1. 行数对账

```bash
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT 'chats' AS tbl, count(*) FROM chats
UNION ALL SELECT 'users', count(*) FROM users
UNION ALL SELECT 'messages', count(*) FROM messages
UNION ALL SELECT 'dialogue_chunks', count(*) FROM dialogue_chunks
ORDER BY tbl;
SQL
```

确认各项数量与迁移前 100% 一致。

### 2. 校验扩展、回填完成度与新索引状态

```bash
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT extname, extversion
FROM pg_extension
WHERE extname IN ('vector', 'btree_gin', 'pg_textsearch', 'pg_bigm')
ORDER BY extname;

SELECT
  count(*) AS total_chunks,
  count(*) FILTER (WHERE search_text <> '') AS tokenized_chunks
FROM dialogue_chunks;

SELECT tablename, indexname, pg_size_pretty(pg_relation_size(indexname::regclass)) AS idx_size
FROM pg_indexes
WHERE indexname IN ('idx_chunks_search_bm25', 'idx_messages_chat_text_bigm', 'idx_chunks_embedding')
ORDER BY tablename, indexname;
SQL
```

### 3. 真实业务 SQL 执行计划验证（替换为你自己的 `chat_id`）

```bash
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
-- 1) dialogue_chunks 2 字中文 BM25 检索（预期：Index Scan using idx_chunks_search_bm25）
EXPLAIN (ANALYZE, BUFFERS)
SELECT id, (search_text <@> to_bm25query('预算', 'idx_chunks_search_bm25')) AS bm25_score
FROM dialogue_chunks
WHERE chat_id = -1002196733493
  AND end_time >= '2026-01-01 00:00:00+08'
  AND start_time <= '2026-12-31 23:59:59+08'
ORDER BY search_text <@> to_bm25query('预算', 'idx_chunks_search_bm25')
LIMIT 15;

-- 2) messages 2 字中文 pg_bigm 检索（预期：Bitmap Index Scan on idx_messages_chat_text_bigm）
EXPLAIN (ANALYZE, BUFFERS)
SELECT id, text
FROM messages
WHERE chat_id = -1002196733493
  AND lower(text) LIKE '%预算%'
LIMIT 15;
SQL
```

### 4. 启动 `app` 并观察运行日志

```bash
docker compose up -d app
docker compose logs -f --tail=100 app
```

在群里发几条检索问题，确认日志中出现 `🔍 [HybridSearch Stage-1] ... PgVector: ... BM25: ...` 且耗时与召回质量正常。

---

## 七、回滚方案 & 事后清理

### 紧急回滚到 PG 16（1 分钟恢复）

如果迁移或验收期间发现任何异常，按以下 3 步完整切回旧版（避免残留 PG 18 的 `command:`、`build:` 或新版 `app` 镜像）：

```bash
# 1. 停止并移除 PG 18 容器与新版 app
docker compose stop app postgres
docker compose rm -f postgres app

# 2. 切回迁移前代码并还原旧 docker-compose.yml（恢复 image: pgvector/pgvector:pg16、
#    移除 build: 与 shared_preload_libraries=pg_textsearch、挂回 memoflow_postgres_data:/var/lib/postgresql/data）
git checkout "$(cat ./backups/pre_pg18_commit.txt)"
cp ./backups/docker-compose.pg16.bak.yml docker-compose.yml

# 3. 重建旧版 app 并拉起 PG 16 与 app
docker compose up -d --build postgres app
```

### 稳定运行数天后再清理旧资源

确认 PG 18 生产运行稳定（建议观察 3~7 天）后：
1. 在 `docker-compose.yml` 中移除临时挂载 `- ./backups:/backups:ro`，并将 `postgres` 的 `shm_size` / `command:` 恢复为日常配置（如 `shm_size: 512m`，若删除 `command:` 会自动沿用 Dockerfile 默认的 `shared_preload_libraries=pg_textsearch`），执行 `docker compose up -d postgres`；
2. 手动清理旧 PG 16 卷与本地备份文件：
   ```bash
   docker volume ls | grep memoflow_postgres
   # 确认无误后手动执行：
   # docker volume rm memoflow_postgres_data
   # rm -f ./backups/memoflow_pg16_*.dump ./backups/docker-compose.pg16.bak.yml ./backups/pre_pg18_commit.txt
   ```
