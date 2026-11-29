# Memoflow (忆流) - Telegram AI 群聊记忆与主动协同智能体系统

> **中文代号**：忆流  
> **目标平台**：Telegram Group / Supergroup

Memoflow (忆流) 是一套具备**精准时空感知**、**结构化动作统计**、**分级长程记忆**、**全模态视觉理解**与**双轨主动协同**的 Telegram 群聊智能体系统。群成员可通过 `@机器人`、`/ask`、**直接回复机器人的消息**或**发送/引用图片**进行深度自然对话与群聊历史事实检索；超级管理员可通过全图形化的 Telegram 内联面板完成群组授权、细粒度流控、主动讨论参数与群级专属 LLM 模型的全流程配置。

---

## 🌟 核心特性与确定性工程解法

| 群聊痛点 | 传统 RAG 的致命缺陷 | Memoflow 的确定性工程解法 |
| :--- | :--- | :--- |
| **时间范围模糊** | 问“昨天张三说了什么”，纯向量检索无法按自然日精准截断 | **Agent Tool Calling + 绝对时空注入**：系统动态注入当前基准时间与时区，LLM 自动换算 ISO-8601 绝对时间戳并调用 `search_chat_history` 工具。 |
| **动作统计频次失真** | 问“今天大家吃了几次饭”，向量检索因语义碎片产生严重幻觉 | **SQL 聚合过滤 + 样本上下文 LLM 二次校验**：SQL 先行聚合频次与抽样，LLM 结合常识辨析“口头提及（好饿想吃饭）”与“实际动作（正在吃拉面）”。 |
| **碎片化与高 Token 浪费** | 群聊“哈哈”、“+1”交错，单条逐个 Embedding 极度浪费且后台 LLM 摘要开销巨大 | **纯规则分块 + 单次整块 Embedding**：后台 `ChunkerWorker` 双触发（静默 5 分钟且 $\ge 8$ 条，或满 25 条）规则打包，**彻底移除后台 LLM 摘要接口，零后台闲置 Token 浪费**。 |
| **远期回复盖楼断层** | 回复数天前的消息时，普通截取最近消息会丢失上下文 | **递归 Reply 树（PostgreSQL CTE）**：利用递归公用表表达式单次 SQL 向上回溯最多 5 层引用树，完整还原讨论因果。 |
| **多模态富媒体断层** | 图片、文档、语音在历史检索中丢失；发图提问无法识别 | **全模态元数据归一化 + 多模态看图理解**：富媒体信息归一化记录；支持 **Direct 直连**（原生多模态模型）与 **Adapter 双模型转写**两类视觉模式，图片长边智能缩放与超时熔断防爆。 |
| **群聊冷场与生硬插话** | 机器人要么完全被动等待呼叫，要么频繁无意义刷屏引起反感 | **双轨 AI 主动搭话系统 (Proactive Engagement)**：由 `ProactiveStreamEvaluator` 从入库热路径异步解耦执行 Stage 0+1 评估，支持**实用求助合并正则 + 可选 TypeSafe Jev `/v1/systemone` 语义兜底（可接入官方 Jev、自建 [`sidecars/vega`](sidecars/vega/README.md) 或任意兼容服务）+ 热度突增雷达**，经延迟防抢答复检与强打分模型裁决后接入；主动发言会在 `messages.media_meta` 持久化溯源标记，配合**免打扰时段**与**负反馈自适应静默惩罚**。 |
| **外部时效知识盲区** | 历史记录未涵盖的新闻时事、技术文档与外部事实无法回答 | **网络搜索工具集成 (Web Search)**：Agent 内置 `web_search` 工具能力，支持 **Tavily** 高质量搜索与 **DuckDuckGo** 免费搜索自适应降级，并在 Prompt 沙箱内安全整合外部检索结果。 |
| **历史记忆无法直达定位** | 检索回答了历史事实，但群员无法快速定位到原始消息现场 | **Telegram 原生消息深链 (Deep Link)**：全程保留并追踪不可变 `message_id`，回答中生成的 `(msg:ID)` 占位符自动解析为 Telegram 原生可点击的公有/私有超级群跳转链接。 |
| **群员频繁更改昵称/账号** | 改名或更换 @handle 后历史发言全断，搜索不到且统计被割裂 | **不可变 `user_id` 实体消歧 + 历史别名池**：自动追踪维护 `users` 历史别名库；`dialogue_chunks` 固化不可变 `participant_user_ids` 配合 GIN 索引硬过滤，Prompt 注入实体映射，100% 穿透改名并消灭归因混淆。 |
| **多时区时间不对齐** | LLM 漏传时区偏移导致 SQL 偏移 8 小时，或把 UTC 时间当本地时间导致作息颠倒 | **强制时区防呆守护 (Timezone Guard)**：解析参数时强制绑定群时区并转 UTC 检索；所有向 LLM 吐出和写入分块的时间戳均转为群本地时区（如 `Asia/Shanghai`），100% 对齐群员现实体验。 |
| **并发拥堵与刷屏滥用** | 多个群员并发提问或刷屏导致 API 配额迅速耗尽与服务崩溃 | **多级流控守卫与互斥锁 (Flow Control)**：群级并发信号量 + 24h 额度限制（填 0 禁用群问答）；单用户滑动窗口频控 + In-flight 互斥锁防御连击；空提问短路机制 0 消耗直接返回用法指引。 |
| **多群异构需求与密钥安全** | 不同群需要不同人设、专属模型甚至不同供应商的 API Key | **按群独立 LLM 配置与对称强加密**：超级管理员可在私聊面板为每个群单独定制主模型、视觉模型与打分模型；API Key 采用 **Fernet (AES-128-CBC + HMAC)** 强加密落库，私聊发送后自动焚毁。 |
| **单 Bot 限流与多 Bot 互踩** | 单个 Bot 易撞官方 30 msgs/s 限制；同群多 Bot 竞争导致刷屏与重复入库 | **多 Bot 统一纳管与顶层原子竞选 (Multi-Bot Management)**：支持静态多 Token 与控制台热挂载；群组首条消息由顶层中间件通过 Redis `SETNX` 在首毫秒决出主负责 Bot 并强一致写透 DB；仅主负责 Bot 享有推流与主动搭话权限，从源头消灭重复流与竞争冲突。 |
| **其他 Bot 消息盲区** | 官方 Bot API 底层禁止机器人接收其他机器人的发言 | **可选 Telethon Userbot 旁路监听**：支持 MTProto 用户账号旁路监听，群管理员可通过管理面板实时无缝切换消息抓取来源。 |

