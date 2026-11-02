# MemoFlow 动态模型供应商体系与每日 Token 积分限额技术设计方案

> **文档状态**：已对齐需求 / 待开发  
> **创建日期**：2026-11-02  
> **涉及模块**：配置系统 (`src/config.py`)、数据库模型与迁移 (`src/db/models.py`, `alembic/`)、LLM 供应商与路由服务 (`src/services/llm_config.py`)、视觉服务 (`src/services/vision.py`)、主动交互打分器 (`src/services/proactive/scorer.py`)、Agent 核心调度 (`src/services/agent.py`)、流控与积分账本 (`src/bot/utils/throttler.py`)、群聊处理器 (`src/bot/handlers/chat.py`)、超管私聊控制台 (`src/bot/handlers/admin/`)

---

## 1. 背景与核心痛点

### 1.1 现有 LLM 配置方式的痛点
1. **配置割裂且高度冗余**：
   - 全局配置散落在 `.env` 文件中（`LLM_MODEL`、`PROACTIVE_LLM_*`、`VISION_*` 等 10 余个环境变量），修改必须重启进程；
   - 单群独立配置（`chat_llm_configs` 表）将主模型、视觉模型、打分模型各自绑定了一套 `(model, api_key_enc, api_base)`，超管在私聊面板中需要逐项手填多达 13 个字段。当多个群组或多个角色复用同一家模型供应商（如 DeepSeek、SiliconFlow、OpenRouter）时，API Key 与 Base URL 需要重复粘贴十几次，轮换密钥极其繁琐。
2. **模型能力靠正则硬编码猜测**：
   - `src/services/vision.py` 依赖 `MULTIMODAL_MODEL_PATTERNS` 正则表达式猜测模型是否支持多模态看图，并且需要用户理解 `vision_mode (auto / direct / adapter)` 的复杂组合逻辑；
   - 模型是否支持思考/推理档位（`reasoning_effort`）缺乏元数据约束，向不支持该参数的模型传入 `reasoning_effort` 容易引发上游 API 400 报错。

### 1.2 现有群组问答限额方式的痛点
1. **按“次数”限额无法反映真实算力成本**：
   - 目前群组流控采用“24 小时滑动窗口问答次数上限（默认 60 次）”。然而一次触发了 3 轮工具调用 + 多模态看图的深度问答，与一次简单的单轮短文本问答，Token 成本可能相差数十倍；不同单价的模型（如轻量模型 vs 旗舰推理模型）成本也完全不同。
2. **群友对配额消耗与余量无感知**：
   - 群友提问后只能看到回答内容，无法获知单次问答消耗了多少额度、群内今日还剩多少可用额度，直到突然触发限流拦截。

---

## 2. 核心设计决策（已拍板口径）

1. **彻底移除配置文件中的生成式 LLM 配置项**：
   - 从 `.env` 与 `src/config.py` 中彻底移除 `LLM_MODEL`、`LLM_API_BASE`、`LLM_API_KEY`、`LLM_REASONING_EFFORT`、`PROACTIVE_LLM_*`、`VISION_MODE`、`VISION_MODEL`、`VISION_API_BASE`、`VISION_API_KEY`；
   - 所有生成式大模型（主模型、主动交互打分模型、多模态视觉模型）统一由超级管理员在机器人私聊控制台中动态配置并持久化至 PostgreSQL；
   - 底层检索基础设施（`EMBEDDING_*` 与 `RERANK_*`）因与向量表物理维度 `Vector(1024)` 强绑定，继续保留在 `.env` 中。
2. **三层模型架构（供应商 Provider ➔ 模型 Model ➔ 角色绑定 Binding）**：
   - **供应商（Provider）**：集中管理 `名称`、`API Base`、`API Key（加密存储）`、`协议前缀`；
   - **模型（Model）**：归属于特定供应商，集中维护 `模型标识`、`能力标签（是否支持多模态、是否支持推理档位）` 以及 `Token 积分单价（常规输入价 / 缓存命中输入价 / 输出价）`；
   - **角色槽位绑定（Global & Per-Chat）**：全局默认配置与单群独立配置均通过内联按钮直接从模型池中点选绑定【主模型】【打分模型】【视觉模型】，彻底告别手填 URL 与 Key。
