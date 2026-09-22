# MemoFlow 全局消息 ID 寻址与引用追踪技术设计方案

## 1. 背景与核心痛点

在当前的 MemoFlow 架构中，系统通过 `MemoryService.build_working_memory` 组合最近流水消息与回复引用树（Reply Tree），并通过 `DialogueChunk` 长期记忆分块进行向量与关键词混合检索。

然而，在输入给大模型（LLM）的上下文链条中，存在以下关键断层：
1. **工作记忆（`recent_context`）缺乏主键**：每条消息仅格式化为 `[{timestamp}] {speaker}: {text}`，LLM 仅能看到平铺的线性聊天记录，无法建立确定性的物理寻址。
2. **提问者回复意图丢失**：当用户在群聊中回复特定消息并 `@bot` 时，当前输入给 LLM 的 `user_query` 仅包含当前发言，没有指出该发言到底回复了上下文中的哪一条消息，导致模型代词指代混淆（如“这家店”、“这个观点”指代不明）。
3. **长期记忆分块（`DialogueChunk.raw_content`）无消息定位**：在 `ChunkerWorker` 将消息合并切块并向量化时，`raw_content` 内的单条发言同样没有嵌入 `message_id`，模型通过 `search_episodic_memory` 召回切片后，无法精准引用单条发言的 ID。
4. **历史检索与抽样工具无消息 ID**：`search_chat_history` 与 `count_messages_or_events` 工具返回的消息列表中缺失 `message_id`，模型无法指出明确的消息出处。

---

## 2. 总体设计规范

为了在扁平线性的 LLM Context 协议（OpenAI `role`/`content` 规范）中还原 Telegram 的图/树状消息拓扑，本方案引入统一的**标准消息格式化规范（Canonical Message Format）**与**引用指针规范（Reply Pointer Format）**。

### 2.1 标准消息格式化规范 (Canonical Message Format)

系统内所有呈现给 LLM 的单条消息，统一遵循如下物理格式：

```text
[message_id: <message_id>] [YYYY-MM-DD HH:MM:SS] <Speaker>: <Text>
```

- 若该消息本身是对群内其他消息的回复，且存在父级 `reply_to_message_id`，可扩展为：
```text
[message_id: <message_id>] [reply_to: <reply_to_id>] [YYYY-MM-DD HH:MM:SS] <Speaker>: <Text>
```

### 2.2 用户当前提问与引用指针规范 (Reply Pointer Format)

当用户触发 Agent 交互时，当前提问格式化为：

- **普通无引用提问**：
  ```text
  [message_id: 1050] [2026-03-31 10:05:00] Dave: @bot 这家店好不好吃？
  ```
- **回复特定消息的提问（黄金搭档：ID + 说话人）**：
  ```text
  [message_id: 1050] [2026-03-31 10:05:00] Dave: [reply_to: 1042 (Bob)] 这家店好不好吃？
  ```
- **选中文本引用提问（结合 Telegram Quote 片段）**：
  若用户在 Telegram 中长按高亮了某句话进行 Quote 回复：
  ```text
  [message_id: 1050] [2026-03-31 10:05:00] Dave: [reply_to: 1042 (Bob): "中午去吃日料"] 这家店好不好吃？
  ```

---

## 3. 详细落地改造方案

### 3.1 模块一：长期分块消息向量化改造 (`src/workers/chunker_worker.py`)

#### 现状
`ChunkerWorker.process_pending_chunks` 在组装 `DialogueChunk.raw_content` 时代码如下：
```python
content_lines.append(f"[{time_str}] {speaker}: {text_content}")
```

#### 改造方案
将 `m.message_id` 拼入每一行分块文本中：
```python
# 构造统一带全局 ID 的单行文本
if m.reply_to_message_id:
    line_str = f"[message_id: {m.message_id}] [reply_to: {m.reply_to_message_id}] [{time_str}] {speaker}: {text_content}"
else:
    line_str = f"[message_id: {m.message_id}] [{time_str}] {speaker}: {text_content}"

content_lines.append(line_str)
```

#### 带来的架构收益
1. **向量化对齐**：后续执行 `raw_content` 向量生成（Embedding）时，不仅包含对话语义，还内嵌了各消息的 ID 和时序，为大模型精准指代提供天然依据。
2. **混合检索召回**：通过 `search_episodic_memory` 工具召回的任意分块，大模型在阅读 `raw_content` 时都能一目了然看到每一句话对应的原生 `message_id`。

---

### 3.2 模块二：历史记录导入与分块脚本改造 (`scripts/import_history_json.py`)

#### 现状
在离线或手动导入 Telegram 导出的 JSON 记录时，`scripts/import_history_json.py` 存在两处生成 `DialogueChunk.raw_content` 的切片入口，目前均未拼入 `message_id`：
1. `run_chunking_for_existing_messages`：从数据库已入库但未分块的消息中批量拉取并切片（当前拼接代码：`content_lines.append(f"[{t_str}] {m.full_name}: {txt}")`）。
2. `run_chunking_from_json`：在 `--only-chunk` 模式下直接从 JSON 解析出的消息列表切片并向量化（当前拼接代码：`content_lines.append(f"[{t_str}] {m['full_name']}: {txt}")`）。

