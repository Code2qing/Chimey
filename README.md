# Memoflow (忆流) - Telegram AI 群聊记忆智能体系统

> **中文代号**：忆流  
> **目标平台**：Telegram Group / Supergroup

Memoflow (忆流) 是一套具备**精准时空感知**、**结构化动作统计**、**分级长程记忆**与**多模态元数据留存**的 Telegram 群聊智能体系统。群成员可通过 `@机器人` 或 **直接回复机器人的消息** 进行深度自然对话与群聊历史事实检索。

---

## 🌟 核心特性与确定性工程解法

| 群聊痛点 | 传统 RAG 的致命缺陷 | Memoflow 的确定性工程解法 |
| :--- | :--- | :--- |
| **时间范围模糊** | 问“昨天张三说了什么”，纯向量检索无法按自然日精准截断 | **Agent Tool Calling + 绝对时空注入**：系统动态注入当前基准时间与时区，LLM 自动换算 ISO-8601 绝对时间戳并调用 `search_chat_history` 工具。 |
| **动作统计频次失真** | 问“今天大家吃了几次饭”，向量检索因语义碎片产生严重幻觉 | **SQL 聚合过滤 + 样本上下文 LLM 二次校验**：SQL 先行聚合频次与抽样，LLM 结合常识辨析“口头提及（好饿想吃饭）”与“实际动作（正在吃拉面）”。 |
| **碎片化与高 Token 浪费** | 群聊“哈哈”、“+1”交错，单条逐个 Embedding 极度浪费且后台 LLM 摘要开销巨大 | **纯规则分块 + 单次整块 Embedding**：后台 `ChunkerWorker` 双触发（静默 5 分钟且 $\ge 8$ 条，或满 25 条）规则打包，**彻底移除后台 LLM 摘要接口，零闲置 Token 浪费**。 |
| **远期回复盖楼断层** | 回复数天前的消息时，普通截取最近消息会丢失上下文 | **递归 Reply 树（PostgreSQL CTE）**：利用递归公用表表达式单次 SQL 向上回溯最多 5 层引用树，完整还原讨论因果。 |
| **多模态富媒体断层** | 图片、文档、语音、贴纸与转发内容在历史检索中丢失 | **全模态元数据归一化**：提取 `file_id`、文件名、语音时长、贴纸表情与转发源写入 JSONB 元数据与占位符。 |
| **其他 Bot 消息盲区** | 官方 Bot API 底层禁止机器人接收其他机器人的发言 | **可选 Telethon Userbot 旁路监听**：支持 MTProto 用户账号旁路监听，群管理员可通过 `/set_source userbot` 实时无缝切换消息抓取来源。 |
| **群员频繁更改昵称/账号** | 改名或更换 @handle 后历史发言全断，搜索不到且统计被割裂 | **不可变 `user_id` 实体消歧 + 历史别名池**：自动追踪维护 `users` 历史别名库；`dialogue_chunks` 固化不可变 `participant_user_ids` 配合 GIN 索引硬过滤，Prompt 注入实体映射，100% 穿透改名并消灭归因混淆。 |
| **多时区时间不对齐** | LLM 漏传时区偏移导致 SQL 偏移 8 小时，或把 UTC 时间当本地时间导致作息颠倒 | **强制时区防呆守护 (Timezone Guard)**：解析参数时强制绑定群时区并转 UTC 检索；所有向 LLM 吐出和写入分块的时间戳均转为群本地时区（如 `Asia/Shanghai`），100% 对齐群员现实体验。 |

---

## 🏗 双轨执行架构

```
                          ┌────────────────────────┐
                          │   Telegram 群聊消息    │
                          └───────────┬────────────┘
                                      │
              ┌───────────────────────┴───────────────────────┐
              ▼ (默认 Bot API)                                ▼ (可选 MTProto 用户号)
   [ aiogram 3.x 接入层 ]                            [ Telethon Userbot 监听器 ]
              │                                               │ (可捕获其他 Bot 消息)
              │                                               │
   [ IngestionMiddleware (来源=bot时采纳) ]          [ UserbotListener (来源=userbot时采纳) ]
              │                                               │
              └───────────────────────┬───────────────────────┘
                                      │ (按群路由防重：每群二选一)
                                      ▼ (xadd: 纯追加写入 <1ms)
                     [ Redis Stream: tg:stream:messages ]
                                      │
                                      ▼ (XREADGROUP 批量拉取 50~100条)
                     [ IngestionWorker (独立常驻进程) ]
                                      │
                                      ▼ (批量 INSERT ON CONFLICT)
                     [ PostgreSQL 16+ (messages 表) ]
                                      │
         ┌────────────────────────────┴────────────────────────────┐
         ▼ (数据查询支撑)                                          ▲ (定时扫描未切片消息 chunked=False)
[ ReAct Agent 调度核心 ] ◄─── (艾特/回复触发问答)           [ ChunkerWorker (独立常驻进程) ]
         │                                                         │ (纯规则格式化 raw_content + 单次 Embedding)
         ├─ 1. 时空注入 (系统时间/时区/群信息)                      │ (无 LLM 摘要调用，零后台闲置 Token 浪费！)
         ├─ 2. 工作记忆 (最近15条 + Reply链回溯)                    ▼
         ├─ 3. Bounded ReAct 循环 (多跳工具调用)          [ PostgreSQL (dialogue_chunks 表) ]
         │     ├── 结构化时空/发言人/统计 SQL 查询                 ▲ (无 summary 字段，纯分块文本 + 向量)
         │     └── 长程分块两阶段检索 + Rerank ────────────────────┘
         └─ 4. aiogram 回复 Markdown 文本到群聊
```