3. **每日零点重置的 Token 积分（Credits）限额体系**：
   - **区分缓存命中单价**：模型支持配置 `常规输入单价`、`缓存命中输入单价`、`输出单价`（单位：积分 / 百万 Tokens）；
   - **按群时区每日零点重置**：额度周期不再使用滚动 24 小时窗口，改为严格按照各群配置的本地时区（`chat.timezone`）**每日 `00:00:00` 自动满额重置**；
   - **计费范围边界**：
     - **计入限额**：群友在群内主动触发的问答（`/ask`、`@机器人`、回复机器人消息），包含该次回答链路上的视觉转写调用（Adapter 模式）与多轮 ReAct 主模型调用；
     - **不计入限额**：主动讨论（Proactive Chat）后台守护进程的意愿打分（Stage 3）与主动插话生成（Stage 4）**不计入**群每日积分限额；超管私聊代理会话（`/chat`）同样不扣减目标群积分限额；
   - **消息尾部展示与防记忆污染**：
     - 仅在群聊**被动回答**发出的消息末尾展示本次消耗积分与今日剩余额度（主动插话消息**不带**积分尾巴）；
     - 推入 Redis Stream 持久化至数据库历史记忆的机器人发言内容，**必须剥离积分统计尾巴**，防止 LLM 在后续对话中模仿输出伪造的积分信息。

---

## 3. 系统架构与数据模型设计

### 3.1 架构分层拓扑图

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                     超级管理员私聊控制台 (Telegram UI)                    │
│  [🌐 模型与供应商管理]                           [📋 群组管理 -> 🤖 LLM]  │
└───────────┬───────────────────────────────┬──────────────────┬──────────┘
            │ 维护供应商与模型元数据          │ 点选全局默认绑定   │ 点选单群覆盖绑定
            ▼                               ▼                  ▼
┌───────────────────────┐       ┌─────────────────────────────────────────┐
│  1. 供应商与模型注册池  │       │           2. 角色槽位路由绑定层           │
│                       │       │                                         │
│  [llm_providers]      │       │  [global_llm_routing] (全局默认槽位)      │
│   ├─ id, name         │◄──────┤   ├─ main_model_id + reasoning_effort   │
│   ├─ api_base         │       │   ├─ scorer_model_id + reasoning_effort │
│   └─ api_key_enc      │       │   └─ vision_model_id                    │
│          │ 1:N        │       │                   ▲                     │
│          ▼            │       │                   │ 未配置项自动回退继承   │
│  [llm_models]         │       │  [chat_llm_configs] (单群覆盖槽位)        │
│   ├─ id, model_key    │◄──────┤   ├─ chat_id                            │
│   ├─ supports_vision  │       │   ├─ main_model_id + reasoning_effort   │
│   ├─ supports_reason  │       │   ├─ scorer_model_id + reasoning_effort │
│   ├─ input_price_1m   │       │   └─ vision_model_id                    │
│   ├─ cache_price_1m   │       └─────────────────────────────────────────┘
│   └─ output_price_1m  │
└───────────────────────┘
```

### 3.2 数据库表结构设计 (`src/db/models.py`)

#### 3.2.1 模型供应商表 (`llm_providers`)

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `id` | `Integer` | PK, Autoincrement | 供应商唯一主键 |
| `name` | `String(64)` | Unique, Not Null | 供应商显示名称（如 `DeepSeek`、`SiliconFlow`） |
| `api_base` | `String(256)` | Not Null | OpenAI 兼容协议接口地址（如 `https://api.deepseek.com/v1`） |
| `api_key_enc` | `Text` | Not Null | 经 `LLM_CONFIG_ENCRYPTION_KEY` Fernet 加密后的 API Key |
| `created_at` | `DateTime(tz)` | Server Default `now()` | 创建时间 |
| `updated_at` | `DateTime(tz)` | On Update `now()` | 更新时间 |