---

## 🏗 系统架构设计

```text
                           ┌────────────────────────┐
                           │   Telegram 群聊消息    │
                           └───────────┬────────────┘
                                       │
               ┌───────────────────────┴───────────────────────┐
               ▼ (默认 Bot API)                                ▼ (可选 MTProto 用户号)
    [ aiogram 3.x 接入层 ]                            [ Telethon Userbot 监听器 ]
               │                                               │ (可捕获其他 Bot 消息)
    [ IngestionMiddleware (来源=bot时采纳) ]          [ UserbotListener (来源=userbot时采纳) ]
               │                                               │
               └───────────────────────┬───────────────────────┘
                                       │ (按群路由防重：每群二选一)
                                       ▼ (xadd: 纯追加写入 <1ms，保留最近3天)
                      [ Redis Stream: tg:stream:messages ]
                                       │
                                       ▼ (XREADGROUP 批量拉取 + 启动/定时 Pending 自动补偿)
                      [ IngestionWorker (独立常驻进程) ]
                                       │
                                       ▼ (批量 INSERT ON CONFLICT)
                      [ PostgreSQL 16+ (messages 表) ]
                                       │
         ┌──────────────────────────────┼──────────────────────────────┐
         ▼                              ▼                              ▼
  [ ReAct 问答调度核心 ]       [ ProactiveWorker 进程 ]     [ ChunkerWorker 进程 ]
  (艾特/指令/回复触发问答)      (Stream 雷达 + 延迟决策)     (纯规则切片 + 单次 Embedding)
         │                              │                              │
         ├─ 1. 空消息短路 (0 Token)     ├─ Stage 0+1: 独立消费 Stream  ▼
         ├─ 2. 流控守卫 & 互斥锁        │     ├── 群配置快照 Redis 缓存 [ dialogue_chunks 表 ]
         ├─ 3. 时空/群配置/人设注入     │     ├── 合并正则 + 热度雷达  (无摘要，纯文本分块+向量)
         ├─ 4. 多模态视觉适配 (Direct/  │     └── 可选 Jev /v1/systemone 语义兜底  ▲
         │     Adapter 模式)            ├─ Stage 2: 延迟防抢答 & 门禁复检           │
         ├─ 5. 工作记忆 + Reply 树回溯  ├─ Stage 3: 轻量模型意图裁决 & 溯源         │
         ├─ 6. Bounded ReAct 循环       └─ Stage 4: 生成回复 & media_meta 打标 ─────┘
         │     ├── 结构化时空 SQL 检索                 │
         │     ├── 两阶段混合检索 + Rerank ◄───────────┘
         │     └── Web Search 外部联网检索
         ├─ 7. 消息深链解析 (msg:ID -> t.me/...)
         └─ 8. markdown-it-py 转 Telegram HTML 排版发送
```

