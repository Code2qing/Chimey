# MemoFlow 第一阶段即时多模态看图问答技术设计方案

> **文档状态**：草案 / 待实现  
> **涉及模块**：配置系统 (`src/config.py`)、媒体工具库 (`src/bot/utils/media.py`)、视觉适配服务 (`src/services/vision.py`)、Agent 调度层 (`src/services/agent.py`)、群聊路由层 (`src/bot/handlers/chat.py`)、超管代理路由层 (`src/bot/handlers/admin/proxy.py`)

---

## 1. 背景与核心痛点

当前 MemoFlow 具备强大的文本时空感知、长程分块检索与 ReAct 工具调用能力。然而在实际使用场景中，大量高价值信息是以**图片**形态存在的：
1. **群聊互动**：群友发送终端报错截图、IDE 截图并求助解答，或发送业务监控、Excel 截屏、活动海报询问核心指标；
2. **超级管理员私聊代理会话**：超级管理员在与机器人的 1-on-1 私聊中代入某个群组进行调试与提问（`/chat` 代理模式），超管同样需要发送图片或基于群内历史图片向机器人发问。

当前系统的瓶颈：
- `IngestionMiddleware` 和 `normalizer.py` 仅将图片记录为 `[图片]` 占位符；
- `AgentService` 仅接收纯文本 `user_query`；
- 群聊路由 `chat.py` 和超管代理路由 `proxy.py` 均将图片过滤或忽略（`proxy.py` 严格限定了 `F.text`），导致机器人全面“失明”。

---

## 2. 总体设计目标

1. **即时看图问答（Phase 1 聚焦）**：
   - 支持**群聊场景**（用户发图 @Bot、或回复图片 @Bot）；
   - 支持**超管私聊代理场景**（超管在代理会话模式下直接发送图片、附带 Caption、或在私聊中回复图片追问）。
2. **双模式自适应架构 (Dual-Mode Architecture)**：
   - **模式 A：单模型直连 (Direct Multimodal)**：主模型具备原生视觉能力（如 gpt-6-luna、Claude 4.5 Sonnet、Gemini 1.5 Pro、Qwen-VL-Max 等），直接注入多模态格式。
   - **模式 B：双模型适配器 (Vision-to-Text Adapter)**：主模型为顶级纯文本逻辑/思考模型（如 DeepSeek-V3、DeepSeek-R1），前置调用轻量独立视觉模型提取结构化图文描述后喂入主模型。
3. **统一遵循标准 OpenAI 协议**：独立视觉模型采用标准 OpenAI-compatible 多模态协议接口，开箱兼容 SiliconFlow、OpenAI、vLLM、Ollama 等任意标准服务。
4. **严格控制 Token 与网络开销**：图片长边等比例缩放限制不超过 **1280 px**，质量 85 JPEG 压缩，单图 Token 稳定在 ~1,000 Tokens。
5. **ReAct 多轮循环视觉保真**：在单模型直连模式下，当触发检索工具进行多轮 ReAct 迭代时，后续轮次继续完整保留原图 Base64，杜绝视觉失忆。
6. **接入层解耦与高复用**：将图片提取、压缩转码与视觉转写封装为独立的工具与服务模块，群聊（`chat.py`）与超管代理（`proxy.py`）复用同一套底层链路，严禁重复冗余代码。

---

## 3. 架构设计与流程拓扑

### 3.1 统一媒体接入与双轨路由流程图

```text
  ┌─────────────────────────────────┐       ┌─────────────────────────────────┐
  │   群聊事件: 用户发图@Bot / 回复   │       │   私聊事件: 超管代理会话中发图   │
  │   (src/bot/handlers/chat.py)    │       │   (src/bot/handlers/admin/proxy)│
  └────────────────┬────────────────┘       └────────────────┬────────────────┘
                   │                                         │
                   └────────────────────┬────────────────────┘
                                        │ (统一媒体提取)
                                        ▼
                   ┌─────────────────────────────────────────┐
                   │    media.py: extract_and_download_photo │
                   │    - 提取 photo[-1] (当前或回复消息)     │
                   │    - 长边限制 <= 1280px, 质量 85 压缩    │
                   │    - 转换为标准 Base64 Data URL         │
                   └────────────────────┬────────────────────┘
                                        │
                                        ▼
                     ┌─────────────────────────────────────┐
                     │        Vision 策略路由判决器        │
                     └──────────┬───────────────────┬──────┘
                                │                   │
                  (模式 A: Direct Multimodal) (模式 B: Vision Adapter)
                                │                   │
                                │                   ▼
                                │    ┌───────────────────────────────┐
                                │    │ vision.py (VisionService)     │
                                │    │ OpenAI 协议调用独立视觉模型   │
                                │    │ 结构化输出 <image_content>   │
                                │    └──────────────┬────────────────┘
                                │                   │
                                ▼                   ▼
        ┌─────────────────────────────────────────────────────────────┐
        │ AgentService: ReAct 核心调度引擎                             │
        │ - 模式 A: user 消息注入 [{"type":"text"}, {"type":"image_url"}]│
        │           后续多轮工具迭代继续完整保留 image_url             │
        │ - 模式 B: user 消息注入包含 <image_content> 的纯文本          │
        │           全程享受纯文本 ReAct 低消耗与工具调用稳定性          │
        └───────────────────────────────┬─────────────────────────────┘
                                        │
                                        ▼
                  [ 回复发送至对应来源 (群聊 或 超管私聊窗口) ]
```