#### 3.2.2 模型注册与定价能力表 (`llm_models`)

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `id` | `Integer` | PK, Autoincrement | 模型唯一主键 |
| `provider_id` | `Integer` | FK `llm_providers.id` (`CASCADE`), Not Null | 所属供应商 ID |
| `model_key` | `String(128)` | Not Null | 实际调用的模型标识符（如 `deepseek-chat`、`openai/gpt-5`） |
| `display_name` | `String(128)` | Not Null | 面板展示名称（如 `DeepSeek-V3`） |
| `supports_vision` | `Boolean` | Default `False`, Not Null | 是否原生支持多模态图片输入（`image_url`） |
| `supports_reasoning` | `Boolean` | Default `False`, Not Null | 是否支持配置思考档位（`low` / `medium` / `high`） |
| `input_price_per_m` | `Float` | Default `0.0`, Not Null | 常规输入（未命中缓存）每百万 Token 消耗积分 |
| `cached_input_price_per_m` | `Float` | Nullable | 缓存命中输入每百万 Token 消耗积分（`NULL` 表示与常规输入同价） |
| `output_price_per_m` | `Float` | Default `0.0`, Not Null | 输出（含思维链 Token）每百万 Token 消耗积分 |
| `created_at` | `DateTime(tz)` | Server Default `now()` | 创建时间 |
| `updated_at` | `DateTime(tz)` | On Update `now()` | 更新时间 |

- **唯一索引**：`UniqueConstraint("provider_id", "model_key", name="uq_llm_models_provider_key")`

#### 3.2.3 角色路由绑定表 (`chat_llm_configs`)
为了保持全局默认配置与单群配置在结构与代码逻辑上的高度统一（遵守 DRY 原则），`chat_llm_configs` 采用 `chat_id` 作为主键（移除对 `chats` 表的外键强约束，约定 **`chat_id = 0` 代表全局默认配置行**，真实群组 `chat_id` 代表单群覆盖配置行）：

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `chat_id` | `BigInteger` | PK | `0` = 全局默认配置；非 `0` = 对应 Telegram 群组 ID |
| `main_model_id` | `Integer` | FK `llm_models.id` (`SET NULL`), Nullable | 主问答模型 ID（单群为 `NULL` 时继承全局 `chat_id=0`） |
| `main_reasoning_effort` | `String(16)` | Nullable | 主模型思考档位：`low` / `medium` / `high` / `None`（关闭） |
| `scorer_model_id` | `Integer` | FK `llm_models.id` (`SET NULL`), Nullable | 主动交互打分模型 ID（`NULL` 时继承全局打分模型 ➔ 当前主模型） |
| `scorer_reasoning_effort` | `String(16)` | Nullable | 打分模型思考档位：`low` / `medium` / `high` / `None` |
| `vision_model_id` | `Integer` | FK `llm_models.id` (`SET NULL`), Nullable | 独立视觉转写模型 ID（`NULL` 时继承全局视觉模型） |
| `created_at` | `DateTime(tz)` | Server Default `now()` | 创建时间 |
| `updated_at` | `DateTime(tz)` | On Update `now()` | 更新时间 |

> **级联安全机制**：外键均采用 `ondelete="SET NULL"`。当某个模型或供应商被超管删除时，绑定了该模型的槽位自动置为 `NULL`（单群自动回退至全局默认，不会留下悬空脏指针）。

#### 3.2.4 群组表限额字段语义升级 (`chats`)
- `chats.agent_daily_limit`：类型由原先代表“24h 问答次数”的整数，升级为代表 **“每日积分额度上限”**（`Float`，默认值调整为 `1000.0` 积分；设为 `0` 表示禁用本群问答）。