---

## 🛠 技术选型

- **语言与包管理器**：Python 3.12+、`uv`
- **Telegram Bot 框架**：`aiogram 3.17+`
- **数据库与向量存储**：PostgreSQL 16+（安装 `pgvector` 与 `pg_trgm` 扩展）
- **高速持久化缓冲**：Redis 7.2+（推荐开启 AOF 持久化）
- **ORM 与迁移**：SQLAlchemy 2.0 (AsyncIO) + `asyncpg` + Alembic
- **模型推理与编排**：`LiteLLM`（全面遵循标准 OpenAI 兼容协议，支持切换 DeepSeek / Qwen / GPT / SiliconFlow 等）
- **旁路监听（可选）**：`Telethon 1.38+`

---

## 📂 项目目录结构

```text
memoflow/
├── pyproject.toml                 # uv 项目元数据与依赖锁定清单
├── README.md                      # 部署说明、环境配置与启动指南
├── docs/
│   └── specs/
│       └── system-spec-zh.md      # 系统详细设计规范 (锁定版)
├── alembic/                       # Alembic 数据库迁移
│   ├── env.py                     # 异步 SQLAlchemy 迁移配置
│   ├── script.py.mako             # 迁移脚本模板
│   └── versions/                  # 版本变更脚本
├── src/
│   ├── __init__.py
│   ├── config.py                  # pydantic-settings 强类型环境配置
│   ├── main.py                    # 主程序入口 (初始化持久层、Workers、Dispatcher)
│   │
│   ├── bot/                       # Telegram 接入层
│   │   ├── dispatcher.py          # aiogram Dispatcher 构建、路由与中间件装配
│   │   ├── filters/               # 触发过滤器 (@机器人 / 回复机器人 / 私聊)
│   │   ├── handlers/              # 业务路由 (chat.py, admin.py)
│   │   ├── middlewares/           # 中间件 (db.py, ingestion.py)
│   │   └── utils/                 # 工具库 (normalizer.py, sender.py, throttler.py)
│   │
│   ├── db/                        # 数据持久层
│   │   ├── models.py              # SQLAlchemy 2.0 声明式 ORM (User, Chat, Message, DialogueChunk)
│   │   ├── session.py             # async_engine 与 sessionmaker
│   │   ├── redis.py               # Redis 异步连接池 (aioredis)
│   │   └── repositories/          # 数据访问仓储层 (CRUD / DAL)
│   │       ├── base.py            # 通用泛型 BaseRepository
│   │       ├── user.py            # UserRepository (全局用户档案与历史别名池，实体消歧)
│   │       ├── chat.py            # ChatRepository (群组配置、时区/人设/源切换、群统计)
│   │       ├── message.py         # MessageRepository (批量落库、Reply 链 CTE 回溯、时间检索、频次统计)
│   │       └── chunk.py           # DialogueChunkRepository (分块持久化、向量+全文两阶段召回)
│   │
│   ├── services/                  # 核心业务领域服务
│   │   ├── agent.py               # Bounded ReAct 智能体调度核心 (LiteLLM 多轮受控循环)
│   │   ├── tools.py               # LiteLLM 工具 Schema 声明与安全沙箱执行函数
│   │   ├── memory.py              # 实时工作记忆装配 (短期流水 + 递归回溯 Reply 树)
│   │   ├── embedding.py           # 标准 OpenAI 兼容 Embedding 服务 (自动分批与退避重试)
│   │   └── search.py              # 两阶段混合检索与 Rerank 熔断降级服务
│   │
│   ├── userbot/                   # 可选 Telethon 旁路监听层 (MTProto)
│   │   └── listener.py            # Telethon 全量监听与按群排他路由推送
│   │
│   ├── utils/                     # 共享通用工具
│   │   └── timezone.py            # 时区安全解析 (Timezone Guard) 与本地化格式化
│   │
│   └── workers/                   # 独立后台守护进程
│       ├── ingestion_worker.py    # Redis Stream 批量落库 Worker (XREADGROUP -> PostgreSQL)
│       └── chunker_worker.py      # 纯规则会话分块与整块单次向量化 Worker
└── tests/                         # 自动化测试套件
```