#### 改造方案
将这两处拼接格式与 `ChunkerWorker` 保持完全一致的规范化标准格式：

1. **改造 `run_chunking_for_existing_messages`**（针对数据库 Message 实体）：
```python
reply_prefix = f" [reply_to: {m.reply_to_message_id}]" if m.reply_to_message_id else ""
content_lines.append(
    f"[message_id: {m.message_id}]{reply_prefix} [{t_str}] {m.full_name}: {txt}"
)
```

2. **改造 `run_chunking_from_json`**（针对 JSON 解析出的消息字典对象）：
```python
reply_prefix = (
    f" [reply_to: {m['reply_to_message_id']}]"
    if m.get("reply_to_message_id")
    else ""
)
content_lines.append(
    f"[message_id: {m['message_id']}]{reply_prefix} [{t_str}] {m['full_name']}: {txt}"
)
```

#### 带来的架构收益
保证无论是通过在线实时消费队列分块（`ChunkerWorker`），还是通过离线历史全量导入（`scripts/import_history_json.py`），生成的长期会话切片 `DialogueChunk.raw_content` 格式完全统一，彻底消除特征分布偏移。

---

### 3.3 模块三：工作记忆装配改造 (`src/services/memory.py`)

#### 现状
`MemoryService.build_working_memory` 输出的 OpenAI messages 格式中仅拼接了时间戳和发言人，缺失 `message_id`。

#### 改造方案
在生成上下文文本时，强制携带 `[message_id: {item['message_id']}]`：

```python
for item in sorted_items:
    timestamp_str = format_datetime_for_chat(item["created_at"], timezone_str)
    speaker = item["speaker"]
    msg_id = item["message_id"]
    reply_to_id = item.get("reply_to_message_id")
    
    reply_prefix = f" [reply_to: {reply_to_id}]" if reply_to_id else ""
    is_self = bool(
        item.get("is_self")
        or (bot_id is not None and item.get("user_id") == bot_id)
    )
    is_bot = bool(item.get("is_bot") or item.get("is_bot_reply"))

    if is_self:
        role = "assistant"
        content = f"[message_id: {msg_id}]{reply_prefix} [{timestamp_str}] {speaker} (本助手): {item['text']}"
    elif is_bot:
        role = "user"
        speaker = f"{speaker} [外部Bot]"
        content = f"[message_id: {msg_id}]{reply_prefix} [{timestamp_str}] {speaker}: {item['text']}"
    else:
        role = "user"
        content = f"[message_id: {msg_id}]{reply_prefix} [{timestamp_str}] {speaker}: {item['text']}"

    context_messages.append({"role": role, "content": content})
```

同时，在 `MessageRepository.get_recent_messages` 和 `get_reply_tree` 中，补充查询与传递 `reply_to_message_id` 字段。

---

### 3.4 模块四：当前提问组装与指针注入 (`chat.py` & `agent.py`)

#### 改造方案

1. **在 `src/bot/handlers/chat.py` 中解析回复目标**：
   ```python
   target_reply_info = None
   if message.reply_to_message:
       r_msg = message.reply_to_message
       r_user = r_msg.from_user
       r_speaker = (r_user.full_name or r_user.username or "群友") if r_user else "群友"
       
       quote_text = None
       if hasattr(message, "quote") and message.quote and message.quote.text:
           quote_text = message.quote.text.strip()
           if len(quote_text) > 50:
               quote_text = quote_text[:47] + "..."

       target_reply_info = {
           "message_id": r_msg.message_id,
           "speaker": r_speaker,
           "quote_text": quote_text,
       }

   # 如果用户仅回复消息并 @bot，未写文字，自动补全明确意向
   if not user_query:
       if target_reply_info:
           user_query = "你怎么看这条消息？请简要评价或解答。"
       else:
           user_query = "你好！"
   ```

2. **在 `src/services/agent.py` 中拼装规范化当前提问**：
   在 `AgentService.chat(...)` 中新增 `current_message_id: int` 与 `target_reply_info: dict | None` 参数：
   ```python
   # 拼装回复指针
   reply_pointer = ""
   if target_reply_info:
       r_id = target_reply_info["message_id"]
       r_name = target_reply_info["speaker"]
       q_txt = target_reply_info.get("quote_text")
       if q_txt:
           reply_pointer = f"[reply_to: {r_id} ({r_name}): \"{q_txt}\"] "
       else:
           reply_pointer = f"[reply_to: {r_id} ({r_name})] "

   # 装配统一提问字符串
   if sender_name and not user_query.startswith("["):
       formatted_query = f"[message_id: {current_message_id}] [{current_time_str}] {sender_name}: {reply_pointer}{user_query}"
   else:
       formatted_query = f"[message_id: {current_message_id}] {reply_pointer}{user_query}"
   ```