#### 3.2.5 LLM Token 消耗与积分流水账本表 (`llm_usage_logs`)
将每次回答/调用的 Token 与积分消耗持久化至 PostgreSQL，作为全系统的**唯一真实账本来源（Single Source of Truth）**，彻底消除 Redis 重启丢账、双写不一致以及修改模型单价后历史账单失真的问题：

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `id` | `BigInteger` | PK, Autoincrement | 流水唯一主键 |
| `chat_id` | `BigInteger` | Not Null | 关联群组 ID |
| `user_id` | `BigInteger` | Nullable | 触发问答的用户 ID（后台主动任务可为触发者或 `NULL`） |
| `message_id` | `BigInteger` | Nullable | 关联的提问消息 ID |
| `scene` | `String(32)` | Not Null | 调用场景：`agent_chat`（群被动问答）/ `proactive_scorer`（主动打分）/ `proactive_chat`（主动插话）/ `admin_proxy`（超管代理） |
| `counts_toward_quota` | `Boolean` | Default `True`, Not Null | 是否计入群组每日积分限额（仅 `scene == 'agent_chat'` 为 `True`，其余后台/代理场景为 `False`） |
| `provider_name` | `String(64)` | Not Null | 供应商名称快照（防供应商删除后历史账单丢失来源） |
| `model_key` | `String(128)` | Not Null | 模型标识快照（如 `deepseek-chat`） |
| `prompt_tokens` | `Integer` | Default `0`, Not Null | 本次总输入 Token 数（含缓存命中部分） |
| `cached_tokens` | `Integer` | Default `0`, Not Null | 其中命中缓存的输入 Token 数 |
| `completion_tokens` | `Integer` | Default `0`, Not Null | 本次总输出 Token 数（含思维链） |
| `credits_cost` | `Float` | Default `0.0`, Not Null | 按调用时刻模型单价结算出的消耗积分 |
| `created_at` | `DateTime(tz)` | Server Default `now()`, Not Null | 记录创建时间（带时区 UTC 时间戳） |

- **核心复合索引**：
  `Index("idx_llm_usage_chat_quota_time", "chat_id", "counts_toward_quota", "created_at")`
  支撑按群查询当日零点以来已用积分（`< 1ms` 索引范围扫描聚合）及后台多维成本报表统计。

---

## 4. 模型路由解析与多模态自适应逻辑

### 4.1 角色槽位三级回退链 (`resolve_chat_llm_config`)

给定目标 `chat_id`，通过一次查询拉取 `chat_id IN (0, target_chat_id)` 的配置行及关联的 `LLMModel` + `LLMProvider`：

1. **主问答模型（Main Slot）**：
   - 优先取 `单群 main_model_id`；若未设置，取 `全局 (chat_id=0) main_model_id`；
   - 若全局也未设置主模型：抛出 `LLMNotConfiguredError("系统尚未配置默认主模型，请超级管理员在私聊控制台【🌐 模型与供应商】中完成配置。")`；
   - **思考档位生效规则**：仅当最终生效的 `main_model.supports_reasoning == True` 时，才读取对应层级的 `main_reasoning_effort`；若模型不支持思考档位，强制置为 `None`，绝不向 LiteLLM 透传该参数。

2. **主动交互打分模型（Scorer Slot）**：
   - 回退顺序：`单群 scorer_model_id` ➔ `全局 (chat_id=0) scorer_model_id` ➔ `当前群最终生效的 Main 模型`；
   - 思考档位同样受限于最终生效打分模型的 `supports_reasoning` 标志。

3. **多模态视觉路由（Vision Slot）—— 彻底自动化推导**：
   - 视觉模型回退顺序：`单群 vision_model_id` ➔ `全局 (chat_id=0) vision_model_id`；
   - 当用户消息包含图片时，系统根据**主模型的 `supports_vision` 属性**与**是否配置了独立视觉模型**自动决定视觉模式（无需用户再手动设置 `vision_mode`）：
     - **情形 A（配置了独立视觉转写模型，且该模型不同于主模型或主模型不支持多模态）**：走 **`adapter`（双模型转写）模式**，先调用该视觉模型生成 `<image_content>` 结构化描述，再送入主模型；
     - **情形 B（主模型自身 `supports_vision == True`，且未单独指定其他视觉转写模型）**：走 **`direct`（原生多模态直连）模式**，直接将图片 `image_url` 注入主模型上下文；
     - **情形 C（主模型 `supports_vision == False`，且全局/单群均未配置视觉模型）**：走 **`none`（优雅降级）模式**，向主模型注入纯文本无图系统提示，委婉告知用户当前模型不支持看图。

---

## 5. Token 积分计费、每日零点限额与防污染设计

### 5.1 单次 LLM 调用积分计算公式

定义统一计费纯函数 `calculate_llm_call_credits(usage, model_pricing) -> float`：

1. **Token 拆解**：
   - `prompt_tokens = int(usage.prompt_tokens or 0)`
   - `cached_tokens = min(int(cached_tokens or 0), prompt_tokens)`
   - `uncached_prompt_tokens = max(0, prompt_tokens - cached_tokens)`
   - `completion_tokens = int(usage.completion_tokens or 0)`（注：OpenAI / DeepSeek / LiteLLM 标准中，`completion_tokens` 已包含推理思维链 `reasoning_tokens`）
