# Chimey（MemoFlow）用户记忆与群公共常识功能技术设计方案

> **文档状态**：已对齐方案 / 实施中（Phase 1 + Phase 2 + Phase 3 全量实施）  
> **创建日期**：2026-12-27  
> **涉及模块**：
> - 数据模型与迁移：`src/db/user_memory_models.py` (新增), `src/db/models.py`, `alembic/versions/0006_add_user_memory.py` (新增)
> - 仓储层：`src/db/repositories/user_memory.py` (新增), `src/db/repositories/group_memory.py` (新增), `src/db/repositories/message.py`, `src/db/repositories/llm.py`, `src/db/repositories/chat.py`
> - 核心服务层：`src/services/user_memory/` (`constants.py`, `guard.py`, `formatter.py`, `service.py`, `extractor.py`)
> - Agent 与检索链：`src/services/memory.py`, `src/utils/formatting.py`, `src/services/agent.py`, `src/services/agent_prompt.py`, `src/services/tools/user_memory.py` (新增), `src/services/tools/schemas.py`, `src/services/tools/dispatcher.py`
> - 后台与主动搭话：`src/workers/user_memory_worker.py` (新增), `src/workers/proactive_worker.py`, `src/main.py`
> - 模型与全局配置：`src/services/llm_types.py`, `src/services/llm_config.py`, `src/services/global_config_specs.py`, `src/services/global_config_schema.py`
> - Bot 交互、超管面板与双语：`src/bot/handlers/user_memory.py` (新增), `src/bot/handlers/user_memory_panel.py` (新增), `src/bot/handlers/group_memory.py` (新增), `src/bot/handlers/admin/user_memory.py` (新增), `src/bot/handlers/admin/user_memory_keyboards.py` (新增), `src/bot/handlers/admin/entry.py`, `src/bot/handlers/admin/chat_menu_keyboards.py`, `src/bot/handlers/admin/llmconfig.py`, `src/bot/handlers/admin/llm_keyboards.py`, `src/bot/commands.py`, `src/i18n/locales/*/user_memory.json` (新增)
> - MCP Server：`src/mcp/tools.py`

---

## 1. 设计目标与核心边界

在 Chimey 现有的**工作记忆**（最近流水 + Reply 引用树）与**群聊情景记忆**（`messages` + `dialogue_chunks` 混合检索）之上，引入第三层记忆——**群内隔离的用户语义画像与群公共常识记忆**。

### 核心架构铁律

1. **严格群内隔离 `(chat_id, user_id)`**：A 群的个人画像与偏好绝不跨群泄露至 B 群。
2. **绝不破坏 Prompt Cache**：`system_prompt` 保持 100% 群级静态前缀；用户热记忆与群公共常识均注入至动态区（`recent_context` 之后、`<runtime_clock>` 之前），并以 `<untrusted_user_memory>` / `<untrusted_group_memory>` 隔离包裹。
3. **默认零后台常驻开销**：主力启用档 `interactive` 通过对话内顺手提炼覆盖当前提问、工作记忆窗口以及工具调用翻出的历史消息；高耗 Token 的全群后台扫描 `auto_background` 作为默认关闭的可选高配档。
4. **确定性防造谣、防倒流与防污染**：
   - `explicit` 写入与 `delete_user_memory` 永远锁死当前发言人本人 `current_sender_user_id`；
   - `inferred` 隐式写入放开给本轮曝光上下文（`observed_message_ids`，含近期流水 + 引用树 + 检索工具翻出的历史）中的非 Bot 群友，强制校验 **`user_id × source_message_id` 整数一致**、**`source_message_time` 不可倒流覆写新记忆**、**距今 > 30 天远期历史禁写 `status`**、**`(chat_id, source_message_id)` 幂等防重**、**保护 `explicit` 不被覆盖**、**尊重个人 Opt-out**；
   - LLM 展示层透出 `user_id` 时严格与 Embedding / Rerank 文本隔离（`format_chunk_messages(..., include_user_id=False)` 默认关闭），且严禁在可见回复中暴露原始 `user_id`。
5. **专注当下活跃画像**：用户记忆只维护每人每群的当下活跃画像（默认上限 30 条，不建向量索引、不做冗余的历史归档检索；历史溯源交由现有群聊检索工具负责）。
6. **用户知情与隐私可控**：群内 `/memory` 仅提供跳转 Bot 私聊的 Deep Link，绝不公屏打印明细；私聊面板支持查看、单条删除、清空、开关自动采集与记忆总开关。

---

## 2. 数据模型设计

### 2.1 新增表（`src/db/user_memory_models.py`）

1. **`user_memories`**：按 `(chat_id, user_id)` 隔离的原子化短事实（`content <= 200`）：
   - `category`: `preference`（P0 交互偏好）| `profile`（P1 稳定身份背景）| `fact`（P2 具体长期事实）| `status`（P2 短期近况，默认 30 天 TTL 自动过期）
   - `source_type`: `explicit` | `inferred`
   - `status`: `active` | `superseded` | `expired` | `deleted`
   - `confidence`: `0.0 ~ 1.0`
   - `source_message_id` & `source_message_time`: 证据消息锚点与时间戳（直接取 `messages.created_at`）
   - `expires_at`: 短期 `status` 过期时间
   - 索引：`idx_user_memories_chat_user_active`（部分索引 `WHERE status = 'active'`）、`idx_user_memories_chat_source_msg`、`idx_user_memories_expires_at`