---

## 🛠 技术选型

- **语言与包管理器**：Python 3.12+、`uv`
- **Telegram Bot 框架**：`aiogram 3.17+`
- **数据库与向量存储**：PostgreSQL 16+（安装 `pgvector` 与 `pg_trgm` 扩展）
- **高速持久化缓冲与流控**：Redis 7.2+（启用 AOF 持久化与 Stream）
- **ORM 与数据库迁移**：SQLAlchemy 2.0 (AsyncIO) + `asyncpg` + Alembic
- **模型推理与编排**：`LiteLLM`（兼容 OpenAI 规范，支持 DeepSeek、Qwen、OpenAI、SiliconFlow 等）
- **安全与加密**：`cryptography`（基于 Fernet/AES 对称强加密保护群专属 API Key）
- **富文本渲染引擎**：`markdown-it-py`（Telegram 规范 HTML 转换与长消息自适应切分）
- **图像处理**：`Pillow`（自动尺寸自适应缩放与 JPEG 质量压缩）
- **外部联网搜索**：`tavily-python`（高准确率专业搜索）与 `ddgs`（轻量免 Key 兜底搜索）
- **旁路全量监听（可选）**：`Telethon 1.38+` (MTProto)

---

## 📂 项目目录结构

```text
memoflow/
├── pyproject.toml                 # uv 项目依赖与配置清单
├── README.md                      # 项目综合指南与部署说明
├── Dockerfile                     # 生产容器镜像构建文件
├── docker-compose.example.yml     # Docker Compose 快速编排模板
├── .env.example                   # 环境变量模板与配置说明
├── alembic.ini                    # Alembic 迁移配置文件
├── alembic/                       # 数据库异步迁移脚本
│   ├── env.py                     # 异步 SQLAlchemy 迁移入口
│   └── versions/                  # 版本变更脚本
├── docker/
│   └── entrypoint.sh              # 容器入口脚本 (自动迁移、控制台日志分流与优雅退出)
├── docs/
│   └── specs/                     # 系统核心技术规格与演进规范
│       ├── 2026-09-19-initial-system-design-spec.md
│       ├── 2026-09-23-message-id-anchor-spec.md
│       ├── 2026-09-23-proactive-chat-engagement-spec.md
│       ├── 2026-10-08-multimodal-vision-phase-1-spec.md
│       └── 2026-11-11-multi-bot-management-spec.md
├── scripts/                       # 运维与数据维护工具
│   ├── import_history_json.py     # Telegram 导出的 JSON 聊天记录全量落库/切片工具 (支持断点续传)
│   ├── refresh_chunks_raw_content.py # 存量会话分块格式轻量就地刷新脚本 (免重跑 Embedding)
│   ├── build_vega_stage1_dataset.py # Vega Stage 1 (sidecars/vega) 离线抽样、教师标注与分层时序切分入口
│   └── vega_dataset_*.py          # 分时间片抽样、过滤分桶与切分辅助模块
├── sidecars/vega/                 # 可选的本地自建 /v1/systemone Sidecar 实现之一（基于 vegaml, Python 3.12）
│   ├── server.py                  # FastAPI /v1/systemone 推理服务与审计日志
│   ├── fit.py                     # vegaml.fit_policy 策略拟合、校准与离线评估
│   ├── protocol.py                # TypeSafe Jev 协议适配与底座校验
│   ├── pyproject.toml             # Sidecar 独立依赖声明（不锁单一后端，按 TORCH_BACKEND 动态解析）
│   ├── .python-version            # 锁定 Python 3.12
│   ├── Dockerfile / .dockerignore # 独立容器镜像构建配置
│   └── README.md                  # Vega Sidecar 部署、调优与响应字段说明
├── src/
│   ├── __init__.py
│   ├── config.py                  # pydantic-settings 强类型环境配置与校验
│   ├── main.py                    # 主程序入口 (BotManager 多实例加载、Worker 守护与 Dispatcher 多 Bot 轮询)
│   │
│   ├── bot/                       # Telegram 交互接入层
│   │   ├── manager.py             # BotManager 多 Bot 账号生命周期、动态热挂载与身份缓存
│   │   ├── commands.py            # Telegram 快捷命令菜单动态注册 (/ask, /start 等)
│   │   ├── dispatcher.py          # aiogram Dispatcher 构建与路由装配
│   │   ├── states.py              # FSM 状态机 (代理对话、参数输入、Bot Token 录入)
│   │   ├── filters/               # 消息过滤器
│   │   │   ├── admin.py           # 超管权限过滤 (SuperAdminFilter)
│   │   │   └── invocation.py      # 唤醒过滤 (@机器人 / 回复 / /ask / 负责 Bot 路由决策)
│   │   ├── handlers/              # 业务路由
│   │   │   ├── chat.py            # 核心问答处理、空消息短路、负反馈检测与视觉派发
│   │   │   └── admin/             # 超级管理员内联控制台模块
│   │   │       ├── entry.py       # 命令入口 (/start, /activate, /chat, /cancel, /exit)
│   │   │       ├── panel.py       # 面板导航与页面路由
│   │   │       ├── bots.py        # 多 Bot 资产管理、动态热挂载与群组归属切换
│   │   │       ├── keyboards.py   # 内联键盘构建与视图渲染
│   │   │       ├── flowctl.py     # 问答流控配置回调处理
│   │   │       ├── llmconfig.py   # 按群专属 LLM/视觉/打分模型配置与验证
│   │   │       ├── proactive.py   # 主动搭话参数配置与负反馈重置
│   │   │       ├── prompt.py      # 群专属人设配置
│   │   │       ├── proxy.py       # 私聊代理群组问答对话
│   │   │       ├── stats.py       # 记忆与主动讨论统计面板
│   │   │       ├── timezone.py    # 群时区设置
│   │   │       └── consts.py      # 面板常量与字段定义
│   │   ├── middlewares/           # 中间件
│   │   │   ├── db.py              # 异步数据库 Session 注入中间件
│   │   │   ├── ingestion.py       # 消息快轨追加中间件 (写入 Redis Stream)
│   │   │   └── logging.py         # Update 上下文追踪日志中间件
│   │   └── utils/                 # Bot 业务辅助工具
│   │       ├── chat_status.py     # 群激活状态、负责 Bot 顶层原子选举与主动搭话配置
│   │       ├── media.py           # 图片提取、下载与长边缩放
│   │       ├── normalizer.py      # Telegram Update 归一化提取
│   │       ├── sender.py          # 消息链接解析、Markdown/HTML 安全渲染与长文本切分
│   │       └── throttler.py       # 群级并发/日额度、个人频控与 In-flight 互斥锁
│   │
│   ├── db/                        # 数据持久层
│   │   ├── models.py              # SQLAlchemy 声明式模型 (User, Chat, BotAccount, ChatLLMConfig, Message, DialogueChunk)
│   │   ├── session.py             # 异步数据库引擎、会话工厂与连接池释放
│   │   ├── redis.py               # Redis 连接池管理
│   │   └── repositories/          # 数据访问仓储层 (DAL)
│   │       ├── base.py            # 泛型基础仓储
│   │       ├── bot.py             # BotRepository (Bot 资产 CRUD、加密 Token 与状态维护)
│   │       ├── user.py            # UserRepository (实体消歧与历史别名池)
│   │       ├── chat.py            # ChatRepository (群组配置、LLM 配置与统计)
│   │       ├── message.py         # MessageRepository (批量落库、Reply 树 CTE 回溯、游标分页)
│   │       └── chunk.py           # DialogueChunkRepository (分块持久化与向量/全文检索)
│   │
│   ├── services/                  # 核心领域服务
│   │   ├── agent.py               # Bounded ReAct 智能体调度核心
│   │   ├── tools.py               # Tool Schema 声明与安全执行派发
│   │   ├── memory.py              # 工作记忆装配 (短期流水 + 递归回溯 Reply 树)
│   │   ├── embedding.py           # 向量化服务 (自动分批、退避重试与 Instruct 前缀)
│   │   ├── search.py              # 向量 + 全文两阶段检索与 Rerank 精排
│   │   ├── vision.py              # 多模态视觉适配服务 (Direct / Adapter 模式)
│   │   ├── llm_config.py          # 群专属 LLM 配置解析与 Fernet 加解密
│   │   ├── proactive/             # 主动搭话子系统
│   │   │   ├── radar.py           # Stage 1 合并实用正则 + System-One 兜底 + 热度突增雷达
│   │   │   ├── system_one.py      # 异步 /v1/systemone 协议客户端（兼容 TypeSafe Jev、Vega 及任意同类服务）
│   │   │   ├── scorer.py          # Stage 3 轻量模型决策打分器 (实用/幽默意图判定)
│   │   │   └── state.py           # 状态、冷却、待评估防抖与负反馈滑动窗口管理
│   │   └── tools/                 # Agent 工具箱与外部搜索
│   │       ├── schemas.py         # OpenAI Tools Schema 声明
│   │       ├── dispatcher.py      # 工具调用调度与沙箱安全绑定
│   │       ├── history.py         # 历史记录检索、统计与上下文工具执行器
│   │       ├── memory.py          # 长期分块混合检索执行器
│   │       └── web_search/        # 外部联网搜索子系统 (Tavily / DuckDuckGo)
│   │
│   ├── userbot/                   # 可选 Telethon 旁路监听层
│   │   └── listener.py            # MTProto 消息监听与按群路由推送
│   │
│   ├── utils/                     # 共享通用工具
│   │   ├── timezone.py            # 时区安全解析 (Timezone Guard) 与本地化格式化
│   │   ├── timing.py              # 精确耗时格式化
│   │   └── stream.py              # Redis Stream 消息消费辅助
│   │
│   └── workers/                   # 独立后台常驻 Worker
│       ├── ingestion_worker.py    # Redis Stream 批量落库 Worker (带 Pending 补偿机制)
│       ├── chunker_worker.py      # 纯规则会话分块与整块单次向量化 Worker
│       ├── proactive_stream.py    # Stage 0+1 独立 Stream 消费评估器 (proactive_radar_group)
│       ├── proactive_prompts.py   # 主动交互任务解析、资格校验与提示词辅助
│       └── proactive_worker.py    # 并发运行 Stream 初筛与 Stage 2~4 延迟决策 Worker
└── tests/                         # 自动化单元与集成测试套件 (360+ 测试用例)
```