---

### 3.5 模块五：工具调用数据源透传 `message_id` (`src/db/repositories/message.py` & `src/services/tools.py`)

#### 改造点 1：`search_chat_history` 工具返回增加 `message_id`
修改 `MessageRepository.search_chat_history` 的 SQL 查询与返回值：
```python
stmt = (
    select(
        Message.message_id,
        Message.full_name,
        Message.username,
        Message.text,
        Message.created_at,
        Message.reply_to_message_id,
    )
    .where(and_(*conditions))
    .order_by(Message.created_at.asc())
    .limit(min(limit, 100))
)
result = await session.execute(stmt)
rows = result.fetchall()

return [
    {
        "message_id": r.message_id,
        "speaker": r.full_name or r.username or "Unknown",
        "text": r.text,
        "time": format_datetime_for_chat(r.created_at, timezone_str),
        "reply_to_message_id": r.reply_to_message_id,
    }
    for r in rows
]
```

#### 改造点 2：`count_messages_or_events` 抽样返回增加 `message_id`
修改 `sample_stmt`：
```python
sample_stmt = (
    select(
        Message.message_id,
        Message.full_name,
        Message.username,
        Message.text,
        Message.created_at,
    )
    .where(and_(*base_conditions))
    .order_by(Message.created_at.asc())
    .limit(15)
)
```
抽样结果中携带 `message_id`，使大模型核实具体事件时可准确指出事件对应的消息 ID。

---

### 3.6 模块六：系统提示词（System Prompt）对齐与引导升级

在 `src/services/agent.py` 的核心执行准则中，新增一条针对 `[message_id: ...]` 与 `[reply_to: ...]` 的语义理解规则：

```text
9. 【消息全局 ID 寻址与引用追溯准则】：
   - 上下文与检索结果中的所有消息均带有统一物理主键 `[message_id: <消息ID>]`；
   - 若用户提问中包含 `[reply_to: <ID> (<姓名>)]`，表明当前提问是针对该特定消息的直接回复与讨论：
     1. 必须将该 ID 对应的发言作为第一核心讨论上下文与代词指代对象；
     2. 严禁混淆被回复的消息与群内其他无关联讨论；
   - 【ID 内部化与自然表达】：`message_id` 仅作为你内部精准定位与因果对齐的依据，严禁在最终回答中向用户输出 `[message_id: ...]` 或诸如 `#1042` 等内部数字 ID；涉及发言溯源与事实引用时，应采用自然语言表述（如：“根据 Bob 昨天 10:01 提到的...” 或 “正如 Bob 所说的‘...’”）；
   - 【消息直达跳转链接规范】：当用户询问具体事实出处、某人某时说过什么或求证原话时，可在自然回答中为对应发言附带消息直达链接，格式统一使用 `[查看原文](msg:消息ID)` 或 `[原消息](msg:消息ID)`（例如：“Bob 昨天提到过这个方案（[查看原文](msg:1042)）”），系统将自动将其解析为 Telegram 客户端可点击的原生高亮跳转链接；切勿凭空编造不存在的消息 ID。
```

---

## 4. 历史存量数据平滑过渡策略

针对数据库中已经切块入库的历史 `dialogue_chunks` 数据：
1. **无需强制全量重跑**：
   - 新产生的消息分块将自动携带 `[message_id: ...]` 格式写入 `dialogue_chunks.raw_content` 并向量化。
   - `recent_context`、`search_chat_history`、`count_messages_or_events` 都是基于 `messages` 原始表动态组装的，立即 100% 具备 `message_id`。
2. **存量分块极速就地刷新脚本 (`scripts/refresh_chunks_raw_content.py`)**：
   - 官方提供了纯本地迁移脚本，直接按 `(chat_id, start_message_id, end_message_id)` 关联原始 `messages` 重新拼接 `raw_content` 并更新数据库。
   - **零 API 调用开销、无需重算 Embedding 向量**，支持幂等跳过、`--chat-id` 范围限定、`--dry-run` 预览与中断平滑退出。

---

## 5. 改造收益与预期效果总结

| 场景 | 改造前表现 | 改造后表现 |
| :--- | :--- | :--- |
| **回复某人提问** | 模型看到平铺流水，分不清代词“这个”是在问谁 | 模型看到 `[reply_to: 1042 (Bob)]`，精准定位到目标消息 |
| **同一人短时间连发** | 仅通过名字匹配产生歧义 | 强绑定 `message_id`，绝对唯一匹配，零歧义 |
| **向量检索长记忆** | `raw_content` 只有文本，不知每句话 ID | `raw_content` 每行自带 `[message_id: ...]`，模型可直接指出证据编号 |
| **工具查询历史** | 工具返回只有文本和时间 | 工具返回带 `message_id`，可供追溯或生成 Telegram 消息直达链接 |
| **Token 开销** | 0 额外增加 | 每条消息仅增加约 2~3 个 Token（`[message_id: 12345]`），极致轻量高效 |