2. **有效单价（单位：积分 / 1,000,000 Tokens）**：
   - $P_{\text{in}} = \text{model.input\_price\_per\_m}$
   - $P_{\text{cache}} = \text{model.cached\_input\_price\_per\_m} \text{ if not None else } P_{\text{in}}$
   - $P_{\text{out}} = \text{model.output\_price\_per\_m}$
3. **消耗积分计算**：
   $$\text{Credits} = \frac{\text{uncached\_prompt\_tokens} \times P_{\text{in}} + \text{cached\_tokens} \times P_{\text{cache}} + \text{completion\_tokens} \times P_{\text{out}}}{1,000,000}$$

### 5.2 单次问答全链路成本聚合

一次完整的群聊被动问答可能涉及两类调用：
1. **前置视觉转写调用（若触发 `adapter` 模式）**：
   - `VisionService.describe_image()` 返回 `VisionResult(content_block: str, credits_cost: float, prompt_tokens: int, completion_tokens: int)`；
   - 若视觉调用第 1 次失败并触发了第 2 次重试，以实际成功产生 `usage` 的调用累计积分。
2. **Agent ReAct 循环与最终总结调用**：
   - 每轮 `litellm.acompletion` 调用后，按主模型定价计算该轮积分并累加；
   - `AgentService.chat()` 返回结构化对象 `AgentChatResult`：
     ```python
     @dataclass
     class AgentChatResult:
         content: str                  # 纯净的机器人回复正文（不含积分尾巴）
         total_credits: float          # 本次问答全链路总消耗积分（含视觉转写 + 主模型多轮）
         prompt_tokens: int            # 总输入 Token
         cached_tokens: int            # 缓存命中 Token
         completion_tokens: int        # 总输出 Token
     ```

### 5.3 基于数据库持久化账本 (`llm_usage_logs`) 与群时区零点重置

#### 5.3.1 为什么采用 PostgreSQL 账本表而非 Redis 计数？
1. **数据持久与审计可追溯**：Redis 重启或 TTL 过期不会导致额度账单丢失；每一次问答消耗的 Token 明细、所用供应商与模型快照、对应提问者与消息 ID 均永久可查。
2. **限额管控与真实全量成本兼得**：
   - 群友被动提问记录标记 `counts_toward_quota = True`，计入该群的每日积分限额；
   - 后台主动讨论（`proactive_scorer` / `proactive_chat`）与超管私聊代理（`admin_proxy`）同样可写入 `llm_usage_logs` 并标记 `counts_toward_quota = False`——**既严格做到不占用群友每日额度，又能让超管在后台看清主动讨论等后台任务的真实 Token 开销**。
3. **时区零点切换无定时任务依赖**：
   - 根据群组的 `chat.timezone`（如 `Asia/Shanghai`），实时计算该群今日零点时刻：
     ```python
     now_local = datetime.now(ZoneInfo(timezone_str))
     today_start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
     ```
   - 查询当日已用限额积分仅需一条命中复合索引 `idx_llm_usage_chat_quota_time` 的聚合 SQL（耗时 `< 1ms`）：
     ```sql
     SELECT COALESCE(SUM(credits_cost), 0.0)
     FROM llm_usage_logs
     WHERE chat_id = :chat_id
       AND counts_toward_quota = TRUE
       AND created_at >= :today_start_local;
     ```
   - 即使超管中途修改了群组时区，下一秒的额度计算也能立即按新时区的今日零点无缝生效，无需清理或迁移任何 Redis Key。