---

## 🚀 快速开始与部署

### 选项 A：使用 Docker Compose 一键部署（推荐）

1. **准备配置文件**：
   ```bash
   cp .env.example .env
   # 参考下节环境变量说明，填入 TELEGRAM_BOT_TOKEN、SUPER_ADMIN_IDS、API Key 及加密密钥
   ```

2. **启动所有服务**：
   ```bash
   docker compose -f docker-compose.example.yml up -d
   ```
   该模板已配置：
   - PostgreSQL 16（预装 pgvector、pg_trgm 扩展，健康检查）；
   - Redis 7.2（启用 AOF 持久化）；
   - Memoflow 核心容器（内置 `tini` 优雅处理停止信号，并在 `docker/entrypoint.sh` 中自动执行数据库迁移，分流保存控制台日志至 `./logs` 目录）。

---

### 选项 B：本地 / 源码直接运行

#### 1. 环境准备

确保已安装 `uv` 与 Python 3.12+，并已安装好 PostgreSQL 16+（安装 `vector` 与 `pg_trgm` 扩展）和 Redis 7.2+：
```bash
# 克隆仓库
git clone https://github.com/your-org/MemoFlow.git
cd MemoFlow

# 安装依赖
uv sync
```

#### 2. 配置环境变量

复制配置文件并按需修改：
```bash
cp .env.example .env
```

