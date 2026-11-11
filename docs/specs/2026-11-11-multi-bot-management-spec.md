# MemoFlow 多 Telegram Bot 统一纳管与调度架构技术设计方案

> **文档状态**：已对齐方案 / 待开发  
> **创建日期**：2026-11-11  
> **涉及模块**：
> - 核心调度与接入层：`src/main.py`, `src/bot/manager.py` (新增), `src/bot/dispatcher.py`, `src/bot/commands.py`
> - 中间件与工具层：`src/bot/middlewares/ingestion.py`, `src/bot/utils/chat_status.py`, `src/bot/utils/invocation.py`
> - 后台工作进程：`src/workers/proactive_worker.py`, `src/workers/ingestion_worker.py`
> - 数据模型与迁移：`src/db/models.py`, `src/db/repositories/chat.py`, `alembic/versions/`
> - 超管私聊控制台：`src/bot/handlers/admin/` (`bots.py` 新增, `keyboards.py`, `panel.py`)
> - 消息流与服务层：`src/services/ingestion.py`, `src/services/proactive/state.py`, `src/services/proactive/radar.py`

---

## 1. 背景与核心痛点

### 1.1 现状与单 Bot 假定局限
MemoFlow 当前定位为 Telegram 群聊时空记忆与智能体助手，现有代码结构在多个核心路径上硬编码了**单一 Bot 实例**的假设：
1. **启动与生命周期单例绑定**（[`src/main.py`](file:///Users/qingjl/Code/MemoFlow/src/main.py)）：
   - 系统仅从环境变量 `TELEGRAM_BOT_TOKEN` 创建单个 `Bot` 实例，停机时仅关闭这一个会话连接池；
   - 无法同时挂载多个具有不同身份、业务定位或面向不同团队的机器人。
2. **中间件单例属性竞争风险**（[`src/bot/middlewares/ingestion.py`](file:///Users/qingjl/Code/MemoFlow/src/bot/middlewares/ingestion.py)）：
   - `RedisStreamIngestionMiddleware` 中将 `self._bot_id` 与 `self._bot_username` 作为单例属性缓存；一旦传入多个 Bot 事件，后到事件的 Bot 身份将覆盖前者，导致呼叫判定与 `is_self` 判定彻底混乱。
3. **后台主动交互守护进程孤立**（[`src/workers/proactive_worker.py`](file:///Users/qingjl/Code/MemoFlow/src/workers/proactive_worker.py)）：
   - `ProactiveWorker` 构造函数接收单个 `bot: Bot` 引用；
   - 雷达调度器生成的延时任务 Payload 中仅有 `chat_id`，缺乏 `bot_id` 标识；后台 Worker 触发主动讨论发言（Stage 4）时，无法得知也不支持调度对应的 Bot 向目标群发言。
4. **群组数据模型缺乏 Bot 归属**（[`src/db/models.py`](file:///Users/qingjl/Code/MemoFlow/src/db/models.py)）：
   - `chats` 表仅以 `chat_id` 为主键，没有记录由哪个 Bot 负责该群；
   - 如果两个 Bot 同时处于同一群聊中，若无明确归属约束，会导致群消息重复推流、重复入库、双重唤醒与双重计费。
5. **Telegram 官方频率限制（Rate Limits）**：
   - 随着托管群组增多，单 Bot 容易撞上 Telegram 全局发信频率上限（30 msgs/s），多 Bot 分流托管是系统横向扩容的必然路径。

---

## 2. 核心设计原则与边界决策

为确保系统稳定性并避免复杂竞态，确立以下核心技术决策：

1. **群组与 Bot 实行“单向强绑定 (1:1 归属)”原则**：
   - 每个群组在系统内**必须且仅能绑定一个主服务 Bot**；
   - 无论群内拉入了多少个系统 Bot，只有已绑定的主服务 Bot 享有该群的**消息摄入、问答交互与主动探讨**权限；其余未绑定的 Bot 对该群事件静默忽略；
   - 新群接入机制：首个被拉入已激活群组的 Bot 自动绑定为该群的主服务 Bot（亦支持管理员在私聊面板中手动切换绑定）。
2. **双模启动支撑：环境变量静态配置 + 数据库动态管理**：
   - **静态容灾模式**：兼容 `.env` 中的 `TELEGRAM_BOT_TOKENS`（支持逗号分隔多个 Token），开箱即用；
   - **动态管理模式**：超级管理员可在私聊面板中录入新 Bot Token，系统在线调用 Telegram `get_me` 验活，使用 Fernet 对称加密持久化至数据库，并支持热挂载上线。
3. **基于 aiogram 3.x 原生多 Bot 调度体系**：
   - 同一个 `Dispatcher` 实例共享整套中间件链路与业务路由，`dp.start_polling(*bots)` 原生支持多 Bot 实例并发轮询；
   - 在 Handler / Filter / Middleware 内部，一律通过上下文透传的 `bot: Bot` 或 `event.bot` 操作，彻底废除全局 Bot 单例依赖。
4. **持久化与消息流全链路打标 (`bot_id`)**：
   - 消息推入 Redis Stream 与 Proactive 延迟任务调度时，Payload 必须显式携带 `bot_id`；
   - 消息落库时仍基于 `(chat_id, message_id)` 保证物理消息唯一性，通过关联的 `Chat.bot_id` 追溯所属 Bot。

---

## 3. 总体架构与数据流图

```mermaid
sequenceDiagram
    autonumber
    actor User as 群友发言
    participant TG as Telegram 网关
    participant MW as IngestionMiddleware (顶层原子选举与分流)
    participant Redis as Redis (缓存与消息总线)
    participant DB as PostgreSQL 数据库
    participant Filter as BotInvocationFilter (问答决策层)
    participant Worker as IngestionWorker (纯数据慢轨落库)

    User->>TG: 发送群聊消息
    TG->>MW: 触发 Update 事件 (多 Bot 并发接收)

    Note over MW,Redis: 顶层原子选举 (get_or_elect_chat_bot)
    MW->>Redis: GET tg:chat:{id}:bot_id
    alt 缓存未命中且 DB 无记录 (全新群)
        MW->>Redis: SET tg:chat:{id}:bot_id {bot_id} NX (原子竞选)
        Note over MW: 胜出 Bot 立即同步写透 DB (chats.bot_id)
    end

    alt 当前 Bot 是该群负责 Bot
        MW->>Redis: XADD 消息推入 Redis Stream (单份推流，零冗余)
        MW->>Redis: 记录活跃热度并评估 Proactive 讨论
    else 非主负责 Bot
        Note over MW: 跳过 Stream 推流 (从源头杜绝 2 倍冗余流)
    end
    MW->>Filter: 无条件放行调用 handler (保证显式 @次要Bot 仍可响应)

    Note over Filter: 业务层：精确决策当前 Bot 要不要回答
    alt 显式指名呼叫 (@当前Bot / 回复当前Bot)
        Filter-->>User: 触发智能体生成回答
    else 纯裸命令 (/ask 某问题)
        alt 当前 Bot 是该群负责 Bot
            Filter-->>User: 触发智能体生成回答
        else 非主负责 Bot
            Note over Filter: 静默保持沉默 (杜绝双 Bot 刷屏)
        end
    end

    Note over Worker,DB: 纯数据入库 (不参与任何业务决策)
    Redis->>Worker: 批量拉取 Stream 消息
    Worker->>DB: 批量 upsert chats (仅维护 chat_id 与 title)
    Worker->>DB: 批量落库 Message 记录 (ON CONFLICT DO NOTHING)
```

---

## 4. 数据模型设计 (`src/db/models.py`)

### 4.1 新增 `BotAccount` 实体表
用于持久化托管的 Telegram 机器人账号资产：

```python
class BotAccount(Base):
    """Telegram 机器人账号资产与凭据表"""

    __tablename__ = "bot_accounts"

    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # Telegram Bot 唯一不可变 ID
    token_enc: Mapped[str] = mapped_column(Text, nullable=False)  # Fernet 对称加密的 Bot Token
    username: Mapped[str] = mapped_column(String(64), nullable=False)  # 机器人用户名 (小写，不带 @)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)  # 机器人昵称
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)  # 是否启用调度
    is_default: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )  # 是否为主控/默认 Bot
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    chats: Mapped[list["Chat"]] = relationship(back_populates="bot_account")

    __table_args__ = (
        Index("idx_bot_accounts_username", "username"),
        Index("idx_bot_accounts_active", "is_active"),
    )
```

### 4.2 扩展 `Chat` 表
在群组表上新增 `bot_id` 外键约束与双向关联：

```python
class Chat(Base):
    __tablename__ = "chats"

    # ... 原有字段保持不变 ...
    
    # 归属的主服务 Bot ID (允许为空以兼容历史存量数据，新群要求必须绑定)
    bot_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("bot_accounts.bot_id", ondelete="SET NULL"), nullable=True
    )

    bot_account: Mapped["BotAccount | None"] = relationship(back_populates="chats")

    # ... 其余 messages, chunks 关联保持不变 ...
```

在 `__table_args__` 中追加索引：
```python
Index("idx_chats_bot_id", "bot_id")
```

---

## 5. 核心模块与组件详细设计

### 5.1 统一 Bot 管理器：`BotManager` (`src/bot/manager.py`)
创建独立的管理器类，统一封装 Bot 实例生命周期、凭据加解密与内存映射查询，职责明确：

```python
class BotManager:
    """管理所有托管 Telegram Bot 实例的生命周期、注册与反查中心"""

    def __init__(self) -> None:
        self._bots: dict[int, Bot] = {}  # bot_id -> Bot 实例
        self._identities: dict[int, str] = {}  # bot_id -> bot_username (小写)
        self._default_bot_id: int | None = None
        self._lock = asyncio.Lock()

    async def load_all(
        self,
        session_factory: async_sessionmaker,
        fallback_tokens: list[str] | None = None,
    ) -> None:
        """从数据库与环境变量加载所有可用 Bot，并完成 get_me 验证与注册"""
        # 1. 优先加载数据库中 is_active=True 的 Bot 记录
        # 2. 检查 fallback_tokens (来自 .env)，若 DB 不存在则自动验活并落库
        # 3. 初始化并存入 self._bots

    def get_bot(self, bot_id: int | None = None) -> Bot | None:
        """根据 bot_id 获取 Bot 实例；缺省时返回默认主控 Bot"""
        if bot_id and bot_id in self._bots:
            return self._bots[bot_id]
        if self._default_bot_id and self._default_bot_id in self._bots:
            return self._bots[self._default_bot_id]
        return next(iter(self._bots.values())) if self._bots else None

    def get_all_bots(self) -> list[Bot]:
        """获取当前所有在线活跃的 Bot 实例列表"""
        return list(self._bots.values())

    def is_known_bot(self, user_id: int) -> bool:
        """O(1) 判定指定 user_id 是否为系统纳管的任意一个机器人"""
        return user_id in self._identities

    def get_bot_username(self, bot_id: int) -> str:
        """获取指定 bot 的 username"""
        return self._identities.get(bot_id, "")

    async def setup_all_commands(self) -> None:
        """为所有在线 Bot 注册 Telegram 底部快捷命令菜单"""
        for bot in self._bots.values():
            await setup_bot_commands(bot)

    async def close_all(self) -> None:
        """安全释放所有 Bot 实例的网络会话与连接池"""
        tasks = [bot.session.close() for bot in self._bots.values() if bot.session]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bots.clear()
        self._identities.clear()
```

### 5.2 摄入中间件解耦与极简化 (`src/bot/middlewares/ingestion.py`)
1. **单一职责：纯粹快轨摄入 (<0.5ms)**：
   - 彻底剥离任何 Bot 归属判断、数据库读写事务或事件阻断丢弃逻辑；
   - 只要群组处于激活状态 (`is_active == True`) 且非 Userbot 托管，当前收到事件的 Bot 无条件将消息推入 Redis Stream（携带 `bot_id=event.bot.id` 标签）；
   - 执行完毕后**无条件调用 `return await handler(event, data)` 放行进入下一层**，新群消息 100% 顺畅入流，从根源上彻底消除“未绑定进不去队列、进不去队列无法绑定”的恶性死锁。
2. **快速识别当前 Bot 身份**：
   - 通过 `bot_manager.get_bot_username(event.bot.id)` 快速获取用户名，杜绝单例竞争与重复网络 I/O。

### 5.3 业务层问答决策与多 Bot 防竞态下沉 (`src/bot/filters/invocation.py`)
将 Bot 归属校验与问答触发决策完全下沉到 Filter 业务层：
1. **显式指名呼叫（指名道姓）**：
   - 若群聊消息包含 `@当前Bot`、`/ask@当前Bot` 或回复当前 Bot 发言，仅目标 Bot 判定通过触发问答，其余 Bot 判定为 `False` 保持沉默。
2. **纯裸命令呼叫 (`/ask 某问题`)**：
   - 仅群组绑定的主负责 Bot (`assigned_bot_id`) 判定通过并触发问答，非主负责 Bot 判定为 `False` 保持沉默；
   - 若全新群组在 Redis 中尚未确立归属：使用 Redis `SET tg:chat:{chat_id}:bot_id {current_bot.id} NX` 原子占位，首个到达该分支的 Bot 胜出并代表该群回复，后续并发 Bot 读取到已有归属后自动放弃回复，彻底杜绝同群双 Bot 刷屏。

### 5.4 后台消费与群组归属持久化下沉 (`src/workers/ingestion_worker.py`)
彻底摒弃在中间件中同步写数据库的低效做法，将群组与 Bot 的归属持久化统一收敛到后台 Worker：
1. **数据库行级原子锁持久化**：
   - `StreamIngestionWorker` 批量拉取 Stream 消息后执行：
     ```sql
     INSERT INTO chats (chat_id, title, bot_id)
     VALUES (:chat_id, :title, :bot_id)
     ON CONFLICT (chat_id) DO UPDATE SET
       title = EXCLUDED.title,
       bot_id = COALESCE(chats.bot_id, EXCLUDED.bot_id);
     ```
   - 利用 PostgreSQL 原生 `COALESCE` 与行级锁保证：首次落库时自动绑定首个摄入的 `bot_id`，且一旦确立后绝不被后续消息覆盖篡改，免除任何复杂的应用层分布式锁。
2. **Redis 归属缓存原子同步**：
   - Worker 落库后同步回填 Redis `tg:chat:{chat_id}:bot_id` 缓存。
1. **构造函数解耦**：
   - 将入参 `bot: Bot` 替换为 `bot_manager: BotManager`。
2. **任务派发动态选路**：
   - 从延时任务 Payload 中读取目标 `bot_id = payload.get("bot_id")`；
   - 若 Payload 未带 `bot_id`（历史旧数据兼容），则通过 `chat_repo.get_chat(session, chat_id)` 查询该群绑定的 `chat.bot_id`；
   - 通过 `sender_bot = self.bot_manager.get_bot(bot_id)` 获取对应的通信实例；
   - 若对应 Bot 不在线或被禁用，记录告警日志并安全放弃本次发送，杜绝未授权 Bot 越权插话。

### 5.4 智能体问答处理器改造 (`src/bot/handlers/chat.py`)
- aiogram 3.x 在执行 Handler 时，已经天然将触发当前事件的 `bot` 实例通过依赖注入传递给 `message.bot` 或参数 `bot: Bot`；
- 所有调用 `safe_send_message`、`send_chat_action`、图片下载 `extract_and_download_photo` 的地方直接使用上下文中的 `bot` 即可；
- 检查负反馈与 `is_bot_invoked` 时，判定条件扩展为：
  ```python
  bot_id = message.bot.id
  # 判定回复对象是否为当前响应的 bot
  is_reply_to_bot = (
      message.reply_to_message
      and message.reply_to_message.from_user
      and message.reply_to_message.from_user.id == bot_id
  )
  ```

### 5.5 主入口统一装配 (`src/main.py`)
将单 Bot 初始化升级为由 `BotManager` 集中调度驱动：

```python
# 1. 初始化 BotManager 并统一装配
bot_manager = BotManager()
await bot_manager.load_all(
    session_factory=async_session_factory,
    fallback_tokens=settings.get_bot_tokens(),
)
if not bot_manager.get_all_bots():
    logger.error("No active Telegram bots configured. Exiting.")
    sys.exit(1)

# 2. 批量注册所有 Bot 的菜单命令
await bot_manager.setup_all_commands()

# 3. 启动后台 ProactiveWorker (注入 bot_manager)
proactive_worker = ProactiveWorker(
    bot_manager=bot_manager,
    session_factory=async_session_factory,
    redis_client=redis_client,
)
proactive_task = asyncio.create_task(proactive_worker.start())

# 4. 启动 aiogram 多 Bot 轮询主循环
active_bots = bot_manager.get_all_bots()
logger.info("Starting polling for %d bots...", len(active_bots))
await dp.start_polling(*active_bots, handle_signals=True, close_bot_session=False)

# 5. 退出收尾阶段
await bot_manager.close_all()
```

---

## 6. 超级管理员私聊控制台设计 (`src/bot/handlers/admin/`)

为超级管理员提供直观的 Bot 资产管理与群组归属分配能力：

### 6.1 根菜单扩展
在管理员私聊输入 `/start` 弹出的根菜单中，新增快捷入口：
```text
┌──────────────────────────────────────────────┐
│ ⚙️ MemoFlow 超级管理员控制台                   │
│                                              │
│ 🤖 已纳管机器人：3 个在线                     │
│ 📋 托管群组总数：12 个                       │
├──────────────────────────────────────────────┤
│ [📋 群组管理]        [🌐 供应商与模型]       │
│ [🤖 机器人管理]      [📊 系统监控与流水]     │
└──────────────────────────────────────────────┘
```

### 6.2 机器人管理面板 (`adm:bots`)
点击进入机器人二级菜单：
1. **机器人列表总览**：
   - 列出所有已纳管 Bot 的状态：`✅ @Tech_Memo_Bot (ID: 1001, 管辖群数: 5)`、`✅ @Ops_Memo_Bot (ID: 1002, 管辖群数: 7)`；
2. **新增机器人 (`adm:bot:add`)**：
   - 触发 FSM 状态机等待管理员输入 Bot Token；
   - 系统使用临时 Client 调用 `get_me` 验证有效性；
   - 校验成功后通过 Fernet 对称加密存入 `bot_accounts`，提示需要重启或在线热挂载；
3. **机器人详情与操作 (`adm:bot:view:{bot_id}`)**：
   - 查看管辖群组明细；
   - 设为默认主控 Bot (`Set as Default`)；
   - 停用 / 启用切换 (`Toggle Active`)。

### 6.3 群组设置面板中的 Bot 归属切换
在进入具体群组面板 `adm:chat:{chat_id}` 时：
- 展示「负责机器人：`@Tech_Memo_Bot`」；
- 提供按钮 `[🔄 切换负责机器人]`，点击后弹出当前可用的 Bot 列表，管理员一键即可将该群无缝移交给另一 Bot 托管。

---

## 7. 异常处理与自愈机制

1. **单 Bot Token 失效 / Revoke 隔离**：
   - 若某个 Bot Token 被 Telegram 撤销（返回 `Unauthorized: 401`），`BotManager` 捕获异常后将该 Bot 标记为异常并发出告警通知，**严禁崩溃主进程**，确保其余 Bot 照常提供服务。
2. **群内多 Bot 争抢抑制（Race Condition Prevention）**：
   - 当多个系统 Bot 被同时拉入同一新群时，使用 Redis 分布式互斥锁 `SET tg:lock:chat_bind:{chat_id} {bot_id} NX EX 10`；
   - 仅成功获取锁的第一个 Bot 能写入 `chats.bot_id` 绑定，其余 Bot 自动识别已绑定事实并进入静默旁路。
3. **优雅停机零漏单**：
   - 停机时先向各 Worker 发出 `stop()` 信号；
   - 等待最多 8 秒让正在处理的消息批次落库；
   - 最后按顺序并发调用 `await bot_manager.close_all()` 与 `close_redis_client()`，避免在途更新因 Session 提前关闭而抛出连接断开异常。

---

## 8. 分阶段演进与落地路线图

```text
Phase 1: 基础设施与向后兼容 (不影响现有单 Bot 运行)
  ├─ 1.1 编写 Alembic 迁移脚本，创建 bot_accounts 表并在 chats 增加 bot_id
  ├─ 1.2 实现 src/bot/manager.py (BotManager 核心类与加密持久化)
  └─ 1.3 改造 IngestionMiddleware，消除 _bot_id 单例缓存竞争

Phase 2: 核心流与工作进程多 Bot 解耦
  ├─ 2.1 改造 StreamIngestionWorker 与 Redis Stream Payload (加入 bot_id 标签)
  ├─ 2.2 改造 ProactiveWorker 与 Radar (按 payload.bot_id 动态分派发送实例)
  └─ 2.3 改造 src/main.py，对接 BotManager 并启动 dp.start_polling(*bots)

Phase 3: 超管控制台交互与热插拔管理
  ├─ 3.1 实现 admin/bots.py 机器人管理面板与新增 FSM 交互
  ├─ 3.2 在群组管理面板中增加“切换负责 Bot”交互
  └─ 3.3 补充多 Bot 集成测试与单测验证 (模拟双 Bot 同群与分群场景)
```