#### 5.3.2 准入预检（Pre-check）、并发边界与事后落库结算（Post-settlement）
1. **准入预检（`AgentExecutionGuard.__aenter__`）**：
   - Redis 仅负责高频瞬态控制：
     - ① 用户级 In-flight 互斥锁（防止同一用户上一问未结束就连发）；
     - ② 用户级滑动窗口频次限制（如 600s 内最多 5 次）；
     - ③ 群级并发信号量（默认同时最多 2 个问答）；
   - 第 ④ 步 **“今日剩余积分预检”** 直接查询数据库 `llm_usage_logs`：
     - 若 `daily_limit <= 0`：拒绝并提示 `本群今日问答额度已设为 0（已禁用问答）。`
     - 查询该群今日零点以来 `counts_toward_quota = True` 的累计消耗 `used_credits`；
     - 若 `used_credits >= daily_limit`：拒绝并提示：
       `本群今日积分额度已用尽（已用 {used_credits:.2f} / {daily_limit:g} 积分，每日 00:00 重置），请明日再试。`
     - 若 `used_credits < daily_limit`：放行本次问答。
   - **并发在途边界说明**：由于单次问答的具体 Token 消耗在 LLM 调用完成后才结算，当额度接近耗尽且多个用户同时发起提问时，信号量允许的最多 `agent_max_concurrency`（默认 2）个在途并发问答会共享准入预检并完成结算，最大超支上界为 `agent_max_concurrency × 单次问答成本`，事后展示给群友的剩余额度统一使用 `max(0.0, daily_limit - used)` 钳制为 `0.00`。
2. **事后落库结算（`record_llm_usage`）**：
   - 在 `handle_agent_chat`（群聊被动问答）完成生成后，向 `llm_usage_logs` 插入本次消耗流水（`scene="agent_chat"`, `counts_toward_quota=True`），并 `commit` 落库；
   - 计算当前剩余额度：`remaining_credits = max(0.0, daily_limit - (used_credits_before + total_credits))`（或直接重查当日 `SUM(credits_cost)` 获取并发安全的最新累计值）。
   - 主动讨论（`ProactiveWorker`）与超管代理对话（`proxy.py`）写入流水时设置 `counts_toward_quota=False`，完全不扣减群每日积分限额。

### 5.4 回复消息尾部展示与历史记忆防污染

1. **Telegram 端展示格式**：
   在 `handle_agent_chat` 中，拿到纯净回复文本并解析完 `msg:ID` 跳转链接后，构造带积分尾巴的展示文本：
   ```markdown
   {reply_content}

   > ⚡ 本次消耗 `{cost_str}` 积分（`{tokens_str}` Tokens） ｜ 今日剩余 `{rem_str} / {limit_str}`
   ```
   *（注：数值格式化采用智能精度——通常保留 2 位小数如 `3.42`；若单次消耗极小 `< 0.01` 且 `> 0`，则展示为 `<0.01` 或保留 4 位有效小数，避免显示为 `0.00`）*
   - 若回答因超长（> 4096 字符）被 `safe_send_message` 切分为多条消息发送，积分尾巴因位于文本末尾，自然且仅会出现在最后一条消息底部。

2. **历史记忆入库剥离（防污染核心防线）**：
   - 当 `safe_send_message` 发送完成后，推入 `push_message_to_stream` 进行数据库持久化时，将最后一条消息的文本替换为**拼接积分尾巴前的纯净文本 `reply_content`**；
   - 这样存入 `messages` 表以及后续由 `ChunkerWorker` 聚合生成的 `dialogue_chunks` 向量块中，100% 只有纯粹的对话内容，LLM 在上下文中绝不会看到或模仿 `> ⚡ 本次消耗...` 格式。

---

## 6. 超级管理员私聊控制台交互设计

### 6.1 控制台顶层菜单 (`/start`)
在原有的「📋 群组管理」和「💬 代理对话」基础上，新增 **「🌐 模型与供应商」** 核心入口：

```text
👑 超级管理员控制台 (Memoflow)

[ 📋 群组管理 ]
[ 🌐 模型与供应商 ]
[ 💬 代理对话 ]
```

### 6.2 「🌐 模型与供应商」面板结构

进入 `adm:llmhub` 面板后，直观展示当前全局默认绑定状态与供应商/模型管理入口：

```text
🌐 模型与供应商管理

📌 全局默认角色绑定：
- 主问答模型：DeepSeek / DeepSeek-V3 (思考: 关闭)
- 意愿打分模型：SiliconFlow / Qwen2.5-7B (思考: 关闭)
- 视觉转写模型：跟随主模型 / 未配置

📦 已注册供应商：2 个 ｜ 模型总数：4 个
```

**内联按钮布局**：
- `[ 🎯 设置全局主模型 ]` `[ 🎯 设置全局打分模型 ]`
- `[ 🎯 设置全局视觉模型 ]` `[ 🧠 全局主模型思考档位 ]`
- `[ 🏢 供应商与模型列表 (2) ]` `[ ➕ 新增供应商 ]`
- `[ 🔙 返回控制台 ]`