主要环境变量说明：
```dotenv
# Telegram Bot Token (向 @BotFather 申请；单 Bot 配置 TELEGRAM_BOT_TOKEN，多 Bot 可配置逗号分隔的 TELEGRAM_BOT_TOKENS)
TELEGRAM_BOT_TOKEN=1234567890:ABCdefGHIjklMNOpqrSTUvwxYZ
# 多 Bot 静态配置 (可选，优先级高于 TELEGRAM_BOT_TOKEN):
# TELEGRAM_BOT_TOKENS=1234567890:token1,9876543210:token2

# 超级管理员 Telegram User ID (必填，多个以逗号分隔；用于访问控制台与激活群组)
SUPER_ADMIN_IDS=12345678,87654321
# 非激活群组被呼叫时提示中展示的管理员联系方式 (可选，如 @admin_username)
INACTIVE_PROMPT_ADMIN_USERNAME=

# PostgreSQL 连接 (确保已安装 pgvector 和 pg_trgm 扩展)
POSTGRES_USER=postgres
POSTGRES_PASSWORD=postgres
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=memoflow

# Redis 连接 (建议开启 AOF 持久化)
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_PASSWORD=
REDIS_STREAM_RETENTION_DAYS=3 # Redis Stream 消息保留天数 (XADD MINID 自动清理)

# LLM Agent 推理配置（供应商、模型、能力标签与积分定价统一在超管私聊控制台【🌐 模型与供应商】中动态配置）
LLM_MAX_ITERATIONS=3

# 模型供应商 API Key 的 Fernet 对称加密密钥 (必填，用于在控制台加密保存供应商 API Key)
# 生成方式：python3 -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
LLM_CONFIG_ENCRYPTION_KEY=your-32-bytes-base64-fernet-key

# Embedding 向量模型 (默认 Qwen3-Embedding 1024 维)
EMBEDDING_MODEL=openai/Qwen/Qwen3-Embedding-0.6B
EMBEDDING_API_BASE=https://api.siliconflow.cn/v1
EMBEDDING_API_KEY=sk-your-siliconflow-api-key
EMBEDDING_DIMENSIONS=1024
# 检索端 Query 指令前缀 (Qwen3-Embedding 推荐添加；无 Instruct 模型如 text-embedding-3-small 可置空)
EMBEDDING_QUERY_INSTRUCTION="Instruct: 给定用户查询，检索出与之最相关的历史群聊记录或对话分块。\nQuery: "

# Rerank 精排模型 (可选，默认按需开启；支持 SiliconFlow / Cohere 及 Cloudflare Workers AI 协议)
RERANK_ENABLED=true
RERANK_MODEL=siliconflow/BAAI/bge-reranker-v2-m3
RERANK_API_BASE=https://api.siliconflow.cn/v1
RERANK_API_KEY=sk-your-siliconflow-api-key

# 多模态视觉图片压缩与超时配置（视觉模型本身在私聊控制台【🌐 模型与供应商】中绑定）
VISION_MAX_DIMENSION=1280
VISION_JPEG_QUALITY=85
VISION_TIMEOUT=30.0

# 外部网络搜索配置 (Web Search，默认关闭)
WEB_SEARCH_ENABLED=false
WEB_SEARCH_PROVIDER=auto # 可选 auto / tavily / duckduckgo
TAVILY_API_KEY=          # 若使用 Tavily 请配置 API Key

# 主动交互 Stage 1 可选语义兜底（标准 TypeSafe Jev /v1/systemone 协议，可接入官方 Jev、自建 sidecars/vega 或任意兼容服务）
PROACTIVE_STAGE1_SYSTEMONE_ENABLED=false
PROACTIVE_STAGE1_SYSTEMONE_URL=http://127.0.0.1:8001/v1/systemone
PROACTIVE_STAGE1_SYSTEMONE_API_KEY=
PROACTIVE_STAGE1_SYSTEMONE_MODEL=vega-stage1 # 官方 Jev 或其他同类服务请按实际模型名填写
PROACTIVE_STAGE1_SYSTEMONE_TIMEOUT=5.0
PROACTIVE_STAGE1_SYSTEMONE_THRESHOLD=0.6
PROACTIVE_STAGE1_CONTEXT_WINDOW=4
PROACTIVE_STAGE1_MAX_TEXT_LENGTH=100 # Stage 1 单条消息最大字符数（<=0 表示不限制）
PROACTIVE_STREAM_MAX_AGE_SECONDS=120.0
```