---

## 4. 关键技术细节与参数规范

### 4.1 图片压缩与 Token 消耗测算

- **分辨率上限**：长边（Max Dimension）限制在 **1280 px**。
  - 若原图长边超过 1280 px，按宽高比等比例缩放（LANCZOS 高质量重采样）；
  - 若原图长边不足 1280 px，保持原始分辨率，不放大。
- **编码格式**：JPEG，压缩质量 `quality=85`。
- **存储与传输体积**：压缩后体积一般为 **150 KB ~ 300 KB**，Base64 字符串长度约 200 KB ~ 400 KB。
- **Token 消耗模型**：
  - OpenAI / SiliconFlow 动态 Tile 切片（512×512 patch）：1280 px 图像平均消耗 **800 ~ 1,400 Tokens**；
  - 成本控制：无论用户发送多么巨大的高清图，单图入模 Token 均被严格截断在安全区间。

### 4.2 ReAct 多轮交互中的图片生命周期策略

在**单模型直连（Direct Multimodal）**模式下：
- **首轮交互**：将 `{"type": "image_url", "image_url": {"url": data_url}}` 作为用户消息的内容之一提交。
- **多轮工具调用（Iteration 2+）**：
  - **决策**：**继续完整携带原图 Base64**。
  - **依据**：若首轮模型决定调用工具（例如 `search_chat_history` 检索过去配置或讨论），模型首轮输出是纯 `tool_calls`，并未在文本中沉淀视觉总结。若第 2+ 轮剥离图片，模型在拿到工具检索结果综合分析时会面临“视觉失忆”，无法将检索出的配置项与原图中的具体代码行进行对齐。
  - 保持全流程上下文一致，确保逻辑闭环与推理准确度。

---

## 5. 详细实现规范与模块拆分

严格遵守项目架构准则：单一职责、函数核心代码不超过 30 行、文件总行数不超过 300 行。

### 5.1 配置扩展 (`src/config.py`)

新增如下环境变量与 Pydantic 字段：

```python
# 视觉处理策略模式：auto (自动侦测) / direct (直连主模型) / adapter (双模型转写)
VISION_MODE: str = "auto"

# 模式 B (Adapter) 或独立视觉模型配置 (标准 OpenAI 协议)
VISION_MODEL: str | None = None          # 如: "openai/Qwen/Qwen2.5-VL-7B-Instruct" 或 "openai/gpt-6-luna"
VISION_API_BASE: str | None = None       # 如: "https://api.siliconflow.cn/v1"
VISION_API_KEY: str | None = None
VISION_MAX_DIMENSION: int = 1280         # 图片长边压缩上限 (px)
VISION_JPEG_QUALITY: int = 85            # JPEG 压缩质量
VISION_TIMEOUT: float = 30.0             # 视觉模型单次调用超时上限 (秒)
```

**自动侦测规则 (`VISION_MODE == "auto"`)**：
1. 若显式配置了 `VISION_MODEL`，优先判定为 **`adapter` 模式**；
2. 若未配置 `VISION_MODEL`，但主模型 `LLM_MODEL` 命中视觉白名单关键字（`gpt-6-luna`, `claude-4`, `gemini`, `-vl-`, `vision`），判定为 **`direct` 模式**；
3. 其余情况判定为纯文本主模型且无视觉后端，执行友好降级。

### 5.2 媒体处理工具库 (`src/bot/utils/media.py`)

创建独立模块处理 Telegram 媒体提取、下载与转码，供所有路由共享：

```python
def extract_target_photo(message: Message) -> PhotoSize | None:
    """提取当前消息或回复消息中最高清晰度的图片"""
    if message.photo:
        return message.photo[-1]
    if message.reply_to_message and message.reply_to_message.photo:
        return message.reply_to_message.photo[-1]
    return None

def resize_and_compress_image(
    image_bytes: bytes,
    max_dimension: int = 1280,
    quality: int = 85,
) -> bytes:
    """缩放图片并压缩为高质量 JPEG 字节流"""
    # Pillow 保持长宽比缩放至 <= max_dimension
    ...

async def download_photo_as_base64(bot: Bot, photo: PhotoSize) -> str:
    """从 Telegram 下载图片流并转化为标准 Base64 Data URL"""
    ...
```

### 5.3 独立视觉服务 (`src/services/vision.py`)

专职负责 **模式 B (Vision Adapter)** 下的图文转换：