#### 6.2.1 供应商管理流程 (`adm:prov:*`)
1. **新增供应商**：引导输入（或分步填写）`供应商名称`、`API Base`、`API Key`（Key 消息发完立即自动删除），保存落库。
2. **供应商详情页**：
   - 展示供应商名称、`API Base`、掩码后的 `API Key`（如 `sk-a…8f91`）及旗下已注册的模型列表；
   - 操作按钮：
     - 点击旗下任意模型 ➔ 进入【模型详情与编辑页】；
     - `[ ➕ 添加模型 ]`
     - `[ 🔑 更换 API Key ]` `[ 🌐 修改 API Base ]`
     - `[ 🗑️ 删除供应商 ]`（二次确认提示，删除后级联清理旗下模型并自动解绑相关槽位）。

#### 6.2.2 模型管理流程 (`adm:mdl:*`)
在某个供应商下点击 `[ ➕ 添加模型 ]` 或点击已有模型进入【模型配置页】：
- **展示与可编辑属性**：
  - `模型标识 (model_key)`：如 `deepseek-chat`
  - `显示名称 (display_name)`：如 `DeepSeek-V3`
  - `原生多模态看图 (supports_vision)`：一键切换 `🟢 支持` / `🔴 不支持`
  - `支持思考档位 (supports_reasoning)`：一键切换 `🟢 支持` / `🔴 不支持`
  - `常规输入单价`：`X 积分 / 1M Tokens`
  - `缓存输入单价`：`Y 积分 / 1M Tokens`（未填显示“同常规输入价”）
  - `输出单价`：`Z 积分 / 1M Tokens`
- **操作按钮**：
  - `[ ✏️ 修改模型标识/名称 ]`
  - `[ 👁️ 多模态: 🟢支持 ]` `[ 🧠 思考档位: 🔴不支持 ]`（点击直接 Toggle 切换！）
  - `[ 💰 设置输入价 ]` `[ 💰 设置缓存价 ]` `[ 💰 设置输出价 ]`
  - `[ 🔌 连通性测试 ]`（发起 1 token `ping` 调用验证该供应商 Key + Base + Model 是否连通）
  - `[ 🗑️ 删除模型 ]` `[ 🔙 返回供应商 ]`

### 6.3 单群「🤖 LLM 配置」面板改造 (`adm:llmmenu:{chat_id}`)

彻底废除原先复杂的 13 项草稿手填模式，改为**零输入的点选绑定面板**：

```text
🤖 群组 LLM 角色配置
群组：测试群 (-100123456)

- 主问答模型：🌐 跟随全局 (DeepSeek / DeepSeek-V3)
- 主模型思考档位：关闭
- 意愿打分模型：🎯 指定 (SiliconFlow / Qwen2.5-7B)
- 打分思考档位：关闭
- 视觉转写模型：🌐 跟随全局
```

**内联按钮布局**：
- `[ 🤖 选择主模型 ]` `[ 🧠 主模型思考档位 ]`
- `[ ⚡ 选择打分模型 ]` `[ 🧠 打分思考档位 ]`
- `[ 👁️ 选择视觉模型 ]`
- `[ 🧹 全部恢复跟随全局默认 ]`
- `[ 🔙 返回群组设置 ]`

点击 `[ 🤖 选择主模型 ]` 时，直接列出所有已注册的模型按钮（如 `[ DeepSeek / DeepSeek-V3 ]`、`[ OpenAI / GPT-5 ]`）以及顶部 `[ 🌐 跟随全局默认 ]`，**点击即刻生效**！

### 6.4 单群「🚦 问答流控」面板更新 (`adm:flowmenu:{chat_id}`)
- 将原 `24h 问答上限（次数）` 更新为 **`每日积分限额`**（支持输入正数如 `500`、`1000.5`，输入 `0` 禁用本群问答）；
- 群组设置主页实时展示：`并发 0/2 / 今日积分 已用 18.40 / 1000（每日 00:00 重置）`。

---

## 7. 模块职责划分与代码结构规划

严格遵循项目代码规范（单一职责、单函数核心代码 $\le 30$ 行、单文件 $\le 300\sim400$ 行）：