> ⚠️ **版本升级与首次部署必读（0011 迁移提示）**：
> - 自 `0011_llm_provider_and_usage` 迁移起，系统彻底移除了 `.env` 中的静态生成式大模型配置（`LLM_MODEL`、`PROACTIVE_LLM_*`、`VISION_*`）。
> - `0011` 迁移会自动将旧版 `chat_llm_configs` 表中的按群配置无损转换至新的 `llm_providers` / `llm_models` 表（默认积分单价 `0.0`），并将旧默认次数限额 `60` 平滑升级为 `1000.0` 积分；**而此前仅依赖 `.env` 全局环境变量运行的实例，升级后请由超级管理员在机器人私聊发送 `/start` ➔ 进入「🌐 模型与供应商」，添加供应商、模型与积分单价，并点选设置「全局主模型」**。

#### 3. Telegram 机器人前置设置 (非常重要)

1. **关闭 Telegram Privacy Mode (必须)**：
   - 打开 Telegram 搜索并进入 `@BotFather`；
   - 发送 `/setprivacy` ➔ 选择你的 Bot ➔ 点击 **`Disable`**；
   - **原因**：Telegram 官方默认开启隐私模式，机器人将无法接收群内没有 `@机器人` 的普通闲聊，导致群聊事实无法正常被消息流归一化入库。
2. **群管理员权限**：
   - 将机器人拉入群组，并赋予读取所有消息的权限（推荐设置为管理员）。
3. **群组白名单激活机制**：
   - 为防止机器人在未经授权的群组中被滥用产生高昂 Token 消耗，Memoflow 默认对所有新加入的群组**保持未激活状态**。
   - 超级管理员在私聊中向机器人发送 `/activate <群组ID>`（群组 ID 可在机器人收到初次未激活呼叫时的提示中直接复制），即可一键激活入库与问答。