- `VisionService` 类：
  - 封装专职系统提示词，提取 OCR 字符、代码报错、界面布局、图表细节及概要总结；
  - 通过 `litellm.acompletion` 触发单次调用，包装为 `<image_content>` XML 风格文本；
  - 提供单例与依赖注入支持。

### 5.4 Agent 调度层改造 (`src/services/agent.py`)

- `AgentService.chat(...)` 签名增加可选参数：`image_data_url: str | None = None`；
- **消息体格式化**：
  - 若 `image_data_url` 存在：
    - 若采用 `direct` 模式：将当前提问封装为 OpenAI 标准多模态 content 列表；
    - 若采用 `adapter` 模式：调用 `VisionService.describe_image` 获取 `<image_content>` 标签文本，直接拼入 `formatted_query`，保持纯文本 `messages`；
- **ReAct 循环**：在后续轮次（`Iteration 2+`）中保留首轮的 message 列表结构，确保模型全流程保持视觉注意力。

### 5.5 群聊路由入口装配 (`src/bot/handlers/chat.py`)

- 在进入 `agt_svc.chat` 前，调用 `media.py` 辅助函数检测并提取图片；
- 用户 query 提取：优先从 `message.text` 或 `message.caption` 中提取，若仅发图无文字且有图，赋予默认提问语义（如“请分析评价这张图片”）；
- 传递 `image_data_url` 入 `AgentService.chat`。

### 5.6 超级管理员私聊代理路由装配 (`src/bot/handlers/admin/proxy.py`)

为完美兼容超管在私聊中的群组代理会话：

1. **路由过滤器放宽**：
   - 原过滤器：
     ```python
     @admin_router.message(
         AdminProxyChatState.chatting,
         SuperAdminFilter(),
         F.chat.type == "private",
         F.text,
         ~F.text.startswith("/"),
     )
     ```
   - 改造为支持图片消息（图片通常没有 `text`，只有 `caption`）：
     ```python
     @admin_router.message(
         AdminProxyChatState.chatting,
         SuperAdminFilter(),
         F.chat.type == "private",
         (F.text | F.photo),
         ~(F.text.startswith("/") | F.caption.startswith("/")),
     )
     ```
2. **提问内容提取**：
   ```python
   raw_text = message.text or message.caption or ""
   user_query = raw_text.strip() or ("请帮我查看并分析这张图片。" if message.photo else "")
   ```
3. **复用图片提取链路**：
   - 同样调用 `extract_target_photo` 与 `download_photo_as_base64`；
   - 将 `image_data_url` 传入 `agt_svc.chat`；
   - 执行代理群组上下文问答，并将结果严格发回超管私聊窗口。

---

## 6. 异常处理与降级机制

| 异常场景 | 防御与降级策略 |
| :--- | :--- |
| **Telegram 图片下载超时/超大** | 记录告警日志，捕获异常并降级回退为纯文本提示：“未能成功获取图片流，将仅基于提问文本进行回答”，不阻断对话 |
| **独立视觉模型 (Adapter) 调用失败/超时** | 捕获 LiteLLM 异常，重试 1 次；若依然失败，注入 `<image_content>【提示：图片解析服务暂时不可用】</image_content>`，主模型基于纯文本继续尝试解答 |
| **主模型不支持 image_url 抛出 400 格式错误** | 在日志中明确提示用户应将 `VISION_MODE` 配置为 `adapter` 并指定 `VISION_MODEL` |
| **用户同时发图与回复引用** | 优先采纳直接附带的图片；若当前消息无图但回复的消息有图，无缝继承被回复的图片 |
| **私聊超管未配置任何视觉能力时发图** | 友好私聊提示：“⚠️ 当前未配置视觉大模型，无法解析您发送的图片。请配置 VISION_MODEL 或使用多模态模型后重试。” |

---

## 7. 验收标准与测试用例

1. **单元测试 (`tests/test_media.py`)**：
   - 验证超大图片（如 3840×2160）能正确等比压缩至长边 1280px；
   - 验证小于 1280px 的图片保持原始尺寸；
   - 验证 Base64 编码格式规范与 Data URL 前缀正确。
2. **单元测试 (`tests/test_vision.py`)**：
   - Mock 视觉模型返回，验证 `<image_content>` 标签正确包装；
   - 验证超时与网络异常下的容错降级。
3. **集成测试 (`tests/test_chat_handler.py`)**：
   - 模拟群聊中包含 `photo` 的消息触发，验证 `AgentService` 接收到图片参数；
   - 模拟回复群内已有图片消息触发，验证被回复消息中的图片被正确提取。
4. **集成测试 (`tests/test_admin_proxy.py`)**：
   - 模拟超管在私聊代理状态下发送 `photo`（含 caption 或无 caption），验证触发 `AgentService.chat` 且结果准确发回私聊；
   - 模拟超管在私聊代理状态下回复私聊已有图片，验证图片正确被提取。