| 模块路径 | 核心职责与变更说明 |
| :--- | :--- |
| `src/config.py` | 移除 `LLM_MODEL`、`LLM_API_BASE`、`LLM_API_KEY`、`LLM_REASONING_EFFORT`、`PROACTIVE_LLM_*`、`VISION_MODE`、`VISION_MODEL`、`VISION_API_BASE`、`VISION_API_KEY` |
| `src/db/models.py` | 新增 `LLMProvider`、`LLMModel`、`LLMUsageLog` 实体；重构 `ChatLLMConfig` 为外键绑定结构；`Chat.agent_daily_limit` 升级为 `Float`（默认 `1000.0`） |
| `alembic/versions/0011_*.py` | 创建 `llm_providers`、`llm_models`、`llm_usage_logs` 表，重建 `chat_llm_configs` 表，迁移 `chats.agent_daily_limit` 类型为 `DOUBLE PRECISION` |
| `src/db/repositories/llm.py` | **新增独立仓储**：负责 `LLMProvider`、`LLMModel`、`ChatLLMConfig (含全局 chat_id=0)` 及 `LLMUsageLog` 账本聚合/写入操作 |
| `src/services/billing.py` | **新增独立计费模块**：封装 `ModelPricing`、`UsageCost`、Token 积分公式换算、群时区今日零点换算、积分尾巴格式化与剥离纯函数 |
| `src/services/llm_config.py` | 重构为基于 `LLMRepository` 的三级回退解析器（`resolve_chat_llm_config`），输出携带 `ModelPricing` 与能力元数据的 `ResolvedLLMConfig` |
| `src/services/vision.py` | 移除正则 `MULTIMODAL_MODEL_PATTERNS`；`VisionService.describe_image` 返回包含 `usage` / `credits` 的结果结构 |
| `src/services/agent.py` | `AgentService.chat` 汇总视觉转写与多轮 ReAct 的 Token 消耗，按模型定价计算并返回 `AgentChatResult`（含各次调用明细） |
| `src/bot/utils/throttler.py` | 群级限额升级为基于数据库 `llm_usage_logs` 的群时区今日零点积分预检（Redis 仅保留并发信号量与个人短时防刷） |
| `src/bot/handlers/chat.py` | 群聊被动问答完成后将消耗流水写入 `llm_usage_logs` 并查询最新剩余额度，发送带积分尾巴的消息，并将剥离尾巴后的纯净文本推入 Redis Stream |
| `src/bot/handlers/admin/providers.py` | **新增**：超管私聊控制台「🌐 模型与供应商」及全局默认角色绑定的回调与输入处理器 |
| `src/bot/handlers/admin/llmconfig.py` | 重构为单群角色槽位点选绑定与思考档位切换处理器 |

---

## 8. 边界条件与异常防御策略

| 边界/异常场景 | 防御与处理策略 |
| :--- | :--- |
| **全新部署尚未配置任何供应商/模型** | 群内触发问答时捕获 `LLMNotConfiguredError`，友好回复：“⚠️ 系统尚未配置默认大模型，请联系超级管理员在私聊控制台完成配置。”；后台 `ProactiveWorker` 静默跳过不报错 |
| **未配置 `LLM_CONFIG_ENCRYPTION_KEY`** | 超管在控制台新增供应商输入 API Key 时立即拦截并提示生成与配置 `LLM_CONFIG_ENCRYPTION_KEY` 的命令 |
| **模型单价配置为 `0`** | 允许配置为 `0`（如本地免费部署的 Ollama/vLLM 模型），此时消耗积分为 `0.00`，仍正常展示消耗 `0.00` 与剩余额度 |
| **上游 API 未返回 `usage` 字段** | 防御性判空，Token 数按 `0` 处理，不抛异常、不中断正常回复 |
| **单次长问答消耗超过当日剩余积分** | 准入预检只要当日 `已用 < 限额` 即放行本次提问；事后记账真实累加，展示给群友的“今日剩余”使用 `max(0.0, limit - used)` 钳制为 `0.00`，不会出现负数余额 |
| **模型被删除时已有群绑定了该模型** | 数据库外键 `ondelete="SET NULL"` 自动将该槽位置空，无缝回退至全局默认配置 |
