<div align="center">

<img src="docs/assets/chimey-logo.webp" width="180" alt="Chimey Logo" />

# Chimey (轻铃)

**有记忆、懂气氛的 Telegram AI 群友 —— 百变人设与专属音色，记得住几年群史，看得懂图、发得出语音，聊到点上才插话**

**🌐 [English](README.md) · 简体中文**

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.17%2B-2CA5E0?logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-18%20pgvector%20%2B%20BM25-4169E1?logo=postgresql&logoColor=white)](https://github.com/pgvector/pgvector)
[![Redis](https://img.shields.io/badge/Redis-7.2%2B%20Stream-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![License](https://img.shields.io/badge/License-AGPL--3.0-green.svg)](LICENSE)

[界面预览](#-界面与使用预览) · [快速部署](#-快速开始与部署) · [核心特性](#-核心特性) · [使用与管理](#-群聊交互与控制台操作) · [MCP 服务](#-mcp-server-与-oauth-21) · [系统架构](#-系统架构) · [运维脚本](#-实用工具与历史数据管理)

</div>

---

**Chimey（轻铃）** 是一款专为 Telegram 群组 / 超级群打造的 AI 群友，致力于解决传统群聊机器人“失忆、幻觉、刷屏、配置繁琐”等核心痛点。

- 所有群成员可通过 `@机器人`、`/ask`、直接回复机器人消息或发送/引用图片进行深度对话、历史事实溯源与情感语音互动，并可通过 `/memory` 在私聊面板查看、删除个人记忆或开关隐私授权
- 群管理员可通过 `/persona` 在群内一键切换预设人设及其对应音色，通过 `/groupmemory` 维护群公共常识
- 超级管理员则可在私聊的**全图形化内联控制台**中完成模型与供应商、向量检索、用户与群记忆、语音 TTS、流控与 Credits 配额、主动讨论、多 Bot 分配、MCP OAuth 授权与中英界面语言等全流程在线热更新配置

---

## 📸 界面与使用预览

### 核心群聊体验

| 群聊记忆检索与消息深链 | 多模态看图与情感语音回复 |
| :---: | :---: |
| <img src="docs/assets/screenshots/chat-rag-deeplink.jpeg" width="420" alt="群聊记忆检索与消息深链" /> | <img src="docs/assets/screenshots/chat-vision-tts.jpeg" width="420" alt="多模态看图与情感语音回复" /> |

| 双轨 AI 主动搭话 | 群内 `/persona` 预设人设切换 |
| :---: | :---: |
| <img src="docs/assets/screenshots/chat-proactive.jpeg" height="320" alt="双轨 AI 主动搭话" /> | <img src="docs/assets/screenshots/chat-persona-panel.jpeg" height="320" alt="群内预设人设切换" /> |

### 超级管理员私聊控制台

| 控制台首页 & 全局配置中心 |
| :---: |
| <img src="docs/assets/screenshots/admin-root-global-config.jpeg" width="720" alt="超管控制台与全局配置中心" /> |

| 单群精细化管理面板 |
| :---: |
| <img src="docs/assets/screenshots/admin-group-panel.jpeg" width="720" alt="单群精细化管理面板" /> |

---

## 🚀 快速开始与部署

### ⚡ 一键交互式部署（最推荐）

> 💡 **平台说明**：**Linux / macOS**（及 Windows WSL2）可直接使用下方一键部署脚本；**Windows 原生环境**（PowerShell / CMD）请展开下方「手动部署指南」进行部署。

提供支持中英双语的引导式一键脚本 [`deploy.sh`](deploy.sh)（支持 `--lang zh|en` 或自动识别终端语言），支持**全新服务器远端一键拉取部署**与**仓库内本地运行**，可在向导中自由选择 **Docker Compose（内置 PG18 扩展 + Redis）** 或 **本地 `uv` 源码部署**：

```bash
# 方式 1：全新服务器远端一键安装（自动克隆仓库并进入配置向导）
curl -fsSL https://raw.githubusercontent.com/Code2qing/Chimey/main/deploy.sh | bash

# 方式 2：已克隆仓库后直接运行
git clone https://github.com/Code2qing/Chimey.git
cd Chimey
./deploy.sh
```

脚本内置能力：
- **双语交互引导**：自动按终端语言或 `--lang zh|en` / `CHIMEY_LANG` 切换界面语言，并在向导第一步支持确认语言与自动写入 `DEFAULT_LANGUAGE` 初始种子；
- **依赖自动检测与引导安装**：自动检测 `git` / `Docker` / `Docker Compose` / `uv`，缺失时询问后通过官方脚本安装；
- **必填字段向导与安全生成**：引导填写 `TELEGRAM_BOT_TOKEN`（支持多 Bot 逗号分隔，附短超时 `getMe` 软校验）、`SUPER_ADMIN_IDS` 与 `EMBEDDING_DIMENSIONS`；自动生成 `LLM_CONFIG_ENCRYPTION_KEY` 与 URL 安全的随机 PostgreSQL 密码，并提供可选高级项折叠（Telethon Userbot / 连接池调优）；
- **安全可重入**：重复运行前自动备份 `.env.bak.<时间戳>` 并默认沿用已有密钥与数据库密码，避免破坏存量加密数据或 PG 数据卷，同时设置 `.env` 权限为 `600`；
- **启动校验与日常运维**：Docker 模式自动生成 `docker-compose.yml`、等待健康检查并校验容器存活；本地 `uv` 模式执行 PG 扩展 / Redis 软性预检、自动迁移，并支持前台 / 后台（PID + 日志）/ Linux `systemd` 三种启动方式。

部署完成后可直接使用内置运维子命令：

```bash
./deploy.sh status          # 查看服务运行状态
./deploy.sh logs            # 跟踪实时日志（Docker 模式可指定 ./deploy.sh logs postgres）
./deploy.sh restart         # 重启主服务
./deploy.sh update          # git pull 拉取最新代码并重建/迁移重启
./deploy.sh stop            # 停止服务
./deploy.sh --reconfigure   # 重新进入配置向导修改 .env
```

<details>
<summary>🛠️ <b>点击展开手动部署指南（Windows 原生 / 手动 Docker Compose / 本地源码连接自建 PG18）</b></summary>

### 手动部署前置准备：创建 Telegram Bot 与配置 `.env`（通用）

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
   - **首次部署向量维度 (`EMBEDDING_DIMENSIONS`)**：默认 `1024`（支持 `1 ~ 2000`，常见模型为 `1024` / `1536` / `768` / `512`）。首次建库时按该值创建 `vector(N)` 列与 HNSW 索引；如日后更换不同维度模型，可随时运行 `scripts/rebuild_embedding_dimension.py` 重建列与索引。
   - **可选项**：如需设置初始默认语言（`DEFAULT_LANGUAGE=zh-CN` 或 `en`）、开启 MCP Streamable HTTP / OAuth 2.1、开启 Telethon Userbot 旁路监听，或调整轮询并发/连接池/Stream 键名等启动参数，取消 [`.env.example`](.env.example) 中对应注释并填写即可。

---

### 方式 A：Docker Compose 手动部署（推荐）

完成上述 `.env` 配置后，直接拉起全部服务：

```bash
docker compose -f docker-compose.example.yml up -d
```

编排模板已内置：
- **PostgreSQL 18**（基于 `docker/postgres/Dockerfile` 自动构建，预装 `pgvector`、`pg_textsearch`、`pg_bigm` 扩展及健康检查；老版本 PG 16 存量数据升级请参考 [PostgreSQL 16 → 18 迁移指南](docs/pg18-migration-guide.md)）；
- **Redis 7.2**（开启 AOF 持久化）；
- **Chimey 核心服务**（内置 `tini` 优雅退出，启动时在 `docker/entrypoint.sh` 自动执行数据库迁移，并通过 `docker/log_rotator.py` 在运行期按天 + 50MB 单文件上限自动轮转并清理 30 天前旧日志至 `./logs`，无需重启容器）。

---

### 方式 B：本地源码运行 / 连接自建或云服务 PostgreSQL

如果不用内置 Compose 数据库，而是连接**本地自建或云托管 PostgreSQL**（以及 **Redis 7.2+**），请先确保数据库满足 **PostgreSQL 17+（推荐 18）** 并预装以下扩展：

| 扩展名 | 来源 / 协议 | 用途 | 备注 |
| :--- | :--- | :--- | :--- |
| **`vector`** (`pgvector`) | [pgvector](https://github.com/pgvector/pgvector)（PostgreSQL License） | `dialogue_chunks` HNSW 向量语义召回 | 需 ≥ 0.8（支持 HNSW 与 `hnsw.iterative_scan`） |
| **`pg_textsearch`** | [timescale/pg_textsearch](https://github.com/timescale/pg_textsearch)（PostgreSQL License） | `dialogue_chunks` BM25 全文相关性排序（配合本地 `jieba` 分词） | **必须在 `postgresql.conf` 配置 `shared_preload_libraries = 'pg_textsearch'` 并重启生效**；需 PG 17/18/19 |
| **`pg_bigm`** | [pgbigm/pg_bigm](https://github.com/pgbigm/pg_bigm)（PostgreSQL License） | `messages` 表 `(chat_id, lower(text))` 1~2 字中文与大小写不敏感子串加速 | 需 `v1.2` 及以上以支持 PG 18 |
| **`btree_gin`** | PostgreSQL 内置 `contrib` | 支持标量 `chat_id` 与 `pg_bigm` 联合建立复合 GIN 索引 | 标准 PG 发行版自带 |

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

</details>

---

### ⚙️ 首次启动后的初始化清单（必读）

1. **将 Bot 拉入目标群组并配置权限（推荐设为管理员）**：
   - 将创建好的 Bot 添加到需要托管的群组或超级群中。
   - **推荐直接授予群组管理员权限**：管理员身份可直接接收全群消息并稳定发送回复，**无需额外关闭 Privacy Mode**（多 Bot 同群时系统会自动竞选主负责 Bot，后续也可在控制台指定）。
2. **若未设为管理员，需关闭 Bot Privacy Mode**：
   - 如果希望 Bot 仅以**普通成员**身份运行，则必须在 `@BotFather` 中发送 `/setprivacy` ➔ 选择你的 Bot ➔ 点击 **`Disable`**。
   - 否则 Telegram 默认会拦截群内聊天消息不推送给 Bot，导致无法沉淀群聊记忆。
3. **在超管私聊控制台完成全局能力初始化**：
   - `.env` 仅管理启动基础设施（含首次向量维度 `EMBEDDING_DIMENSIONS`）。请使用 `SUPER_ADMIN_IDS` 账号私聊 Bot 发送 `/start` ➔ **「⚙️ 全局配置」**（控制台首页底部可一键切换 简体中文 / English）：
     - 进入 **「🌐 模型与供应商」**：点击 **「➕ 新增供应商」** 选择常见厂商预设（OpenAI / Anthropic / Gemini / DeepSeek / OpenRouter / 硅基流动 / 阿里云百炼 / Ollama）或自定义协议，填入 API Key 即可；支持一键 **「📡 拉取模型列表」** 导入模型（模型名直接填原生 ID，无需加 `openai/` 前缀），然后绑定全局默认主模型。
     - 进入 **「🧠 向量与检索」**：系统内置全量纯文本分块与 `pg_textsearch` BM25 全文记忆，**默认关闭 Embedding 开关也可开箱即用**。如需开启语义向量与精排，可直接点击 **「🧭 Embedding 接入向导」/「🧭 Rerank 接入向导」**（Cloudflare 只需填 Account ID + Token 自动拼装地址），先 **「🔌 测试」** 通过再开启总开关（后台 `EmbeddingWorker` 将在 `embedding_recent_days` 窗口内从新到旧限速补齐存量向量，默认 90 天）。
     - 按需在 **「🎭 预设人设」** 和 **「🔊 语音与 TTS」** 中点击 **「📥 一键导入示例人设 / 示例音色」**（模板存于仓库 `templates/` 目录，内嵌中英双语，可随时自定义修改），以及按需配置 **「🌐 网络搜索」** 与 **「📣 主动发言引擎」**。
4. **激活目标群组**：
   - 出于成本保护，新加入的群组默认处于**未激活状态**。
   - 超管在私聊中发送 `/activate <群组ID>`（或直接在 **「📋 群组管理」** 中点击启用），即可开启入库与问答。
5. **（可选）导入已有群聊历史消息**：
   - 如果群组此前已经积累了大量历史聊天记录，部署完成后可立刻使用内置脚本导入 Telegram Desktop 导出的 `result.json`，让 Bot 开箱即记住几年群史。完整操作步骤见下方 [📦 1. Telegram Desktop 历史聊天记录导入](#1-telegram-desktop-历史聊天记录导入-import_history_jsonpy)。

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

### 2. 全模态交互、用户记忆、国际化、MCP 接入与企业级运营能力

- **🪪 群内隔离用户语义记忆 & 群公共常识**：严格按 `(chat_id, user_id)` 群内隔离，绝不跨群串联用户画像，且**零向量依赖**（不开 Embedding 也可开箱即用）。按群提供四档模式：`off`（关闭，默认）/ `explicit_only`（仅手动交代，仅群友明确说“记住我…”才记）/ `interactive`（聊天顺手记，推荐；零后台 LLM 开销，单轮对话内同时支持显式指令与隐式捕捉，且覆盖检索工具翻出的历史消息；内置 `user_id + source_message_id` 双因素验真、时间防倒流守护与敏感信息/注入护栏）/ `auto_background`（后台全群扫描，可选后台 `UserMemoryWorker` 增量批量提炼，独立 `memory` LLM 槽位默认跟随插话判断模型 ➔ 主模型且不扣减群问答日额度）。群员通过 `/memory` 跳转私聊内联面板自助查看、删除、清空个人记忆或切换隐私开关；群主/群管通过 `/groupmemory` 维护每群最多 5 条群公共常识（单条 300 字、归一化去重与行锁防竞态，仅管理可写）。热记忆与群常识同时动态注入常规问答与主动搭话，完整保留 Prompt Cache 静态前缀。

- **📊 零成本群聊定时报告卡片（日报 / 周报 / 月报）**：全程纯 PostgreSQL 聚合 + 本地 `jieba` 热词提取 + Pillow 渲染手机端竖版 Bento 高清 PNG 卡片（暖纸日报 / 靛蓝周报 / 暗金月报三套配色），**零 LLM 与外部 API 费用**；随仓库内置精简子集思源黑体（`SIL OFL 1.1`）实现全平台像素级一致。支持按群时区在零点窗口静音推送（每日 00:00 日报 / 周一 00:00 周报 / 月初 00:00 月报），内置 Redis 锁 + DB 游标双重防重与静默跳过门槛，配文附带最热讨论可点击深链，群内亦可随时通过 `/report` 手动生成或由超管在私聊一键预览。

- **🌐 完整中英双语国际化 (i18n)**：Telegram 群聊交互、命令菜单、超管控制台、MCP OAuth 授权页与 OTP 通知、内置 `templates/*.json` 模板以及 `deploy.sh` 均原生支持简体中文与英语；支持全局默认语言与按群独立覆写，AI 回复自动跟随群友实际语言。

- **🔌 内置 MCP Server & OAuth 2.1**：支持以标准 Streamable HTTP 暴露 7 个只读群聊与用户记忆工具（`list_chats` / `search_chat_history` / `get_message_context` / `count_messages_or_events` / `search_episodic_memory` / `get_user_memory` / `get_group_memory`），支持静态 Bearer Token 或单人 Telegram OTP OAuth 2.1 授权并在超管面板集中吊销。

- **👁️ 全模态视觉理解**：归一化记录图片/文档/语音等富媒体元数据；看图问答支持 **Direct（原生多模态直连）** 与 **Adapter（双模型视觉转写）** 双模式，内置长边智能缩放、JPEG 压缩与超时熔断。

- **🔊 情感语音回复 (TTS)**：可扩展多协议语音生成架构（支持 Fish Audio S3 Pro 及 OpenAI 兼容接口）；展示正文与 `<tts>` 口语稿严格分离，支持自然语言情绪与语气控制、短文本自动语音与主动要求语音双阈值、单气泡语音+文本交付及面板音色在线试听。

- **📣 双轨 AI 主动搭话**：由 `ProactiveStreamEvaluator` 从入库热路径异步解耦执行 Stage 0+1 评估，融合**中英双语实用求助合并正则 + 可选标准 Jev `/v1/systemone` 语义兜底（支持官方 Jev、自建 [`sidecars/vega`](sidecars/vega/README.md) 或任意兼容服务）+ 热度突增雷达**，经延迟防抢答复检与强打分模型裁决后自然切入；支持免打扰时段、双语负反馈自适应静默惩罚及 `messages.media_meta` 溯源标记。

- **🌐 外部联网检索**：内置 `web_search` 工具，支持 **Tavily** 与 **DuckDuckGo** 自适应切换与降级，并在 Prompt 沙箱内安全融合外部时效信息。

- **🎭 预设人设库与群管自主切换**：超管维护全局预设人设模板，支持多群动态同步或单群自定义锁定；群主及具备「修改群组信息」权限的群管可在群内使用 `/persona` 面板一键切换预设人设。

- **⚙️ 全局配置中心 & Credits 精细流控**：启动 `.env` 极简配置，运行期 8 大类全局参数全部收敛至超管私聊 **「⚙️ 全局配置」** 在线热更新；集中管理多供应商与模型三档单价（Input / Cached Input / Output）及 TTS 字节计价，配合群级并发信号量、每日 Credits / 次数双限额、个人滑窗频控、In-flight 互斥锁与按群自定义 Agent 最大迭代轮数，全面防控成本与滥用。

- **🤖 纯 `.env` 声明式多 Bot 与旁路监听**：在 `.env` 声明多 Bot Token 重启即生效，同群默认通过 Redis `SETNX` 顶层原子竞选主负责 Bot 避免互踩，支持控制台随时切换归属；Bot API 在 `@BotFather` 开启 Bot-to-Bot Mode 即可接收其他 Bot 消息，也支持可选接入 **Telethon Userbot** 个人号旁路监听。

- **🛡️ 高可靠通信与安全隔离**：敏感凭据采用 **Fernet (AES-128-CBC + HMAC)** 对称强加密落库，私聊发 Key 后自动焚毁原消息；内置 Telegram 429 自动退避重试中间件、Prompt Cache 友好结构、typing 状态保活复用及 Redis 阻塞连接池保护。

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
| **个人记忆与隐私管理** | `/memory`<br>或群内直接说“记住我喜欢深烘咖啡” / “忘掉我刚才说的” | 群内 `/memory` 提供私聊深链，私聊内联面板支持分页查看、逐条删除、一键清空本群个人记忆及切换个人记忆/自动提炼隐私开关。 |
| **群公共常识管理** | `/groupmemory`（列表 / `add` / `del`） | 群内所有人可查看；群主、具备「修改群组信息」权限的群管及超管可增删，每群上限 5 条（单条最多 300 字、归一化去重）。 |
| **零成本统计卡片** | `/report`（可选 `daily` / `today` / `weekly` / `monthly`） | 纯本地 SQL + `jieba` + Pillow 即时生成手机端竖版群聊统计卡片（KPI 环比、活跃柱状图、Top 5 排行、热词云、社群称号与最热话题深链），30s 群级冷却防刷屏。 |
| **防误触与静默机制** | 空 `@机器人` 或空 `/ask`<br>回复机器人“闭嘴 / 别吵 / shut up” | 空提问 0 Token 短路返回用法指引（30s 冷却）；明确负反馈触发 4 小时冷却，7 天累计 3 次自动关闭本群主动搭话。 |

---

### 2. 超级管理员私聊指令

| 命令 | 适用范围 | 功能描述 |
| :--- | :--- | :--- |
| `/start` | 私聊（超管） | 打开 **超级管理员控制台** 首页（含托管群数、在线 Bot 概览与语言切换）。 |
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
  - **🧠 按群 LLM 槽位**：为单群覆写主模型、视觉模型、打分模型、记忆提炼模型及思考档位（Reasoning Effort），未配置时自动继承全局默认。
  - **🪪 用户记忆与群常识**：点选四档模式（`关闭` / `仅手动交代` / `聊天顺手记` / `后台全群扫描`，默认关闭）、调整单人记忆上限（5–60，默认 30）与后台每日扫描批次上限、查看本群记忆统计、管理群公共常识（上限 5 条）或一键清理自动记忆。
  - **📣 主动讨论中心**：开关与模式（`全部介入` / `仅实用求助` / `仅闲聊接梗`）、冷却与插话前等待、热度雷达窗口与阈值、免打扰时段（如 `01:00-08:00`）、负反馈计数重置与实时统计。
  - **🚦 问答流控**：群级并发上限、每日 Credits 限额与每日次数上限（按群时区 00:00 重置，设为 `0` 禁用问答仅静默记录）、个人滑动窗口频控、以及**按群自定义 Agent 最大迭代轮数**（1 ~ 20，默认跟随全局 8）。
  - **🔊 群语音回复**：单独开关本群 TTS、指定本群音色（或继承全局默认）及自动/主动朗读字数阈值。
  - **📊 定时报告卡片**：单独开关本群日报（每日 00:00）、周报（周一 00:00）与月报（月初 00:00）零点静音推送，调整静默跳过门槛（默认 10 条），并支持在私聊一键即时预览任意周期卡片。
  - **⚙️ 基础设置**：群时区预设/自定义 IANA 时区、群语言覆写（跟随全局 / 简体中文 / English）、消息导入源切换（`bot` / `userbot`）、手动指定或恢复自动分配负责 Bot。
- **💬 代理对话**：分页选择任一群组，在私聊中模拟群聊上下文问答。
- **🤖 机器人管理**：查看 `.env` 加载的所有在线 Bot 状态及各自管辖群组；增删改 Bot 直接修改 `.env` 中的 `TELEGRAM_BOT_TOKEN(S)` 并重启即可。
- **🎭 预设人设**：集中增删改查全局预设人设库（含对外简介与系统提示词），一键复用至多个群组。
- **🔐 MCP 授权**：查看与吊销已授权的 MCP OAuth 客户端与活跃会话。
- **🌐 语言切换**：在控制台首页底部一键切换 简体中文 / English 并即时刷新 Bot 命令菜单。
- **⚙️ 全局配置**（修改落库即时生效，敏感 Key 自动 Fernet 加密并在私聊焚毁原消息）：
  - **🌐 模型与供应商**：集中维护供应商、模型能力标记与三档 Credits 单价、全局角色绑定与视觉压缩参数。
  - **🧠 向量与检索**：Embedding 模型/地址/Key/Query 指令与 Rerank 开关及配置。
  - **🪪 用户记忆**：全局隐式置信度门槛、短期状态默认 TTL、后台提炼巡检间隔与单批最大分块数。
  - **🔊 语音与 TTS**：TTS 全局开关、供应商（如 Fish Audio OpenAI 兼容接口）与音色管理、一键试听测试、全局默认阈值与合成超时。
  - **🌐 网络搜索**：默认开启（免 Key 自动使用 DuckDuckGo），支持切换引擎策略（`auto` / `tavily` / `duckduckgo`）、配置 Tavily Key、条数与超时。
  - **📣 主动发言引擎**：拒答/失败冷却、实用求助正则、初筛上下文/字数上限及 **Jev 语义初筛**（URL / Key / Model / 阈值）。
  - **🧩 基础与问答**：实例默认语言、未激活群管理员联系提示、全局默认单次最多工具轮数、回复消耗提示模式（`auto` 有单价自动显示 / `on` / `off`）。
  - **🔧 流水线运维**：Redis Stream 保留天数、Pending 补偿周期、Chunker 回溯窗口。

---

## 🔌 MCP Server 与 OAuth 2.1

Chimey 内嵌了无状态 **Streamable HTTP MCP Server**（默认关闭），方便 Claude.ai、Claude Desktop、Cursor、ChatGPT、Gemini CLI 等外部 AI 客户端以**只读**方式安全检索你的 Telegram 群聊历史与情景记忆。

- **7 个只读记忆工具**：`list_chats`（基于 `pg_stats`/`reltuples` 毫秒级大群估算与最新时间探测）、`search_chat_history`、`get_message_context`、`count_messages_or_events`、`search_episodic_memory`、`get_user_memory`（校验本群发言/记忆归属并遵守隐私开关）与 `get_group_memory`，另提供免鉴权 `GET /healthz` 探针。
- **标准元数据**：支持 RFC 9728 `/.well-known/oauth-protected-resource/mcp`（`resource_name: "Chimey"`）以及 MCP `serverInfo`（`title`、`description` 与包版本号 `version`）。
- **两种鉴权模式**：

方式 1：静态 Bearer Token（适合本地或自托管 MCP 客户端）：

```dotenv
# 开启内嵌 MCP Server（默认监听 0.0.0.0:8000/mcp）
# Docker Compose 部署同时取消 docker-compose.yml 中的 MCP 端口映射注释
MCP_ENABLED=true
# 可选：限制允许暴露的群组 ID 白名单（留空表示允许全部已入库群组）
# MCP_ALLOWED_CHAT_IDS=-1001234567890,-1009876543210
# 生成：python3 -c "import secrets; print(secrets.token_urlsafe(32))"
MCP_AUTH_TOKEN=your-secret-token
```

方式 2：单人 OAuth 2.1（Telegram 一次性验证码 + PostgreSQL 持久化，适合 Claude.ai / ChatGPT / Gemini 等远程客户端）。启用时强制要求配置合法的 `LLM_CONFIG_ENCRYPTION_KEY`。`MCP_AUTH_TOKEN` 必须留空才表示仅允许 OAuth——不要把方式 1 的占位符抄过来，否则它会变成一个全网皆知的静态 token、直接绕过 Telegram 验证码：

```dotenv
MCP_ENABLED=true
MCP_AUTH_TOKEN=
MCP_OAUTH_ENABLED=true
MCP_PUBLIC_URL=https://mcp.example.com
# 可选：接收 6 位一次性验证码的 Telegram 用户 ID（SUPER_ADMIN_IDS 仅有一个时可留空自动复用）
# MCP_OAUTH_TELEGRAM_USER_ID=123456789
```

- **安全与体验**：
  - 网页授权确认页与错误页内置中英双语切换（`?lang=` / Cookie / `Accept-Language`，无 JS 依赖），Telegram OTP 通知同步本地化。
  - 内置应用层全局滑动窗口限流（`OAuthProtectionMiddleware`）、流式请求体字节上限、令牌轮换/吊销事务级建议锁，并支持最高 4096 字符的 OAuth `state` 以兼容 Gemini 等客户端。
  - 可在超管私聊 **「🔐 MCP 授权」** 随时查看或一键吊销单个会话 / 全部客户端授权。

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
             ├─ 5. 工作记忆 + Reply 树 + 热用户/群记忆
             ├─ 6. Bounded ReAct 循环              ├─ Stage 2: 延迟防抢答 & 复检               │
             │  ├─ 结构化时空 SQL 检索               ├─ Stage 3: 强打分模型裁决                  │
             │  ├─ 两阶段混合检索 + Rerank ◄─────────┴─ Stage 4: 个性化回复 & 溯源 ──────────┘
             │  ├─ 用户记忆读写工具（双因素验真）                                             ▼
             │  └─ Web Search 外部联网检索                                        [ UserMemoryWorker ]
             ├─ 7. 消息深链解析 (msg:ID -> t.me/...) + Credits                    (可选后台增量提炼
             └─ 8. HTML 安全排版发送 / <tts> 情感语音单气泡交付                    + 短期状态过期清理)
```

### 🛠 技术选型

| 层次 | 核心技术 | 说明 |
| :--- | :--- | :--- |
| **运行环境** | Python 3.12+ · `uv` | 现代化高速依赖管理与全异步运行 |
| **Bot 接入** | `aiogram 3.17+` · `Telethon 1.38+`（可选） | 多 Bot 轮询、429 退避重试、可选 MTProto 旁路监听 |
| **数据与检索** | PostgreSQL 18 (`pgvector`, `pg_textsearch`, `pg_bigm`) + `jieba` | 结构化消息存储、HNSW 向量索引、本地中文分词 + BM25 排序、2-gram 复合索引、递归 CTE |
| **缓存与总线** | Redis 7.2+ (AOF + Stream) | 毫秒级消息缓冲、阻塞连接池、多 Bot 原子选举与流控计数 |
| **数据访问** | SQLAlchemy 2.0 (AsyncIO) · `asyncpg` · Alembic | 异步仓储分层与平滑数据库版本迁移 |
| **AI 与多模态** | `httpx` 原生多协议适配器 · `Pillow` | 支持 OpenAI 兼容 / Anthropic 原生 / Gemini 原生对话与 `/models` 拉取、Embedding 直连、多厂商 Rerank 容错、视觉压缩与 TTS 语音合成 |
| **外部搜索** | `tavily-python` · `ddgs` | Tavily 专业搜索与 DuckDuckGo 免 Key 自动降级 |
| **MCP 服务** | `mcp` · `starlette` · `uvicorn` | Streamable HTTP 只读工具服务与单人 Telegram OTP OAuth 2.1 |
| **排版与安全** | `markdown-it-py` · `cryptography` | Telegram 规范 HTML 渲染切分、Fernet (AES-128 + HMAC) 密钥加密 |

<details>
<summary>📂 <b>点击展开项目目录结构</b></summary>

```text
Chimey/
├── pyproject.toml                     # uv 项目依赖与 Ruff / Pytest 配置
├── deploy.sh                          # 双语一键引导配置、部署与运维入口脚本（支持 curl | bash 与本地运行）
├── Dockerfile                         # 生产容器镜像构建文件
├── docker-compose.example.yml         # Docker Compose 一键编排模板（含历史导入工具容器）
├── .env.example                       # 启动基础设施环境变量模板
├── alembic.ini & alembic/             # Alembic 异步数据库迁移脚本
├── templates/                         # 随仓库提交的双语示例配置模板（人设、TTS 音色、LLM/检索厂商预设）
│   ├── personas.json                  # 一键导入示例预设人设
│   ├── tts_presets.json               # TTS 厂商预设与示例音色
│   ├── llm_providers.json             # 常见 LLM 厂商预设
│   └── retrieval_providers.json       # Embedding / Rerank 厂商接入向导模板
├── docker/
│   ├── entrypoint.sh                  # 容器入口（自动迁移、轮转日志分流、优雅退出）
│   └── log_rotator.py                 # 纯标准库运行期日志轮转分流器（按天 + 体积上限 + 自动清理）
├── docs/
│   ├── assets/                        # 项目 Logo 与界面预览截图
│   ├── specs/                         # 系统架构、消息深链、主动搭话、多模态、计费与多 Bot 规范
│   └── plans/                         # 功能演进设计计划（含 TTS 语音生成）
├── scripts/                           # 生产级运维、部署模块与离线数据工具
│   ├── deploy/                        # deploy.sh 模块化组件（i18n、向导、校验、依赖安装、Docker/uv 运维、预检）
│   ├── import_history_json.py         # Telegram Desktop 导出 JSON 历史入库与分块（支持断点续传）
│   ├── rebuild_embedding_dimension.py # 重建 dialogue_chunks.embedding 向量列维度与 HNSW 索引
│   └── build_vega_stage1_dataset.py   # Vega Stage 1 离线抽样、教师标注与分层时序切分入口
├── sidecars/vega/                     # 可选本地自建 /v1/systemone Sidecar（基于 vegaml）
├── src/
│   ├── assets/fonts/                  # 内置精简子集思源黑体（Noto Sans SC Regular/Bold，SIL OFL 1.1）
│   ├── config.py                      # pydantic-settings 启动基础设施配置
│   ├── main.py                        # 主程序入口（BotManager 多实例与后台 Worker 生命周期守护）
│   ├── i18n/                          # 轻量内建国际化引擎（zh-CN / en 词条与多级语言解析）
│   ├── mcp/                           # Streamable HTTP MCP Server、7 个只读工具与 Telegram OTP OAuth 2.1
│   ├── bot/
│   │   ├── manager.py                 # 纯 .env 驱动的多 Bot 实例管理与身份缓存
│   │   ├── commands.py                # 群组 / 私聊 / 超管多语言快捷命令菜单动态注册
│   │   ├── dispatcher.py              # aiogram Dispatcher 装配
│   │   ├── states.py                  # FSM 对话与参数输入状态机
│   │   ├── filters/                   # 超管鉴权与群聊唤醒过滤
│   │   ├── handlers/
│   │   │   ├── chat.py                # 核心问答、空消息短路、负反馈识别、视觉与语音交付
│   │   │   ├── persona.py             # 群内 /persona 预设人设查看与群管切换
│   │   │   ├── user_memory.py         # /memory 私聊个人记忆与隐私自管面板
│   │   │   ├── group_memory.py        # /groupmemory 群公共常识管理
│   │   │   ├── report.py              # /report 群内零成本统计卡片即时生成命令
│   │   │   └── admin/                 # 超管私聊控制台（全局配置、供应商/模型、用户记忆、定时报告、TTS、人设、流控、主动、多Bot、MCP、代理问答）
│   │   ├── middlewares/               # Redis Stream 快轨写入与 Update 追踪日志
│   │   ├── request_middlewares/       # Telegram 429 Flood Retry 请求中间件
│   │   └── utils/                     # 群状态与 Bot 竞选、图片处理、流控、HTML 渲染、语音单气泡交付
│   ├── db/
│   │   ├── models.py & *_models.py    # SQLAlchemy 声明式实体模型（含 TTS、用户/群记忆与定时报告配置）
│   │   ├── session.py & redis.py      # 异步 DB 连接池与 Redis 阻塞连接池
│   │   └── repositories/              # DAL 数据访问仓储（user/chat/message/chunk/user_memory/group_memory/report/llm/persona/tts/mcp_oauth/system_config）
│   ├── services/
│   │   ├── agent.py & agent_prompt.py # Bounded ReAct 智能体核心与 Prompt Cache 友好提示词
│   │   ├── llm/                       # 原生 httpx 多协议 LLM 客户端（openai_compat / anthropic / gemini）
│   │   ├── templates.py               # 本地 templates/*.json 双语预设模板统一加载器
│   │   ├── global_config*.py          # 全局配置中心 Schema 与进程内内存缓存
│   │   ├── llm_config.py & billing.py # LLM 角色解析、Fernet 加解密与 Credits 计费结算
│   │   ├── memory.py & search.py      # 工作记忆、Reply 树、两阶段混合检索与 Rerank
│   │   ├── user_memory/               # 群内隔离用户语义记忆与群公共常识服务、安全护栏、热注入与后台提炼器
│   │   ├── report/                    # 零成本群聊日/周/月报周期计算、热词提取、SQL 聚合、Pillow 卡片渲染与统一投递
│   │   ├── embedding.py & rerank.py   # Embedding 直连维度校验与多厂商容错 Rerank 服务
│   │   ├── vision.py & persona.py     # 多模态视觉适配与预设人设解析
│   │   ├── tts/                       # 可扩展 TTS 语音合成服务、情绪标签解析与双阈值判定
│   │   ├── proactive/                 # 主动搭话雷达、System-One 客户端、打分器与负反馈状态管理
│   │   └── tools/                     # Agent Tool Schema、沙箱派发、历史检索、用户记忆与 Web Search
│   ├── userbot/listener.py            # 可选 Telethon MTProto 旁路监听
│   ├── utils/                         # 加密、时区守卫、耗时统计、Stream 工具
│   └── workers/                       # IngestionWorker / ChunkerWorker / EmbeddingWorker / ProactiveWorker / UserMemoryWorker / ReportWorker 常驻进程
└── tests/                             # 650+ 自动化单元与集成测试用例
```

</details>

---

## 📦 实用工具与历史数据管理

`scripts/` 目录提供生产级数据导入、分块刷新与离线数据集构建工具：

### 1. Telegram Desktop 历史聊天记录导入 (`import_history_json.py`)

支持直接读取 Telegram Desktop 导出的 `result.json`，将存量群史快速导入 Chimey。脚本内置 Checkpoint **断点续传**（随时 `Ctrl+C` 或 `docker stop` 安全暂停，下次执行相同命令自动续跑），且**默认执行纯本地极速入库与纯文本分块（秒级完成、零 API 费用、BM25 检索立即可用）**。

#### 第一步：从 Telegram Desktop 导出 `result.json`
1. 在电脑端打开 **Telegram Desktop**，进入目标群组；
2. 点击右上角 **「⋮」更多菜单** ➔ **Export chat history（导出聊天记录）**；
3. **Format（格式）** 务必选择 **`Machine-readable JSON`**；
4. **强烈建议取消勾选** Photos / Video files / Voice messages / Files 等媒体下载项（仅导出文本与富媒体元数据即可，导出极快且体积小）；
5. 导出完成后在输出目录找到 `result.json`。

#### 第二步：放置导出文件到 `./data/`
将导出的 `result.json` 复制到项目根目录下的 `./data/`（例如 `./data/result.json`；Docker Compose 默认将宿主机 `./data` 挂载到容器内 `/app/data`）。

#### 第三步：执行导入脚本

**方式 A：Docker Compose 部署（推荐，使用内置 `tools` profile）**
```bash
# 标准全量导入（原始消息落库 + 纯本地 BM25 分块，自动激活群组）
docker compose -f docker-compose.example.yml --profile tools run --rm importer /app/data/result.json

# 若需在导入时同步批量生成向量（前提：已在控制台配好 Embedding 模型与地址）
docker compose -f docker-compose.example.yml --profile tools run --rm importer /app/data/result.json --with-embedding

# 若导出 JSON 推导的群 ID 与实际超级群 ID 不一致，可显式指定 --chat-id
docker compose -f docker-compose.example.yml --profile tools run --rm importer /app/data/result.json --chat-id -1001234567890
```

**方式 B：本地源码运行 (`uv`)**
```bash
# 标准全量导入（原始消息落库 + 纯本地 BM25 分块）
uv run python scripts/import_history_json.py data/result.json

# 仅入库原始消息不立即分块（后续由常驻 ChunkerWorker 后台分块）
uv run python scripts/import_history_json.py data/result.json --no-chunk

# 仅对数据库中未分块的历史消息补齐分块
uv run python scripts/import_history_json.py --only-chunk --chat-id -1001234567890
```

#### 第四步：常用参数速查与 Embedding 联动说明

| 参数 | 说明 |
| :--- | :--- |
| `--no-chunk` | 仅导入原始消息入库，跳过分块阶段 |
| `--only-chunk` | 跳过原始消息入库，直接对库中未分块消息（或 JSON）生成会话分块 |
| `--with-embedding` | 在分块阶段同步调用 Embedding API 生成向量（默认关闭，推荐交由后台限速补齐） |
| `--chat-id <ID>` | 手动指定目标群组 ID（例如 `-1001234567890`）；未填时自动从 JSON `id` 推导 |
| `--start-time <时间>` | 仅对指定时间之后的消息分块（如 `--start-time 2026-01-01`） |
| `--max-chunks <N>` | 限制本次最多生成 `N` 个分块（适合先小批量抽样验证） |
| `--no-activate` | 导入后不自动激活该群组（默认自动激活） |
| `--fresh` | 忽略 `./data/.checkpoint_*.json` 历史断点，从第 0 条重新执行 |

> 💡 **与 Embedding 开关的联动**：默认运行完成后，所有历史分块已写入 `dialogue_chunks`（`embedding=NULL`），**BM25 全文历史搜索立刻 100% 可用**。如果你在控制台「⚙️ 全局配置 ➔ 🧠 向量与检索」开启了 **Embedding 向量开关**，后台 `EmbeddingWorker` 会自动按时间**从新到旧**、在 `向量化最近天数窗口`（默认 90 天，可发送 `-` 设为全量）内小批量限速补齐存量向量，无需人工值守。

### 2. 重建向量列维度与 HNSW 索引 (`rebuild_embedding_dimension.py`)

如果部署后需要更换不同维度的 Embedding 模型（例如从 `1024` 维切换至 OpenAI `1536` 维），可先预演检查再安全重建列与索引（不会删除原始消息与纯文本 BM25 分块）：

```bash
uv run python scripts/rebuild_embedding_dimension.py --dimensions 1536 --dry-run
uv run python scripts/rebuild_embedding_dimension.py --dimensions 1536 --yes
```

重建完成后同步更新 `.env` 中的 `EMBEDDING_DIMENSIONS` 并**重启 Chimey 主服务**（刷新启动期缓存的数据库维度），开启 Embedding 开关后由后台 `EmbeddingWorker` 自动按新模型重新补齐向量。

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

项目包含 **650+ 自动化单元与集成测试用例**，覆盖流控与 Credits、用户与群记忆、零成本群聊报告卡片、视觉适配、TTS 情绪解析与交付、时区守卫、ReAct 工具调度、预设人设、主动搭话、MCP OAuth 与国际化：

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
- [用户语义记忆与群公共常识设计规格](docs/specs/2026-12-27-user-memory-design-spec.md)
- [Vega System-One Sidecar 部署与调优指南](sidecars/vega/README.md)

---

## 🙏 致谢

感谢 [LINUX DO](https://linux.do/) 社区提供的开放、真诚的技术交流氛围，以及社区佬友们在灵感启发、体验反馈与使用讨论中的宝贵支持。

---

## 📄 License

本项目采用 [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE) 开源协议。

Copyright (C) 2024-2026 Code2qing. All rights reserved.