---

## 🚀 快速开始与部署

### 1. 环境准备

确保已安装 `uv` 与 Python 3.12+：
```bash
# 克隆仓库
git clone https://github.com/your-org/MemoFlow.git
cd MemoFlow

# 安装依赖
uv sync
```

### 2. 配置环境变量

复制配置文件并按需修改：
```bash
cp .env.example .env
```

主要参数说明：
```dotenv
# Telegram Bot Token (向 @BotFather 申请)
TELEGRAM_BOT_TOKEN=1234567890:ABCdefGHIjklMNOpqrSTUvwxYZ

# PostgreSQL 连接 (确保已安装 pgvector 和 pg_trgm 扩展)
POSTGRES_USER=postgres
POSTGRES_PASSWORD=postgres
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=memoflow

# Redis 连接
REDIS_HOST=localhost
REDIS_PORT=6379

# LLM 推理模型 (标准 OpenAI 协议，如 DeepSeek)
LLM_MODEL=openai/deepseek-chat
LLM_API_BASE=https://api.deepseek.com/v1
LLM_API_KEY=sk-your-deepseek-api-key

# Embedding 向量模型 (默认 Qwen3-Embedding 1024 维)
EMBEDDING_MODEL=openai/Qwen/Qwen3-Embedding-0.6B
EMBEDDING_API_BASE=https://api.siliconflow.cn/v1
EMBEDDING_API_KEY=sk-your-siliconflow-api-key
EMBEDDING_DIMENSIONS=1024
# 检索端 Query 指令 (Qwen3-Embedding 推荐添加以避免 1%~5% 召回损失；换用无 Instruct 模型如 text-embedding-3-small 可留空)
EMBEDDING_QUERY_INSTRUCTION="Instruct: 给定用户查询，检索出与之最相关的历史群聊记录或对话分块。\nQuery: "

# Rerank 精排模型 (支持标准 Cohere/硅基流动 协议与 Cloudflare Workers AI 协议)
# 选项 A: 硅基流动 / 本地 TEI / Cohere
RERANK_MODEL=siliconflow/BAAI/bge-reranker-v2-m3
RERANK_API_BASE=https://api.siliconflow.cn/v1
RERANK_API_KEY=sk-your-siliconflow-api-key
# 选项 B: Cloudflare Workers AI (系统自动识别适配)
# RERANK_MODEL=@cf/baai/bge-reranker-base
# RERANK_API_BASE=https://api.cloudflare.com/client/v4/accounts/<YOUR_ACCOUNT_ID>/ai/run
# RERANK_API_KEY=your-cloudflare-auth-token
```

### 3. Telegram 机器人前置设置 (非常重要)

1. **关闭 Telegram Privacy Mode (必须)**：
   - 打开 Telegram 找到 `@BotFather`；
   - 发送 `/setprivacy` ➔ 选择你的 Bot ➔ 点击 **`Disable`**；
   - **原因**：若开启隐私模式，机器人将无法接收群内普通群员的日常闲聊，导致历史事实无法入库。
2. **群组管理员权限**：
   - 将 Bot 加入群组，并赋予管理员身份（或确保拥有读取所有消息的权限）。

### 4. 数据库迁移

运行 Alembic 初始化表结构与索引（包含 HNSW 向量索引与 GIN trgm 文本索引）：
```bash
uv run alembic upgrade head
```

### 5. 启动系统

启动 Memoflow 主进程（自动管理 Bot Polling、IngestionWorker 与 ChunkerWorker）：
```bash
uv run python -m src.main
```

---

## 💬 群聊交互与管理指令

### 交互触发
- **群聊提问**：
  - `@机器人 昨天张三讨论了什么技术方案？`
  - 直接回复机器人的历史消息进行连续追问。
- **私聊提问**：
  - 发送任意消息即可开始多轮问答。

### 管理指令
- `/start` - 查看机器人欢迎介绍与快速指南；
- `/stats` - 查看本群记忆统计（记录消息数、长期分块数、导入来源与时区）；
- `/timezone <时区名称>` - 修改本群现实时区（如 `/timezone Asia/Shanghai`、`/timezone America/New_York`）；
- `/set_prompt <人设提示词>` - 为当前群组配置专属智能体人设（留空则恢复默认）；
- `/set_source <bot|userbot>` - 切换群消息导入通道（`bot` 为默认通道，`userbot` 启用 Telethon 旁路捕获其他 Bot 消息）。

---

## 🧪 自动化测试与代码质量

运行全量测试套件：
```bash
uv run pytest
```

运行代码风格与规范检查：
```bash
uv run ruff check .
```

---

## 📄 License

GNU Affero General Public License v3.0 (AGPL-3.0)