#### 4. 数据库迁移

运行 Alembic 初始化表结构、HNSW 向量索引与 GIN trgm 文本索引：
```bash
uv run alembic upgrade head
```

#### 5. 启动系统

启动 Memoflow 主进程（自动管理 Bot Polling、IngestionWorker、ChunkerWorker 与 ProactiveWorker）：
```bash
uv run python -m src.main
```

---

## 💬 群聊交互与控制台操作

### 1. 群聊日常提问与交互

- **直接提问**：
  - `@机器人 昨天大家讨论了什么技术方案？`
  - `/ask 上周张三提到吃了几次面？`
- **连续追问**：
  - 直接回复机器人的历史回答消息，自动继承该话题的上下文流水与引用因果树。
- **看图问答 (Vision)**：
  - 发送图片并在配文中 `@机器人 帮我看看这张图讲了什么`；
  - 直接回复群内已有的某张图片并 `@机器人 这个报错怎么解决？`。
- **空消息防误触**：
  - 群员仅 `@机器人` 或发送空 `/ask` 时，触发短路机制直接返回用法指引，**不消耗任何 LLM Token 与群问答配额**（并按用户设置 30 秒冷却防刷屏）。
- **负反馈自适应静默**：
  - 群员对机器人的发言回复“闭嘴”、“别吵”、“别插嘴”等明确负反馈时，系统自动识别并实施 4 小时冷却静默；
  - 若 7 天内累计收到 3 次负反馈，将自动关闭本群的主动搭话功能，彻底尊重群聊氛围。

---

### 2. 超级管理员私聊控制台

超级管理员（`SUPER_ADMIN_IDS`）在与机器人的**私聊**中可使用专属指令与全图形化内联键盘：

| 命令 | 适用场景 | 功能描述 |
| :--- | :--- | :--- |
| `/start` | 私聊（超管） | **打开超级管理员控制台**，所有群组配置均通过直观的内联键盘完成。 |
| `/activate <chat_id>` | 私聊（超管） | **白名单激活群组**：通过群 ID 快速录入并激活目标群组，解决冷启动死循环。 |
| `/chat` | 私聊（超管） | **进入群组代理问答模式**：选择特定群组后，私聊提问直接代入该群的记忆与上下文进行测试调试。 |
| `/exit` | 私聊（超管） | 退出当前群组代理问答模式，回到普通私聊。 |
| `/cancel` | 私聊（超管） | 随时取消正在进行的文本/参数输入状态，重置 FSM。 |
| `/start` | 私聊（普通群员） | 查看机器人的系统介绍、功能特性与使用指南。 |

---

### 3. 图形化管理面板功能一览

在超管私聊中发送 `/start` ➔ 点击 **📋 群组管理** ➔ 选择目标群组，即可进入针对该群组的完整配置面板：

- 🟢 / 🔴 **运行状态开关**：一键切换群组启用/停用状态。
- 🌍 **现实时区配置**：提供 `Asia/Shanghai`、`UTC`、`America/New_York` 等快捷预设，并支持手动输入任意 IANA 标准时区。
- 🤖 **导入源切换**：在官方 `bot` API 与 Telethon `userbot` 旁路监听之间实时无缝切换。
- ✏️ **群专属人设 Prompt**：为本群定制独有人设提示词（支持一键清空恢复默认）。
- 💬 **主动讨论与搭话配置**：
  - 一键开启/关闭主动讨论；
  - 模式切换：`全部介入` / `仅实用求助` / `仅趣味接梗`；
  - 高级参数调节：实用冷却时间、幽默冷却时间、真人发言间隔阈值、每日幽默插话上限、免打扰时段（如 `01:00-08:00`）；
  - 负反馈计数一键重置。
- 🚦 **问答流控守卫 (Flow Control)**：
  - **群级并发问答数**：限制该群同时执行的 LLM 问答数（默认 2）；
  - **24h 问答上限**：滑动 24 小时内全群问答总次数上限（**设为 0 可彻底禁用本群问答**，仅保留消息入库与记忆沉淀）；
  - **个人频次上限与时间窗口**：限制单个群员在指定秒数内的提问频次，结合 In-flight 互斥锁彻底避免连击刷屏。
- 🤖 **按群专属 LLM 配置**：
  - 可为该群单独配置专属的**主模型**（Model、API Key、API Base、思考等级）；
  - 可配置专属**视觉模型**与视觉工作模式（`auto` / `direct` / `adapter`）；
  - 可配置专属**打分模型**（Proactive Scorer）；
  - **安全性保证**：在私聊中输入 API Key 后，机器人会自动立即删除包含密钥的原消息，并使用 Fernet 强加密持久化入库，面板仅显示安全掩码。