2. **`user_memory_settings`**：联合主键 `(chat_id, user_id)`，存储 `memory_enabled`（总开关）与 `auto_extract_enabled`（自动/隐式提炼开关）。
3. **`chat_memory_cursors`**：主键 `chat_id`，记录后台 `UserMemoryWorker` 消费 `dialogue_chunks` 的游标 `last_processed_chunk_id`、最近运行时间与群本地日期维度每日批次计数。
4. **`group_memories`**（Phase 3）：按 `chat_id` 隔离的群级公共常识（`category`: `lore` 黑话梗 | `rule` 群规约定 | `context` 群项目背景），`content <= 300`，由群主/具备 `can_change_info` 权限的群管/超管维护。

### 2.2 既有表扩展

- `chats`：新增 `user_memory_mode`（`off` | `explicit_only` | `interactive` | `auto_background`，默认 `off`）、`user_memory_max_items`（默认 `30`，5~60）、`user_memory_daily_extract_limit`（默认 `20`，>= 0）。
- `chat_llm_configs`：新增 `memory_model_id`（外键 `llm_models.id`，`ON DELETE SET NULL`），解析优先级：`chat.memory_model` → `global.memory_model` → `effective_scorer` → `main_model`。

---

## 3. 读写链路与 Agent 集成

### 3.1 热上下文注入（动态区，保住 Prompt Cache）

消息顺序：`system`（纯静态）→ `recent_context` → `<untrusted_group_memory>`（若有）+ `<untrusted_user_memory>`（若有）→ `<runtime_clock>` → 当前提问。

- **当前提问者**：最多 12 条（`explicit > preference > profile > status > fact`，同级 `updated_at DESC`）
- **被回复对象**：最多 5 条
- **近期活跃群友**：从 `recent_context` 补充最多 3 位非 Bot 成员，每人最多 4 条（便于模型识别已记录事实、减少重复调用并支持原地 `replace_memory_id`）
- **群公共常识**：最多 5 条（与存储上限一致，保证全量完整注入）
- **总字符预算硬上限**：用户记忆 1800 chars + 群常识 1500 chars

### 3.2 Agent 工具集

- `get_user_memory(user_id?, speaker_name?)`：只读，仅查本群，优先精确匹配 `user_id`，未给时经 `UserRepository.resolve_user_by_name` 历史别名消歧，遵守目标用户 `memory_enabled`。
- `save_user_memory(content, category, trigger, user_id?, source_message_id?, replace_memory_id?, expires_in_days?)`：
  - `trigger="explicit"`：强制绑定 `current_sender_user_id`，每轮最多 5 条；
  - `trigger="inferred"`：校验 `source_message_id in observed_message_ids`、非 Bot、`int(user_id) == int(msg.user_id)`、群模式允许隐式、目标用户未关闭自动采集、`(chat_id, source_message_id)` 幂等、单轮跨成员最多 3 条、保护 `explicit` 不被覆盖、时间顺序不可倒流、距今 > 30 天禁写 `status`。
- `delete_user_memory(memory_id?, keyword?)`：永远锁死 `current_sender_user_id`。
- 代理问答模式（`/chat`）默认只读，不挂载写工具，防止测试污染真实群记忆。

---

## 4. 后台异步提炼（Phase 2）与主动搭话联动

- `UserMemoryWorker` 作为常驻后台协程纳入 `src/main.py` 生命周期：
  - 定期批量将过期 `status` 记忆标记为 `expired`；
  - 扫描 `is_active=True` 且 `user_memory_mode='auto_background'` 且未超每日批次上限的群；
  - 从 `chat_memory_cursors.last_processed_chunk_id` 起按批次聚合最多 3 个新 chunk（~2500 chars），纯 Python 过滤 Bot / Opt-out / 占位符 / 极短语气词；
  - 调用 `effective_memory` 模型输出结构化 JSON Patch（`ADD / UPDATE / DELETE / NOOP`），过滤低于 `user_memory_min_confidence` 的条目、保护 `explicit`、校验 `source_message_time`；
  - 推进游标并将调用消耗记入 `llm_usage_logs(scene="user_memory_extract", counts_toward_quota=False)`。
- `ProactiveWorker` Stage 4：生成主动发言前自动加载目标发言人 Top 5 热记忆与本群公共常识传入 `agent_service.chat`（主动搭话默认不开放写工具或仅按群配置安全运行）。

---

## 5. 交互入口、管理面板与 MCP（Phase 3）

- **群友 `/memory`**：群内回复跳转私聊 Deep Link (`start=mem_<chat_id>`)；私聊展示分页记忆列表、单条删除、自动采集开关、记忆总开关、清空本群记忆（二次确认）。
- **群管 `/groupmemory`**：群内所有人可查看群公共常识；群主 / `can_change_info` 群管 / 超管可通过 `/groupmemory add [lore|rule|context] <内容>`、`/groupmemory del <ID>` 维护。
- **超管单群控制台 `🧠 记忆管理`**：切换 4 档模式、调整每人上限与每日提炼上限、查看统计、管理群公共常识、清空本群自动提炼记忆；LLM 槽位面板新增 `memory` 槽位；全局配置中心新增 `🧠 用户记忆` 参数组。
- **MCP Server**：新增只读工具 `get_user_memory` 与 `get_group_memory`，严格遵守 `MCP_ALLOWED_CHAT_IDS` 与用户 `memory_enabled` 隐私开关。
