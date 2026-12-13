<div align="center">

# Chimey (轻铃)

**有记忆、懂气氛的 Telegram AI 群友 —— 百变人设与专属音色，记得住几年群史，看得懂图、发得出语音，聊到点上才插话**

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.17%2B-2CA5E0?logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-18%20pgvector%20%2B%20BM25-4169E1?logo=postgresql&logoColor=white)](https://github.com/pgvector/pgvector)
[![Redis](https://img.shields.io/badge/Redis-7.2%2B%20Stream-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![License](https://img.shields.io/badge/License-AGPL--3.0-green.svg)](LICENSE)

[核心特性](#-核心特性) · [界面预览](#-界面与使用预览) · [系统架构](#-系统架构) · [快速部署](#-快速开始与部署) · [使用与管理](#-群聊交互与控制台操作) · [运维脚本](#-实用工具与历史数据管理)

</div>

---

**Chimey（轻铃）** 是一款专为 Telegram 群组 / 超级群打造的 AI 群友，致力于解决传统群聊机器人“失忆、幻觉、刷屏、配置繁琐”等核心痛点。

- 所有群成员可通过 `@机器人`、`/ask`、直接回复机器人消息或发送/引用图片进行深度对话、历史事实溯源与情感语音互动
- 群管理员可通过 `/persona` 在群内一键切换预设人设及其对应音色
- 超级管理员则可在私聊的**全图形化内联控制台**中完成模型与供应商、向量检索、语音 TTS、流控与 Credits 配额、主动讨论、多 Bot 分配等全流程在线热更新配置

---

## ✨ 核心特性

### 1. 记忆与检索的确定性工程解法

| 群聊痛点 | 传统 RAG 缺陷 | Chimey 的工程解法 |
| :--- | :--- | :--- |
| **时间范围模糊** | 问“昨天张三说了什么”，纯向量检索难以按自然日精准截断 | **绝对时空注入 + Tool Calling**：动态注入当前基准时间与群时区，LLM 自动换算 ISO-8601 时间戳调用 `search_chat_history`。 |
| **动作统计失真** | 问“今天大家吃了几次饭”，向量碎片导致频次严重幻觉 | **SQL 聚合 + LLM 语义二次校验**：SQL 先行聚合频次并抽样，LLM 结合语境区分“口头提及”与“真实行为”。 |
| **碎片消息浪费 Token** | 群聊短消息交错，逐条 Embedding 与后台摘要成本极高 | **纯规则分块 + 整块单次 Embedding**：`ChunkerWorker` 双触发打包（静默 5 分钟且 ≥ 8 条，或满 25 条），**零后台 LLM 摘要开销**。 |
| **远期盖楼断层** | 回复数天前消息时，截取最近流水丢失因果上下文 | **PostgreSQL 递归 CTE**：单次 SQL 向上回溯最多 5 层 Reply 引用树，完整还原讨论脉络。 |
| **历史溯源难定位** | 回答了群聊事实，但群员找不到原始消息现场 | **Telegram 原生消息深链**：全程追踪不可变 `message_id`，回答中的 `(msg:ID)` 自动转为公有/私有超级群可点击跳转链接。 |
| **成员频繁改名/换号** | 改昵称或 `@username` 后历史归因割裂、搜索不到 | **不可变 `user_id` 消歧 + 历史别名池**：维护 `users` 别名表并在分块层建立 `participant_user_ids` GIN 索引硬过滤。 |
| **多时区时间错位** | 漏传偏移或混淆 UTC 与本地时间，导致日期统计偏移 | **Timezone Guard 防呆守护**：查询强制绑定群时区转 UTC，吐给 LLM 与落库分块的时间戳统一转为群本地时区。 |

### 2. 全模态交互、主动协同与企业级运营能力

- **👁️ 全模态视觉理解**：归一化记录图片/文档/语音等富媒体元数据；看图问答支持 **Direct（原生多模态直连）** 与 **Adapter（双模型视觉转写）** 双模式，内置长边智能缩放、JPEG 压缩与超时熔断。

- **🔊 情感语音回复 (TTS)**：可扩展多协议语音生成架构（支持 Fish Audio S3 Pro 及 OpenAI 兼容接口）；展示正文与 `<tts>` 口语稿严格分离，支持自然语言情绪与语气控制、短文本自动语音与主动要求语音双阈值、单气泡语音+文本交付及面板音色在线试听。
  
- **📣 双轨 AI 主动搭话**：由 `ProactiveStreamEvaluator` 从入库热路径异步解耦执行 Stage 0+1 评估，融合**实用求助合并正则 + 可选标准 Jev `/v1/systemone` 语义兜底（支持官方 Jev、自建 [`sidecars/vega`](sidecars/vega/README.md) 或任意兼容服务）+ 热度突增雷达**，经延迟防抢答复检与强打分模型裁决后自然切入；支持免打扰时段、负反馈自适应静默惩罚及 `messages.media_meta` 溯源标记。
  
- **🌐 外部联网检索**：内置 `web_search` 工具，支持 **Tavily** 与 **DuckDuckGo** 自适应切换与降级，并在 Prompt 沙箱内安全融合外部时效信息。
  
- **🎭 预设人设库与群管自主切换**：超管维护全局预设人设模板，支持多群动态同步或单群自定义锁定；群主及具备「修改群组信息」权限的群管可在群内使用 `/persona` 面板一键切换预设人设。
  
- **⚙️ 全局配置中心 & Credits 精细流控**：启动 `.env` 极简配置，运行期 7 大类全局参数全部收敛至超管私聊 **「⚙️ 全局配置」** 在线热更新；集中管理多供应商与模型三档单价（Input / Cached Input / Output）及 TTS 字节计价，配合群级并发信号量、每日 Credits / 次数双限额、个人滑窗频控、In-flight 互斥锁与按群自定义 Agent 最大迭代轮数，全面防控成本与滥用。
  
- **🤖 纯 `.env` 声明式多 Bot 与旁路监听**：在 `.env` 声明多 Bot Token 重启即生效，同群默认通过 Redis `SETNX` 顶层原子竞选主负责 Bot 避免互踩，支持控制台随时切换归属；可选接入 **Telethon Userbot** 旁路监听，补齐官方 Bot API 无法读取其他 Bot 发言的盲区。
  
- **🛡️ 高可靠通信与安全隔离**：敏感凭据采用 **Fernet (AES-128-CBC + HMAC)** 对称强加密落库，私聊发 Key 后自动焚毁原消息；内置 Telegram 429 自动退避重试中间件、Prompt Cache 友好结构、typing 状态保活复用及 Redis 阻塞连接池保护。

---

## 📸 界面与使用预览

> 🚧 **截图占位说明**：以下位置已预留统一的图片路径（建议存放于 `docs/assets/screenshots/`）。补充截图后，将对应图片放入该目录并取消下方 `<img>` 注释，即可在 GitHub 自动呈现双列画廊效果。

### 核心群聊体验

| 群聊记忆检索与消息深链 | 多模态看图与情感语音回复 |
| :---: | :---: |
| 📌 **待补充截图**：`docs/assets/screenshots/chat-rag-deeplink.png`<br><sub>展示 `@机器人` 检索历史讨论、带原生可点击跳转链接及 Credits 消耗尾巴</sub><!-- <br><img src="docs/assets/screenshots/chat-rag-deeplink.png" width="420" alt="群聊记忆检索与消息深链" /> --> | 📌 **待补充截图**：`docs/assets/screenshots/chat-vision-tts.png`<br><sub>展示回复图片提问，以及单气泡「情感语音条 + 文字」回复效果</sub><!-- <br><img src="docs/assets/screenshots/chat-vision-tts.png" width="420" alt="多模态看图与情感语音回复" /> --> |

| 双轨 AI 主动搭话 | 群内 `/persona` 预设人设切换 |
| :---: | :---: |
| 📌 **待补充截图**：`docs/assets/screenshots/chat-proactive.png`<br><sub>展示群员求助或讨论升温时，机器人自然切入互动的效果</sub><!-- <br><img src="docs/assets/screenshots/chat-proactive.png" width="420" alt="双轨 AI 主动搭话" /> --> | 📌 **待补充截图**：`docs/assets/screenshots/chat-persona-panel.png`<br><sub>展示群管理员在群聊内通过 `/persona` 面板一键切换预设人设</sub><!-- <br><img src="docs/assets/screenshots/chat-persona-panel.png" width="420" alt="群内预设人设切换" /> --> |

### 超级管理员私聊控制台

| 控制台首页 & 全局配置中心 | 单群精细化管理面板 |
| :---: | :---: |
| 📌 **待补充截图**：`docs/assets/screenshots/admin-root-global-config.png`<br><sub>展示 `/start` 控制台首页总览与「⚙️ 全局配置」7 大热更新模块</sub><!-- <br><img src="docs/assets/screenshots/admin-root-global-config.png" width="420" alt="超管控制台与全局配置中心" /> --> | 📌 **待补充截图**：`docs/assets/screenshots/admin-group-panel.png`<br><sub>展示单群设置首页（人设、LLM 槽位、主动讨论、流控 Credits、语音开关）</sub><!-- <br><img src="docs/assets/screenshots/admin-group-panel.png" width="420" alt="单群精细化管理面板" /> --> |

---

## 🏗 系统架构

```text
                                     ┌────────────────────────┐
                                     │   Telegram 群聊消息    │
                                     └────────────┬───────────┘
                                                  │
                      ┌───────────────────────────┴───────────────────────────┐
                      ▼ (默认 Bot API · 多 Bot 原子竞选)                      ▼ (可选 MTProto 用户号)
    [ aiogram 3.x 接入层 + 429 退避重试 ]                        [ Telethon Userbot 监听器 ]
                      │                                                       │ (可捕获其他 Bot 消息)
     [ IngestionMiddleware (来源=bot) ]                      [ UserbotListener (来源=userbot) ]
                      │                                                       │
                      └───────────────────────────┬───────────────────────────┘
                                                  │ (按群路由防重：每群二选一)
                                                  ▼ (xadd: 纯追加写入 <1ms，默认保留 3 天)
                                [ Redis Stream: tg:stream:messages ]
                                                  │
                                                  ▼ (XREADGROUP 批量拉取 + Pending 自动补偿)
                                 [ IngestionWorker (独立常驻进程) ]
                                                  │
                                                  ▼ (批量 INSERT ON CONFLICT)
                               [ PostgreSQL 18 (messages / configs) ]
                                                  │
             ┌────────────────────────────────────┼─────────────────────────────────────────┐
             ▼                                    ▼                                         ▼
  [ ReAct 问答调度核心 ]                 [ ProactiveWorker 进程 ]                    [ ChunkerWorker 进程 ]
 (艾特 / 指令 / 回复触发)                 (Stream 雷达 + 延迟决策)                   (纯规则切片 + 单次 Embedding)
             │                                    │                                         │
             ├─ 1. 空消息短路 (0 Token)             ├─ Stage 0+1: 独立消费 Stream              ▼
             ├─ 2. 流控守卫 / Credits 校验          │  ├─ 群快照 & 频控缓存           [ dialogue_chunks 表 ]
             ├─ 3. 全局配置缓存 + 人设注入            │  ├─ 合并正则 + 热度雷达           (纯文本分块 + 向量)
             ├─ 4. 视觉适配 (Direct/Adapter)        │  └─ 可选 Jev System-One                 ▲
             ├─ 5. 工作记忆 + Reply 树回溯           ├─ Stage 2: 延迟防抢答 & 复检               │
             ├─ 6. Bounded ReAct 循环              ├─ Stage 3: 强打分模型裁决                  |
             │  ├─ 结构化时空 SQL 检索               └─ Stage 4: 生成回复 & 溯源打标─────────────┘           
             │  ├─ 两阶段混合检索 + Rerank ◄───────────────────────┘
             │  └─ Web Search 外部联网检索
             ├─ 7. 消息深链解析 (msg:ID -> t.me/...) + Credits 结算
             └─ 8. HTML 安全排版发送 / <tts> 情感语音单气泡交付
```

### 🛠 技术选型

| 层次 | 核心技术 | 说明 |
| :--- | :--- | :--- |
| **运行环境** | Python 3.12+ · `uv` | 现代化高速依赖管理与全异步运行 |
| **Bot 接入** | `aiogram 3.17+` · `Telethon 1.38+`（可选） | 多 Bot 轮询、429 退避重试、可选 MTProto 旁路监听 |
| **数据与检索** | PostgreSQL 18 (`pgvector`, `pg_textsearch`, `pg_bigm`) + `jieba` | 结构化消息存储、HNSW 向量索引、本地中文分词 + BM25 排序、2-gram 复合索引、递归 CTE |
| **缓存与总线** | Redis 7.2+ (AOF + Stream) | 毫秒级消息缓冲、阻塞连接池、多 Bot 原子选举与流控计数 |
| **数据访问** | SQLAlchemy 2.0 (AsyncIO) · `asyncpg` · Alembic | 异步仓储分层与平滑数据库版本迁移 |
| **AI 与多模态** | `LiteLLM` · `Pillow` · `httpx` | 统一 OpenAI 兼容模型路由、Prompt Cache 复用、视觉压缩与 TTS 语音合成 |
| **外部搜索** | `tavily-python` · `ddgs` | Tavily 专业搜索与 DuckDuckGo 免 Key 自动降级 |
| **排版与安全** | `markdown-it-py` · `cryptography` | Telegram 规范 HTML 渲染切分、Fernet (AES-128 + HMAC) 密钥加密 |

<details>
<summary>📂 <b>点击展开项目目录结构</b></summary>

```text
Chimey/
├── pyproject.toml                     # uv 项目依赖与 Ruff / Pytest 配置
├── Dockerfile                         # 生产容器镜像构建文件
├── docker-compose.example.yml         # Docker Compose 一键编排模板（含历史导入工具容器）
├── .env.example                       # 启动基础设施环境变量模板
├── alembic.ini & alembic/             # Alembic 异步数据库迁移脚本
├── docker/entrypoint.sh               # 容器入口（自动迁移、日志分流、优雅退出）
├── docs/
│   ├── specs/                         # 系统架构、消息深链、主动搭话、多模态、计费与多 Bot 规范
│   └── plans/                         # 功能演进设计计划（含 TTS 语音生成）
├── scripts/                           # 生产级运维与离线数据工具
│   ├── import_history_json.py         # Telegram Desktop 导出 JSON 历史入库与切片（支持断点续传）
│   ├── refresh_chunks_raw_content.py  # 存量分块就地刷新脚本（免重跑 Embedding）
│   └── build_vega_stage1_dataset.py   # Vega Stage 1 离线抽样、教师标注与分层时序切分入口
├── sidecars/vega/                     # 可选本地自建 /v1/systemone Sidecar（基于 vegaml）
├── src/
│   ├── config.py                      # pydantic-settings 启动基础设施配置
│   ├── main.py                        # 主程序入口（BotManager 多实例与后台 Worker 生命周期守护）
│   ├── bot/
│   │   ├── manager.py                 # 纯 .env 驱动的多 Bot 实例管理与身份缓存
│   │   ├── commands.py                # 群组 / 私聊 / 超管快捷命令菜单动态注册
│   │   ├── dispatcher.py              # aiogram Dispatcher 装配
│   │   ├── states.py                  # FSM 对话与参数输入状态机
│   │   ├── filters/                   # 超管鉴权与群聊唤醒过滤
│   │   ├── handlers/
│   │   │   ├── chat.py                # 核心问答、空消息短路、负反馈识别、视觉与语音交付
│   │   │   ├── persona.py             # 群内 /persona 预设人设查看与群管切换
│   │   │   └── admin/                 # 超管私聊控制台（全局配置、供应商/模型、TTS、人设、流控、主动、多Bot、代理问答）
│   │   ├── middlewares/               # Redis Stream 快轨写入与 Update 追踪日志
│   │   ├── request_middlewares/       # Telegram 429 Flood Retry 请求中间件
│   │   └── utils/                     # 群状态与 Bot 竞选、图片处理、流控、HTML 渲染、语音单气泡交付
│   ├── db/
│   │   ├── models.py & tts_models.py  # SQLAlchemy 声明式实体模型
│   │   ├── session.py & redis.py      # 异步 DB 连接池与 Redis 阻塞连接池
│   │   └── repositories/              # DAL 数据访问仓储（user/chat/message/chunk/llm/persona/tts/system_config）
│   ├── services/
│   │   ├── agent.py & agent_prompt.py # Bounded ReAct 智能体核心与 Prompt Cache 友好提示词
│   │   ├── global_config*.py          # 全局配置中心 Schema 与进程内内存缓存
│   │   ├── llm_config.py & billing.py # LLM 角色解析、Fernet 加解密与 Credits 计费结算
│   │   ├── memory.py & search.py      # 工作记忆、Reply 树、两阶段混合检索与 Rerank
│   │   ├── embedding.py & rerank.py   # 向量化分批重试与重排服务
│   │   ├── vision.py & persona.py     # 多模态视觉适配与预设人设解析
│   │   ├── tts/                       # 可扩展 TTS 语音合成服务、情绪标签解析与双阈值判定
│   │   ├── proactive/                 # 主动搭话雷达、System-One 客户端、打分器与负反馈状态管理
│   │   └── tools/                     # Agent Tool Schema、沙箱派发、历史检索与 Web Search
│   ├── userbot/listener.py            # 可选 Telethon MTProto 旁路监听
│   ├── utils/                         # 加密、时区守卫、耗时统计、Stream 工具
│   └── workers/                       # IngestionWorker / ChunkerWorker / ProactiveWorker 独立常驻进程
└── tests/                             # 500+ 自动化单元与集成测试用例
```

</details>

---

## 🚀 快速开始与部署

### 前置准备：创建 Telegram Bot 与配置 `.env`（通用）

无论采用 Docker 还是本地源码部署，均需先完成以下基础配置：

1. **克隆项目并创建环境变量文件**：
   ```bash
   git clone https://github.com/Code2qing/Chimey.git
   cd Chimey
   cp .env.example .env
   ```

2. **获取 3 项必填凭据**：
   - **Bot Token (`TELEGRAM_BOT_TOKEN`)**：在 Telegram 搜索并进入 `@BotFather` ➔ 发送 `/newbot` ➔ 按提示依次设置机器人昵称和以 `bot` 结尾的用户名（如 `my_chimey_bot`）➔ 复制返回的 `HTTP API Token`（多 Bot 集群可重复创建并用逗号分隔填入 `TELEGRAM_BOT_TOKENS`）。
   - **超管 User ID (`SUPER_ADMIN_IDS`)**：向 `@userinfobot` 或 `@RawDataBot` 发送任意消息，复制你的纯数字 `Id`。
   - **加密主密钥 (`LLM_CONFIG_ENCRYPTION_KEY`)**：用于对数据库中的模型/TTS/搜索 API Key 进行 Fernet 对称加密，可执行以下命令生成（或填入任意 32 字节 URL-safe Base64 字符串）：
     ```bash
     python3 -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
     ```

3. **参考 [`.env.example`](.env.example) 注释完成 `.env` 编辑**：
   - **必填项**：填入上一步获取的 `TELEGRAM_BOT_TOKEN`（或逗号分隔的多 Bot `TELEGRAM_BOT_TOKENS`）、`SUPER_ADMIN_IDS`、`LLM_CONFIG_ENCRYPTION_KEY`；
   - **数据库与 Redis 连接**：
     - **Docker Compose 部署**：`POSTGRES_HOST` / `REDIS_HOST` 会在编排文件中自动覆盖为容器服务名，保持模板默认（或仅按需修改数据库密码）即可；
     - **本地源码运行**：将 `POSTGRES_*` 与 `REDIS_*` 指向你本地已启动的 PostgreSQL 18 与 Redis 7.2+ 实例；
   - **可选项**：如需开启 Telethon Userbot 旁路监听，或调整轮询并发/连接池/Stream 键名等启动参数，取消 [`.env.example`](.env.example) 中对应注释并填写即可。

---

### 方式 A：Docker Compose 一键部署（推荐）

完成上述 `.env` 配置后，直接拉起全部服务：

```bash
docker compose -f docker-compose.example.yml up -d
```

编排模板已内置：
- **PostgreSQL 18**（基于 `docker/postgres/Dockerfile` 自动构建，预装 `pgvector`、`pg_textsearch`、`pg_bigm` 扩展及健康检查；老版本 PG 16 存量数据升级请参考 [PostgreSQL 16 → 18 迁移指南](docs/pg18-migration-guide.md)）；
- **Redis 7.2**（开启 AOF 持久化）；
- **Chimey 核心服务**（内置 `tini` 优雅退出，启动时在 `docker/entrypoint.sh` 自动执行数据库迁移并将控制台日志持久化至 `./logs`）。

---

### 方式 B：本地源码运行 / 连接自建或云服务 PostgreSQL

如果不用内置 Compose 数据库，而是连接**本地自建或云托管 PostgreSQL**（以及 **Redis 7.2+**），请先确保数据库满足 **PostgreSQL 17+（推荐 18）** 并预装以下扩展：

| 扩展名 | 来源 / 协议 | 用途 | 备注 |
| :--- | :--- | :--- | :--- |
| **`vector`** (`pgvector`) | [pgvector](https://github.com/pgvector/pgvector)（PostgreSQL License） | `dialogue_chunks` HNSW 向量语义召回 | 需 ≥ 0.7（支持 HNSW） |
| **`pg_textsearch`** | [timescale/pg_textsearch](https://github.com/timescale/pg_textsearch)（PostgreSQL License） | `dialogue_chunks` BM25 全文相关性排序（配合本地 `jieba` 分词） | **必须在 `postgresql.conf` 配置 `shared_preload_libraries = 'pg_textsearch'` 并重启生效**；需 PG 17/18/19 |
| **`pg_bigm`** | [pgbigm/pg_bigm](https://github.com/pgbigm/pg_bigm)（PostgreSQL License） | `messages` 表 `(chat_id, lower(text))` 1~2 字中文与大小写不敏感子串加速 | 需 `v1.2` 及以上以支持 PG 18 |
| **`btree_gin`** | PostgreSQL 内置 `contrib` | 支持标量 `chat_id` 与 `pg_bigm` 联合建立复合 GIN 索引 | 标准 PG 发行版自带 |
| **`pg_trgm`** | PostgreSQL 内置 `contrib` | 仅历史初始化迁移 `0001` 执行时需要（`0019` 迁移会自动清理旧索引） | 标准 PG 发行版自带 |

> **云服务提示**：大部分托管云 PG（如 RDS / Supabase / Neon）默认可能尚未提供 `pg_textsearch` 或 `pg_bigm`；如目标云实例不支持安装第三方 C 扩展，建议直接使用**方式 A**（仓库内置 [docker/postgres/Dockerfile](docker/postgres/Dockerfile) 已完成编译打包），或在自有服务器部署 PostgreSQL 18。中文分词已改为应用侧本地 `jieba` 实现，**无需在数据库端安装 `pg_jieba` 或 `zhparser`**。

数据库就绪后，可在目标库快速校验预加载与扩展安装状态：

```sql
SHOW shared_preload_libraries; -- 需包含 pg_textsearch
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS btree_gin;
CREATE EXTENSION IF NOT EXISTS pg_textsearch;
CREATE EXTENSION IF NOT EXISTS pg_bigm;
```

确认 `.env` 中连接参数已指向对应实例后，按以下步骤启动：

1. **安装 `uv` 包管理器**（如已安装可跳过，`uv` 会自动管理 Python 3.12+ 运行环境）：
   ```bash
   # macOS / Linux（官方一键安装）
   curl -LsSf https://astral.sh/uv/install.sh | sh

   # macOS 也可使用 Homebrew
   brew install uv

   # Windows (PowerShell)
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```
   安装完成后可执行 `uv --version` 验证（若终端未生效请重开终端或执行 `source $HOME/.local/bin/env`）。

2. **同步项目依赖**：
   ```bash
   uv sync
   ```

3. **执行数据库迁移并启动**：
   ```bash
   uv run alembic upgrade head
   uv run python -m src.main
   ```

---

### ⚙️ 首次启动后的 4 步初始化清单（必读）

1. **将 Bot 拉入目标群组并配置权限（推荐设为管理员）**：
   - 将创建好的 Bot 添加到需要托管的群组或超级群中。
   - **推荐直接授予群组管理员权限**：管理员身份可直接接收全群消息并稳定发送回复，**无需额外关闭 Privacy Mode**（多 Bot 同群时系统会自动竞选主负责 Bot，后续也可在控制台指定）。
2. **若未设为管理员，需关闭 Bot Privacy Mode**：
   - 如果希望 Bot 仅以**普通成员**身份运行，则必须在 `@BotFather` 中发送 `/setprivacy` ➔ 选择你的 Bot ➔ 点击 **`Disable`**。
   - 否则 Telegram 默认会拦截群内聊天消息不推送给 Bot，导致无法沉淀群聊记忆。
3. **在超管私聊控制台完成全局能力初始化**：
   - `.env` 仅管理启动基础设施。请使用 `SUPER_ADMIN_IDS` 账号私聊 Bot 发送 `/start` ➔ **「⚙️ 全局配置」**：
     - 进入 **「🌐 模型与供应商」**：添加供应商 API Base/Key 及旗下模型，绑定全局默认主模型（及可选的打分模型、视觉模型）。
     - 进入 **「🧠 向量与检索」**：Embedding 与 Rerank 默认留空（未配置时检索自动降级纯 `pg_textsearch` BM25 全文检索，`ChunkerWorker` 跳过切片）。按需填入对应模型、接口地址与密钥后即刻生效，**无需重启**。
     - 按需配置 **「🔊 语音与 TTS」**、**「🌐 网络搜索」** 与 **「📣 主动发言引擎」**。
4. **激活目标群组**：
   - 出于成本保护，新加入的群组默认处于**未激活状态**。
   - 超管在私聊中发送 `/activate <群组ID>`（或直接在 **「📋 群组管理」** 中点击启用），即可开启入库与问答。

---

## 💬 群聊交互与控制台操作

### 1. 群聊日常交互

| 场景 | 使用方式 | 说明 |
| :--- | :--- | :--- |
| **问答与记忆检索** | `@机器人 昨天讨论了什么方案？`<br>`/ask 上周张三吃了几次面？` | 自动结合时空条件、历史分块与引用树作答，并附带可点击的消息深链。 |
| **多轮连续追问** | 直接**回复**机器人的任意消息 | 自动继承当前话题上下文与递归引用链，无需重复 `@`。 |
| **看图问答 (Vision)** | 发图配文 `@机器人 解释下这张图`<br>或回复群内图片 `@机器人 怎么修？` | 支持原生多模态直连或独立视觉转写模型，自动压缩缩放防超时。 |
| **情感语音回复 (TTS)** | 日常简短对话自动触发<br>或主动说 `@机器人 用温柔语气念出来` | 开启本群语音开关后，自动以「单气泡语音条 + 文本」交付，展示正文干净无标签。 |
| **切换本群人设** | `/persona` | 群内所有人可查看当前人设；**群主**与具备「修改群组信息」权限的**群管**可在面板中一键切换预设人设（超管手动自定义人设时自动锁定）。 |
| **防误触与静默机制** | 空 `@机器人` 或空 `/ask`<br>回复机器人“闭嘴 / 别吵” | 空提问 0 Token 短路返回用法指引（30s 冷却）；明确负反馈触发 4 小时冷却，7 天累计 3 次自动关闭本群主动搭话。 |

---

### 2. 超级管理员私聊指令

| 命令 | 适用范围 | 功能描述 |
| :--- | :--- | :--- |
| `/start` | 私聊（超管） | 打开 **超级管理员控制台** 首页（含托管群数、在线 Bot 概览）。 |
| `/activate <chat_id>` | 私聊（超管） | 按群组 ID 快速录入并激活目标群组。 |
| `/chat` | 私聊（超管） | 选择目标群组进入**私聊代理问答模式**，直接代入该群记忆进行测试调试。 |
| `/exit` | 私聊（超管） | 退出当前群组代理问答模式。 |
| `/cancel` | 私聊（超管） | 随时取消正在进行的配置/文本输入状态并重置 FSM。 |
| `/start` | 私聊（普通群员） | 查看机器人功能简介与群聊使用说明。 |

---

### 3. 全图形化控制台导航结构

发送 `/start` 后，所有高频运营与全局参数均可通过内联键盘完成：

- **📋 群组管理**（支持按 全部 / 🟢已启用 / 🔴已停用 筛选与分页）：
  - **🟢 运行状态 / 💬 代理对话**：一键启停群组，或直达该群私聊代理问答。
  - **🎭 人设配置**：绑定全局预设人设（动态同步）、手动编写群专属人设（锁定防群管覆盖）或恢复默认。
  - **🧠 按群 LLM 槽位**：为单群覆写主模型、视觉模型、打分模型及思考档位（Reasoning Effort），未配置时自动继承全局默认。
  - **📣 主动讨论中心**：开关与模式（`全部介入` / `仅实用求助` / `仅趣味接梗`）、冷却与防抢答延迟、热度雷达窗口与阈值、免打扰时段（如 `01:00-08:00`）、负反馈计数重置与实时统计。
  - **🚦 问答流控**：群级并发上限、每日 Credits 限额与每日次数上限（按群时区 00:00 重置，设为 `0` 禁用问答仅静默记录）、个人滑动窗口频控、以及**按群自定义 Agent 最大迭代轮数**（1 ~ 20，默认跟随全局 8）。
  - **🔊 群语音回复**：单独开关本群 TTS、指定本群音色（或继承全局默认）及自动/主动朗读字数阈值。
  - **⚙️ 基础设置**：群时区预设/自定义 IANA 时区、消息导入源切换（`bot` / `userbot`）、手动指定或恢复自动分配负责 Bot。
- **💬 代理对话**：分页选择任一群组，在私聊中模拟群聊上下文问答。
- **🤖 机器人管理**：查看 `.env` 加载的所有在线 Bot 状态及各自管辖群组；增删改 Bot 直接修改 `.env` 中的 `TELEGRAM_BOT_TOKEN(S)` 并重启即可。
- **🎭 预设人设**：集中增删改查全局预设人设库（含对外简介与系统提示词），一键复用至多个群组。
- **⚙️ 全局配置**（修改落库即时生效，敏感 Key 自动 Fernet 加密并在私聊焚毁原消息）：
  - **🌐 模型与供应商**：集中维护供应商、模型能力标记与三档 Credits 单价、全局角色绑定与视觉压缩参数。
  - **🧠 向量与检索**：Embedding 模型/地址/Key/Query 指令与 Rerank 开关及配置。
  - **🔊 语音与 TTS**：TTS 全局开关、供应商（如 Fish Audio OpenAI 兼容接口）与音色管理、一键试听测试、全局默认阈值与合成超时。
  - **🌐 网络搜索**：开关、引擎策略（`auto` / `tavily` / `duckduckgo`）、Tavily Key、条数与超时。
  - **📣 主动发言引擎**：拒答/失败冷却、实用求助正则、上下文窗口、单条长度上限及 **System-One 语义评估**（URL / Key / Model / 阈值）。
  - **📌 基础与问答**：未激活群管理员联系提示、全局默认 Agent 最大迭代轮数。
  - **🔧 流水线运维**：Redis Stream 保留天数、Pending 补偿周期、Chunker 回溯窗口。

---

## 📦 实用工具与历史数据管理

`scripts/` 目录提供生产级数据导入、分块刷新与离线数据集构建工具：

### 1. Telegram Desktop 历史聊天记录导入 (`import_history_json.py`)

支持直接读取 Telegram Desktop 导出的 `result.json`，将存量历史快速注入 Chimey（内置 Checkpoint **断点续传**，`Ctrl+C` 安全退出后再次运行自动续跑，加 `--fresh` 可从头执行）：

```bash
# 全量导入（消息落库 + 纯规则切片 + 单次整块向量化）
uv run python scripts/import_history_json.py data/result.json

# 仅入库不切片（后续由后台 ChunkerWorker 异步切片）
uv run python scripts/import_history_json.py data/result.json --no-chunk

# 仅对数据库中未切片的消息补齐分块
uv run python scripts/import_history_json.py --only-chunk --chat-id -1001234567890
```

> 🐳 使用 Docker Compose 部署时，也可直接通过内置的 `tools` profile 运行导入工具：
> ```bash
> docker compose -f docker-compose.example.yml --profile tools run --rm importer /app/data/result.json
> ```

### 2. 存量分块格式就地刷新 (`refresh_chunks_raw_content.py`)

当分块格式升级（如补齐 `[message_id: ID]` 锚点）时，秒级就地刷新 `dialogue_chunks`，**无需重跑 Embedding，零额外费用**：

```bash
uv run python scripts/refresh_chunks_raw_content.py --dry-run   # 预演检查
uv run python scripts/refresh_chunks_raw_content.py             # 正式刷新
```

### 3. Vega Stage 1 离线数据集构建与策略微调 (`build_vega_stage1_dataset.py`)

用于从存量 `messages` 抽样构建适配 [`sidecars/vega/fit.py`](sidecars/vega/fit.py) 的训练/校准/验证集（Sidecar 部署与调优详见 [`sidecars/vega/README.md`](sidecars/vega/README.md)）：

```bash
# 1. 分时间片分层抽样候选集 (data/vega_stage1/candidates.jsonl)
uv run python scripts/build_vega_stage1_dataset.py --mode sample --target-total 2400

# 2. 使用已配置的打分 LLM 自动标注
uv run python scripts/build_vega_stage1_dataset.py --mode label --concurrency 8

# 3. 按 (chat_id, bucket) 分层时序切分为 train / cal / eval.jsonl
uv run python scripts/build_vega_stage1_dataset.py --mode split
```

---

## 🧪 开发、测试与技术规范

### 运行测试与代码检查

项目包含 **500+ 自动化单元与集成测试用例**，覆盖流控与 Credits、视觉适配、TTS 情绪解析与交付、时区守卫、ReAct 工具调度、预设人设、主动搭话与多 Bot 边界保护：

```bash
# 运行全量测试
uv run pytest

# 代码规范与导入检查
uv run ruff check .
```

### 📚 技术规格文档索引

- [初始系统设计规格](docs/specs/2026-09-19-initial-system-design-spec.md)
- [消息 ID 锚点与原生深链规范](docs/specs/2026-09-23-message-id-anchor-spec.md)
- [双轨 AI 主动搭话系统规格](docs/specs/2026-09-23-proactive-chat-engagement-spec.md)
- [多模态视觉理解（Phase 1）规格](docs/specs/2026-10-08-multimodal-vision-phase-1-spec.md)
- [LLM 供应商注册表与 Credits 配额计费规格](docs/specs/2026-11-02-llm-provider-and-credit-quota-spec.md)
- [多机器人管理规格](docs/specs/2026-11-11-multi-bot-management-spec.md)
- [可扩展语音生成（TTS）设计计划](docs/plans/2026-12-05-tts-voice-generation-plan.md)
- [Vega System-One Sidecar 部署与调优指南](sidecars/vega/README.md)

---

## 📄 License

本项目采用 [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE) 开源协议。

Copyright (C) 2024-2026 Code2qing. All rights reserved.