- 🤖 **负责机器人切换**：直观查看当前群绑定的主负责 Bot，超管可随时切换分配群组归属。
- 📈 **实时数据与记忆统计**：直观展示已记录消息条数、长期分块数、流控实时并发/日已用额度及主动讨论统计。

#### 机器人资产管理面板 (Multi-Bot Console)

在超管私聊中发送 `/start` ➔ 点击 **🤖 机器人管理**，即可进入多 Bot 资产管理控制台：
- 📋 **查看纳管账号**：列表展示已挂载的所有机器人账号信息（用户名、Bot ID、启用状态、默认主控标记、纳管群组数量）；
- ➕ **在线热挂载新 Bot**：直接在私聊中输入新 Bot Token，系统自动验活 `get_me`，通过 Fernet 强加密持久化存储，无需重启即刻动态上线并启动轮询；
- ⚙️ **状态与主控切换**：一键切换特定 Bot 的启用/停用状态，支持指定任意 Bot 为全局默认主控。

---

## 📦 实用工具与历史数据管理 (Scripts)

Memoflow 在 `scripts/` 目录下提供了生产级的运维与数据迁移脚本：

### 1. Telegram Desktop 历史记录批量导入与切片 (`import_history_json.py`)

支持直接读取由 Telegram Desktop 导出的 `result.json` 聊天记录文件，快速将存量群聊历史注入 Memoflow 知识库：

```bash
# 全量导入（原始消息落库 + 规则切片 + 单次整块向量化）
uv run python scripts/import_history_json.py data/result.json

# 仅入库不切片（先快速导入消息，后续由后台 ChunkerWorker 异步处理）
uv run python scripts/import_history_json.py data/result.json --no-chunk

# 仅切片不入库（对数据库中已有未切片的消息生成分块）
uv run python scripts/import_history_json.py --only-chunk --chat-id -1001234567890
```

> 💡 **断点续传与安全优雅暂停**：  
> 导入脚本内置 Checkpoint 断点管理。在处理巨量历史记录时，随时按下 `Ctrl + C` 或停止容器，脚本均会优雅保存当前批次并安全退出。下次执行同一命令时将**自动秒级从断点续跑**，绝不重复插入已有数据。如需从头开始，附加 `--fresh` 即可。

### 2. 存量分块规范轻量就地刷新 (`refresh_chunks_raw_content.py`)

当系统分块规范升级（如引入 `[message_id: ID]` 锚点用于消息跳转深链）时，用于将 `dialogue_chunks` 中的存量文本进行就地刷新：

```bash
# 预演演练（查看刷新效果，不实际写入数据库）
uv run python scripts/refresh_chunks_raw_content.py --dry-run

# 正式刷新存量分块（秒级完成，无需重新调用 Embedding API，零额外成本）
uv run python scripts/refresh_chunks_raw_content.py
```

### 3. Vega Stage 1 离线数据集构建与策略微调 (`build_vega_stage1_dataset.py`)

专用于从存量 `messages` 表抽取边界样本，生成适配 [`sidecars/vega/fit.py`](sidecars/vega/fit.py) 的训练/校准/留出验证集（Sidecar 启动、拟合与调优详情见 [`sidecars/vega/README.md`](sidecars/vega/README.md)）：

```bash
# 1. 分时间片分层抽样候选集 (data/vega_stage1/candidates.jsonl)
uv run python scripts/build_vega_stage1_dataset.py --mode sample --target-total 2400

# 2. 使用已配置的打分 LLM 自动标注（也可由外部标注后生成 labeled_audit.jsonl）
uv run python scripts/build_vega_stage1_dataset.py --mode label --concurrency 8

# 3. 按 (chat_id, bucket) 分层内时序切分为 train / cal / eval.jsonl 与 low_confidence_review.jsonl
#    默认 --min-teacher-confidence 0.75，--drop-low-confidence 默认关闭；单分层样本 <3 条不会进入 eval
uv run python scripts/build_vega_stage1_dataset.py --mode split
```

---

## 🧪 自动化测试与代码质量

运行全量自动化测试套件（覆盖流控、视觉适配、时区守卫、ReAct 调度、主动搭话与 System-One 等 360+ 测试用例）：
```bash
uv run pytest
```

运行代码风格规范与静态类型检查：
```bash
uv run ruff check .
```

---

## 📄 License

本项目采用 [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE) 开源协议。

Copyright (C) 2024-2026 Code2qing. All rights reserved.
