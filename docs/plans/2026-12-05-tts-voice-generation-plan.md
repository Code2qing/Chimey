# MemoFlow 语音生成（TTS）功能实施计划

## Goal Description

为 MemoFlow 新增可扩展的文本转语音（TTS）能力，初版接入 **Fish Audio** 最新模型 **`s3-pro` / `s3-pro-free`**，并完整对齐 MemoFlow 现有的多群组、多人设、超管私聊控制台及统一 Credits 计费体系：

1. **多协议可扩展抽象**：采用 `BaseTTSProvider` 抽象基类 + 协议注册工厂（参考 `web_search` 模式），初版内置 `openai_compat` 驱动（通过 `httpx` 调用 `POST /audio/speech`，天然兼容 Fish Audio `/compat/v1`、OpenAI TTS、SiliconFlow、Groq 及开源 OpenAI 代理，支持透传 `X-Fish-*` 等可选扩展头）；后续接入非 OpenAI 协议服务（如 ElevenLabs、MiniMax、火山引擎、Fish 原生 `/v1/tts`）仅需新增驱动类并注册，无需改动业务层。
2. **LLM 自然语言情绪控制与展示文本解耦**：在开启语音的群组中，根据当前音色的 `emotion_syntax` 能力动态注入系统提示词（Fish S3 Pro 使用 `[自然语言描述]` 与 `<whisper>`/`<soft>`/`<emphasis>` 等成对标签）。主回复保持 100% 干净 Markdown；需要语音时，由 LLM 在回复末尾附加 `<tts mode="auto|explicit">...</tts>` 口语化情绪脚本，服务端剥离 `<tts>` 块用于合成，正文原样展示与入库；短文本若漏写 `<tts>` 则自动降级使用清洗后的纯文本合成。
3. **双阈值触发策略与三入口全覆盖**：拆分「短文本自动阈值（默认 `80` 字，设为 `0` 可仅开启主动模式）」与「主动请求上限（默认 `300` 字）」，均按剔除情绪标签后的实际朗读字数计量；主动请求超上限时礼貌提示并仅发文字（不强行截断）。通过统一的发送编排层覆盖 **群聊常规问答**、**主动发言（ProactiveWorker）** 与 **超管代理对话（Proxy Chat）**。
4. **单气泡「语音 + 文本」发送与优雅降级**：采用 Telegram 原生 `send_voice(caption=展示文本)`（支持最长 1024 字符 HTML 排版与积分尾巴），合成期间切换群聊状态为 `record_voice`；正文超 1024 字自动拆为语音 + 紧随文本；TTS 异常时无缝降级为纯文本回复（仅主动请求场景附带简短提示）。
5. **全面板化管理与三级音色绑定**：复用 `LLMProvider` 的 Fernet 加密与超管私聊面板交互范式，新增 **TTS 供应商 / 音色注册表**（含 `🔊 试听测试`）、**全局默认配置**、**预设人设默认音色绑定** 及 **按群语音开关 / 音色覆盖 / 双阈值配置**。音色解析严格遵循 **`群组显式指定 > 群组绑定预设人设音色 > 全局默认音色`**。
6. **统一 Credits 计量**：为音色提供可选单价字段 `price_per_m_bytes`（Credits / 1M UTF-8 字节，默认 `0.0` 适配 `s3-pro-free`），合成成功后折算积分记入 `llm_usage_logs`（`scene="tts" | "proactive_tts" | "admin_proxy_tts"`），群聊问答场景自动并入当日 Credits 额度与回复积分尾巴（保持 LLM Token 统计纯净不混淆）。

---

## Architecture Overview

```mermaid
flowchart TD
    subgraph Entry["对话入口 (三入口统一复用)"]
        E1["群聊问答 (chat.py)"]
        E2["主动发言 (proactive_worker.py)"]
        E3["超管代理 (admin/proxy.py)"]
    end

    subgraph Config["短只读事务：配置解析"]
        C1["ChatTTSConfig(chat_id=0) 全局总开关/默认音色/默认阈值"]
        C2["PersonaPreset.tts_voice_id 人设默认音色"]
        C3["ChatTTSConfig(chat_id) 群开关/覆盖音色/覆盖阈值"]
        RES["resolve_chat_tts_config() -> ResolvedTTSConfig | None"]
        C1 --> RES
        C2 --> RES
        C3 --> RES
    end

    subgraph Agent["Agent 推理阶段"]
        P["build_tts_prompt_section(emotion_syntax, thresholds)"]
        LLM["Main LLM (单轮零额外往返)"]
        RAW["raw_reply = 干净正文 + 可选 &lt;tts mode='...'&gt;情绪脚本&lt;/tts&gt;"]
        P --> LLM --> RAW
    end

    subgraph Delivery["统一交付编排 (voice_delivery.py)"]
        PARSE["parse_tts_directive() 剥离 &lt;tts&gt; / 计算实际朗读字数 / 校验双阈值"]
        SYN["tts_service.synthesize() -> BaseTTSProvider (openai_compat)"]
        BILL["计算 UTF-8 字节 Credits 并入账本与积分尾巴"]
        SEND_V["safe_send_voice_with_text() (record_voice + 单气泡 caption / >1024 拆分)"]
        SEND_T["safe_send_message() (纯文本或降级发送)"]
        STREAM["push_reply_chunks_to_stream() (仅入库干净正文，避免重复)"]
        PARSE -->|触发语音| SYN
        SYN -->|成功| BILL --> SEND_V --> STREAM
        SYN -->|失败降级| SEND_T --> STREAM
        PARSE -->|不触发 / 超限提示| SEND_T --> STREAM
    end

    Entry --> Config --> Agent --> Delivery
```

---

## User Review Required

> [!IMPORTANT]
> **数据库变更说明**：本次新增 Alembic 迁移 `0015_tts_support.py`（基于当前最新 `0014_persona_presets`），新建 `tts_providers`、`tts_voices`、`chat_tts_configs` 三张表，并在 `persona_presets` 表新增可空外键 `tts_voice_id`。所有既有群组默认 `enabled=False`，升级后零侵入，开启后按需生效。

> [!NOTE]
> **Fish Audio OpenAI 兼容协议关键细节**（已依据 `docs.fish.audio` 核对）：
> - API Base：`https://api.fish.audio/compat/v1`（实际请求 `POST {api_base}/audio/speech`）。
> - 推荐模型：`fish-audio/s3-pro`（付费按字节计费）或 `fish-audio/s3-pro-free`（开发者免费档）。
> - 请求体必须显式传入 `response_format`（默认 `"opus"`，48kHz Ogg Opus，直接兼容 Telegram `send_voice` 波形条），因为 Fish Audio 兼容端点缺省会返回 `pcm`。
> - Fish Audio 兼容端点**禁止**传 OpenAI `instructions` 字段（会报 `400`），S3 Pro 情绪控制直接内联写在 `input` 文本中（如 `[gentle, warm tone] 晚安呀！`、`<whisper>偷偷告诉你</whisper>`）。
> - 如需在 `s3-pro` 付费档获得最高非流式合成音质，可在供应商 `extra_headers` 中配置 `{"X-Fish-Latency": "normal"}`（`s3-pro-free` 会自动忽略或不支持 `low`，不设亦可）。

> [!NOTE]
> **模块化与代码规范**：遵循项目架构规范，所有新增/修改文件严格控制在 500 行以内、单函数单一职责且嵌套扁平；TTS ORM 模型独立置于 `src/db/tts_models.py` 并由 `src/db/models.py` 重导出（保持 Alembic 与既有导入兼容）；TTS 面板独立拆分于 `src/bot/handlers/admin/tts_*.py`，避免膨胀现有 `keyboards.py` 与 `proactive.py`。

---

## Proposed Changes

### 1. 数据模型、仓储与 Alembic 迁移

#### [NEW] [base.py](file:///Users/qingjl/Code/MemoFlow/src/db/base.py)
- 抽出 `class Base(DeclarativeBase): pass`，供 `models.py` 与 `tts_models.py` 共享，彻底避免循环导入。

#### [NEW] [tts_models.py](file:///Users/qingjl/Code/MemoFlow/src/db/tts_models.py)
定义三张 TTS 核心表，完全对齐 `LLMProvider` / `LLMModel` / `ChatLLMConfig` 的命名、索引与级联语义：
- **`TTSProvider` (`tts_providers`)**：
  - `id: Mapped[int]` (PK)
  - `name: Mapped[str]` (`String(64)`, unique)
  - `protocol: Mapped[str]` (`String(32)`, default `"openai_compat"`)
  - `api_base: Mapped[str]` (`String(256)`)
  - `api_key_enc: Mapped[str]` (`Text`，复用 `LLM_CONFIG_ENCRYPTION_KEY` 的 Fernet 加密)
  - `extra_headers: Mapped[dict[str, str]]` (`JSONB`, default `dict`)
  - `created_at` / `updated_at`
  - relationship `voices: Mapped[list[TTSVoice]]` (`cascade="all, delete-orphan"`)
- **`TTSVoice` (`tts_voices`)**：
  - `id: Mapped[int]` (PK)
  - `provider_id: Mapped[int]` (FK -> `tts_providers.id`, `ondelete="CASCADE"`)
  - `display_name: Mapped[str]` (`String(128)`)
  - `model_key: Mapped[str]` (`String(128)`，如 `fish-audio/s3-pro`)
  - `voice_id: Mapped[str]` (`String(128)`, default `""`，空字符串代表模型默认音色)
  - `emotion_syntax: Mapped[str]` (`String(32)`, default `"fish_s3"`；枚举 `"fish_s3"` / `"none"`)
  - `speed: Mapped[float]` (`Float`, default `1.0`)
  - `response_format: Mapped[str]` (`String(16)`, default `"opus"`；支持 `opus` / `mp3` / `wav`)
  - `price_per_m_bytes: Mapped[float]` (`Float`, default `0.0`，Credits / 1M UTF-8 bytes)
  - `created_at` / `updated_at`
  - relationship `provider: Mapped[TTSProvider]`
- **`ChatTTSConfig` (`chat_tts_configs`)**：
  - `chat_id: Mapped[int]` (`BigInteger`, PK；`0` = 全局默认配置，非 `0` = 按群独立配置)
  - `enabled: Mapped[bool]` (`Boolean`, default `False`)
  - `voice_id: Mapped[int | None]` (FK -> `tts_voices.id`, `ondelete="SET NULL"`, nullable)
  - `auto_max_chars: Mapped[int | None]` (`Integer`, nullable；`chat_id=0` 缺失时回退 `settings.TTS_DEFAULT_AUTO_MAX_CHARS=80`；群级 `None` 继承全局，`0` 表示关闭短文本自动触发)
  - `explicit_max_chars: Mapped[int | None]` (`Integer`, nullable；`chat_id=0` 缺失时回退 `settings.TTS_DEFAULT_EXPLICIT_MAX_CHARS=300`；群级 `None` 继承全局)
  - `created_at` / `updated_at`
  - relationship `voice: Mapped[TTSVoice | None]`

#### [MODIFY] [models.py](file:///Users/qingjl/Code/MemoFlow/src/db/models.py)
- 改为从 `src/db/base.py` 导入 `Base`，并重导出 `TTSProvider`, `TTSVoice`, `ChatTTSConfig`。
- 在 `PersonaPreset` 中新增字段与关联：
  - `tts_voice_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("tts_voices.id", ondelete="SET NULL"), nullable=True)`
  - `tts_voice: Mapped["TTSVoice | None"] = relationship(foreign_keys=[tts_voice_id])`

#### [NEW] [0015_tts_support.py](file:///Users/qingjl/Code/MemoFlow/alembic/versions/0015_tts_support.py)
- `revision = "0015_tts_support"`，`down_revision = "0014_persona_presets"`。
- 创建 `tts_providers`、`tts_voices`、`chat_tts_configs` 及对应外键、索引、非负检查约束；为 `persona_presets` 添加 `tts_voice_id` 列及外键/索引，并提供完整对称的 `downgrade()`。

#### [NEW] [tts.py](file:///Users/qingjl/Code/MemoFlow/src/db/repositories/tts.py)
- 实现 `TTSRepository` 与单例 `tts_repo`（风格完全对齐 `LLMRepository`）：
  - 供应商 CRUD：`list_providers`、`get_provider`、`get_provider_by_name`、`create_provider`、`update_provider`、`delete_provider`
  - 音色 CRUD：`list_voices`、`get_voice`、`create_voice`、`update_voice`、`delete_voice`
  - 绑定配置读写：`get_chat_config(session, chat_id)`（预加载 `voice -> provider`）、`upsert_chat_config(session, chat_id, **kwargs)`、`get_effective_configs(session, chat_id)`（同时读取全局 `chat_id=0` 与本群配置）

#### [MODIFY] [repositories/\_\_init\_\_.py](file:///Users/qingjl/Code/MemoFlow/src/db/repositories/__init__.py) & [chat.py](file:///Users/qingjl/Code/MemoFlow/src/db/repositories/chat.py) & [persona.py](file:///Users/qingjl/Code/MemoFlow/src/db/repositories/persona.py)
- 导出 `TTSRepository`, `tts_repo`。
- `ChatRepository.get_chat` 预加载链扩展为 `selectinload(Chat.persona_preset).selectinload(PersonaPreset.tts_voice).selectinload(TTSVoice.provider)`。
- `PersonaPresetRepository` 的查询预加载 `tts_voice` 并支持更新 `tts_voice_id`。

#### [MODIFY] [config.py](file:///Users/qingjl/Code/MemoFlow/src/config.py)
- 新增轻量级全局默认运行参数（无需必填环境变量）：
  - `TTS_TIMEOUT: float = 25.0`
  - `TTS_DEFAULT_AUTO_MAX_CHARS: int = 80`
  - `TTS_DEFAULT_EXPLICIT_MAX_CHARS: int = 300`

---

### 2. TTS 核心服务层（协议抽象、配置解析、情绪提示词与脚本解析、计费）

#### [NEW] [types.py](file:///Users/qingjl/Code/MemoFlow/src/services/tts/types.py)
- 异常体系：`TTSError`、`TTSConfigError`、`TTSValidationError`、`TTSAuthError`、`TTSQuotaError`、`TTSProviderError`。
- 常量枚举：`SUPPORTED_TTS_PROTOCOLS`（`{"openai_compat": "OpenAI 兼容协议"}`）、`EMOTION_SYNTAX_LABELS`（`{"fish_s3": "Fish S3 自然语言控制", "none": "无情绪标签"}`）、`SUPPORTED_AUDIO_FORMATS`（`("opus", "mp3", "wav")`）。
- 不可变数据模型：
  - `TTSRequest`（`text`, `model_key`, `voice_id`, `speed`, `response_format`, `extra_headers`, `timeout`）
  - `TTSAudioResult`（`audio_bytes`, `mime_type`, `file_ext`, `input_bytes`, `elapsed_seconds`）
  - `ResolvedTTSConfig`（包含解密后的 `api_key`、协议、音色来源标签 `voice_source: "group" | "persona" | "global"`、情绪语法、单价、生效的双阈值）
  - `TTSTriggerDecision`（`should_synthesize`, `mode: "auto" | "explicit" | "none"`, `script`, `spoken_char_count`, `notice: str | None`）

#### [NEW] [base.py](file:///Users/qingjl/Code/MemoFlow/src/services/tts/base.py)
- 定义 `BaseTTSProvider(ABC)`：
  ```python
  class BaseTTSProvider(ABC):
      protocol: str = "base"

      @abstractmethod
      async def synthesize(
          self,
          api_base: str,
          api_key: str,
          request: TTSRequest,
      ) -> TTSAudioResult:
          """执行异步语音合成，返回音频字节与元数据。"""
  ```

#### [NEW] [openai_compat.py](file:///Users/qingjl/Code/MemoFlow/src/services/tts/providers/openai_compat.py)
- 实现 `OpenAICompatTTSProvider(BaseTTSProvider)`（`protocol = "openai_compat"`）：
  - 使用 `httpx.AsyncClient(timeout=request.timeout)` 发送 `POST {api_base.rstrip('/')}/audio/speech`。
  - JSON Body：`model`, `input`, `voice`, `response_format`（必填）, `speed`（不传 `instructions`，保证 Fish Audio 兼容）。
  - 合并合法的 `extra_headers`（如 `X-Fish-Latency: normal`），禁止覆盖 `Authorization` / `Content-Type`。
  - 状态码精准映射：`401 -> TTSAuthError`、`402 -> TTSQuotaError`、`429 / 5xx / 网络超时 -> TTSProviderError`；非空音频响应校验（防御空字节返回）；日志记录 `X-Generation-Id`（如有）便于排错。
  - 计算 `input_bytes = len(request.text.encode("utf-8"))`。

#### [NEW] [factory.py](file:///Users/qingjl/Code/MemoFlow/src/services/tts/factory.py)
- `TTSProviderRegistry` + `register_tts_provider` / `get_tts_provider`，预注册 `OpenAICompatTTSProvider()`；未来扩展 `fish_native`、`elevenlabs`、`minimax` 等非 OpenAI 驱动时零改动业务代码。

#### [NEW] [config.py](file:///Users/qingjl/Code/MemoFlow/src/services/tts/config.py)
- 复用 `src/services/llm_config.py` 中的 `encrypt_api_key`、`decrypt_api_key`、`mask_api_key`。
- 实现 `resolve_chat_tts_config(session, chat_id, chat_record=None, tts_repo=default_tts_repo) -> ResolvedTTSConfig | None`：
  1. 读取全局配置 `ChatTTSConfig(chat_id=0)` 与群配置 `ChatTTSConfig(chat_id)`。
  2. 双开关守卫：若全局开关关闭或本群开关关闭，直接返回 `None`（Agent 提示词零注入）。
  3. 三级音色回退解析：**`群显式指定音色 > 群所绑定的预设人设音色 > 全局默认音色`**；若三者皆空则返回 `None`。
  4. 阈值继承：群级 `auto_max_chars` / `explicit_max_chars` 为 `None` 时继承全局值，再回退 `settings` 默认值。
  5. 安全解密 `provider.api_key_enc`（解密异常时记告警日志并优雅返回 `None`，不阻断正常文字对话）。
- 提供辅助解析函数 `resolve_voice_to_config(voice: TTSVoice) -> ResolvedTTSConfig`，供管理面板「🔊 试听测试」直接复用。

#### [NEW] [script.py](file:///Users/qingjl/Code/MemoFlow/src/services/tts/script.py)
负责 **提示词注入** 与 **`<tts>` 输出解析 / 清洗 / 长度判定**：
- `build_tts_prompt_section(tts_cfg: ResolvedTTSConfig) -> str`：
  - 仅在 `tts_cfg` 有效时由 `build_agent_system_prompt` 追加。
  - 规则清晰精简：
    1. **正文保持 100% 干净**：严禁在主回复正文中混入任何 `[happy]`、`[whispers]`、`<whisper>` 等语音控制标记。
    2. **何时输出 `<tts>` 尾块**：
       - 用户明确要求发语音/念出来/用某种语气说时，在回复最末尾附加 `<tts mode="explicit">...</tts>`；
       - 若本群开启短文本自动语音（`auto_max_chars > 0`）且你的回复本身是适合语音朗读的简短口语回复（正文不超过 `{auto_max_chars}` 字，不含代码/长列表/链接），在末尾附加 `<tts mode="auto">...</tts>`；
       - 普通长文本回答、纯事实查询列表、代码块等**不要**输出 `<tts>` 块。
    3. **语音稿写法**：
       - 写成自然口语（去除 Markdown 语法、URL、`[查看原文](msg:...)`、代码块与纯表情符号）。
       - 当 `emotion_syntax == "fish_s3"`：用自然语言方括号描述语气/情绪/停顿（如 `[gentle, warm tone]`、`[playful, chuckling softly]`、`[sighs lightly]`），局部重点词可用成对标签（`<whisper>...</whisper>`、`<soft>...</soft>`、`<emphasis>...</emphasis>`、`<slow>...</slow>`、`<fast>...</fast>`）；贴合群人设与语境，自然克制，不要逐词堆砌。
       - 当 `emotion_syntax == "none"`：只写自然纯口语文本，不要添加任何方括号或 XML 情绪标签。
- `parse_tts_directive(raw_reply: str, tts_cfg: ResolvedTTSConfig) -> tuple[str, TTSTriggerDecision]`：
  - 正则提取末尾（或防御性剥离任意位置）的 `<tts(?:\s+mode=["']?(auto|explicit)["']?)?>(.*?)</tts>` 及未闭合残留 `<tts...` 标签，确保 Telegram 正文绝对不会泄露原始 `<tts>` 标签。
  - `strip_emotion_markers(script: str) -> str`：剥离 Fish S3 `[...]` 自然语言指令与 `<whisper>/<soft>/<emphasis>/<fast>/<slow>/<stress>/<forceful>` 成对标签，再清理空白，用于精确计算**实际朗读字数** `spoken_char_count`（不让情绪标签挤占用户的字数配额！）。
  - 判定状态机（控制流扁平）：
    - `mode == "explicit"`：
      - 若 `spoken_char_count == 0` → 不合成；
      - 若 `spoken_char_count > explicit_max_chars` → 不合成，返回 `notice = f"🔇 语音内容超过本群上限（{tts_cfg.explicit_max_chars} 字），本次仅发送文字回复。"`；
      - 否则 → 触发合成（若 `emotion_syntax == "none"` 则预先剥离误加的情绪标签）。
    - `mode == "auto"`：
      - 若 `auto_max_chars <= 0` 或 `spoken_char_count == 0` 或 `spoken_char_count > auto_max_chars` → 静默跳过；
      - 否则 → 触发合成。
    - 无 `<tts>` 块时的短文本自动兜底：
      - 若 `auto_max_chars > 0`，检查 `display_text` 是否不含代码块（```` ``` ````）且非纯链接，清洗 Markdown/链接/消息锚点后得到 `plain_fallback`；若 `0 < len(plain_fallback) <= auto_max_chars`，自动以 `mode="auto"` 触发合成！

#### [NEW] [service.py](file:///Users/qingjl/Code/MemoFlow/src/services/tts/service.py)
- `TTSService` 与单例 `tts_service`：
  - `synthesize(tts_cfg: ResolvedTTSConfig, script: str, scene: str = "tts") -> tuple[TTSAudioResult, LLMCallUsage]`
  - 通过 `get_tts_provider(tts_cfg.protocol)` 调度对应协议驱动执行合成。
  - 按 `calculate_tts_credits(input_bytes, tts_cfg.price_per_m_bytes)` 生成 `LLMCallUsage(provider_name=..., model_key=..., prompt_tokens=0, cached_tokens=0, completion_tokens=0, credits_cost=..., scene=scene)`。
  - 输出结构化日志（chat/provider/model/voice/input_bytes/audio_bytes/elapsed/credits）。
  - `synthesize_preview(voice: TTSVoice, sample_text: str | None = None)` 供超管面板试听使用。

#### [MODIFY] [billing.py](file:///Users/qingjl/Code/MemoFlow/src/services/billing.py)
- 新增纯函数 `calculate_tts_credits(input_bytes: int, price_per_m_bytes: float) -> float`：`max(0.0, input_bytes * price_per_m_bytes / 1_000_000.0)`，统一计费 Single Source of Truth。

---

### 3. Agent 提示词注入与三入口统一交付层

#### [MODIFY] [agent_prompt.py](file:///Users/qingjl/Code/MemoFlow/src/services/agent_prompt.py)
- `build_agent_system_prompt(...)` 增加可选参数 `tts_prompt_section: str | None = None`，当非空时在系统提示词末尾（`<group_persona>` 之后）拼入语音指令段；未开启 TTS 的群组提示词**逐字节零变化**。

#### [MODIFY] [agent.py](file:///Users/qingjl/Code/MemoFlow/src/services/agent.py)
- `AgentService.chat(...)` 与 `_build_initial_messages(...)` 增加可选参数 `tts_config: ResolvedTTSConfig | None = None`，仅在 `tts_config is not None` 时调用 `build_tts_prompt_section(tts_config)` 注入提示词。

#### [MODIFY] [typing.py](file:///Users/qingjl/Code/MemoFlow/src/bot/utils/typing.py)
- 新增 `keep_chat_action_alive(bot: Any, chat_id: int, action: str = "typing")`，`keep_typing_alive` 保留为薄包装（100% 向后兼容）。

#### [NEW] [voice_delivery.py](file:///Users/qingjl/Code/MemoFlow/src/bot/utils/voice_delivery.py)
统一封装 Telegram 语音+文本单气泡发送与三入口共用编排逻辑：
- `TELEGRAM_CAPTION_MAX_LENGTH = 1024`
- `safe_send_voice_with_text(bot, chat_id, audio_bytes, file_ext, display_text, reply_to_message_id=None, parse_mode="HTML") -> tuple[list[Message], list[Message]]`：
  - 返回 `(all_sent_messages, text_carrying_messages)`，确保记忆回推绝不重复入库。
  - 若 `display_text` 渲染后 HTML 长度与纯文本长度均 `<= 1024`：使用 `BufferedInputFile(audio_bytes, filename=f"voice.{file_ext}")` 调用 `bot.send_voice(chat_id, voice=..., caption=..., reply_to_message_id=..., parse_mode="HTML")`，复用与 `safe_send_message` 一致的降级阶梯（被回复消息已删则摘掉 `reply_to`；HTML 实体异常降级纯文本；若触发 `caption is too long` 自动拆成语音 + `safe_send_message`）。
  - 若 `display_text` 超过 1024 字符：先发纯语音条 `send_voice`，再紧跟 `safe_send_message` 发送完整文本。
- `prepare_and_synthesize_tts(bot, target_chat_id, raw_reply, tts_config, scene="tts") -> PreparedDelivery`：
  - 执行 `parse_tts_directive` 剥离 `<tts>` 块得到干净 `clean_text` 与 `TTSTriggerDecision`。
  - 若需合成：启动 `keep_chat_action_alive(bot, target_chat_id, action="record_voice")`（finally 确保停止），调用 `tts_service.synthesize(...)`；
  - 异常捕获与降级：合成失败不抛异常，记警告日志；若为 `explicit` 触发则附带 `🔇 语音生成暂时失败，已改为文字回复。`，若为 `auto` 触发则静默降级纯文本。

#### [MODIFY] [chat_helpers.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/chat_helpers.py) & [chat.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/chat.py)
- `ChatAgentContext` 新增字段 `tts_cfg: ResolvedTTSConfig | None = None`，在 `load_chat_agent_context` 的同一次短只读事务内调用 `resolve_chat_tts_config` 加载（不增加额外 DB 事务）。
- `_run_agent_chat_turn` 将 `tts_config=ctx.tts_cfg` 透传给 `agent_service.chat`。
- `_send_and_stream_reply` 接入 `prepare_and_synthesize_tts`：
  1. 剥离 `<tts>` 并（若触发）完成合成；
  2. 若合成成功且有 `tts_usage`，先追加进 `reply_content.usage_records` 与 `total_credits`，再执行 `settle_usage_and_append_footer`（积分尾巴自然包含本次 TTS 消耗）；
  3. 有音频则调用 `safe_send_voice_with_text`，否则调用 `safe_send_message`；
  4. 将 `text_carrying_messages` 与 `clean_reply` 推入 Redis Stream（记忆中仅存 1 份干净文本，无 `<tts>` 残留、无重复入库）。

#### [MODIFY] [proactive_worker.py](file:///Users/qingjl/Code/MemoFlow/src/workers/proactive_worker.py)
- 在 `_load_execution_context` 的短只读事务内一并加载 `tts_cfg = await resolve_chat_tts_config(session, parsed.chat_id)`。
- `_generate_reply` 透传 `tts_config=tts_cfg`。
- `_deliver_proactive_reply` 接入 `prepare_and_synthesize_tts(..., scene="proactive_tts")`：
  - 若合成成功，独立落账 `proactive_tts` 用量流水（`counts_toward_quota=False`，与主动发言既有口径一致），并调用 `safe_send_voice_with_text` 发送单气泡语音+文本；
  - 失败静默降级为 `safe_send_message`，保持主动发言高可靠。

#### [MODIFY] [proxy.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/admin/proxy.py)
- `_load_proxy_context` 同步加载目标群的 `tts_cfg`。
- `_execute_proxy_turn` 透传 `tts_config=tts_cfg` 给 `agent_service.chat`。
- `_send_proxy_success_reply` 接入 `prepare_and_synthesize_tts(..., scene="admin_proxy_tts")`，将合成结果通过 `safe_send_voice_with_text` 发回超管私聊（记录 `admin_proxy_tts` 流水，`counts_toward_quota=False`），方便超管在私聊中端到端验证目标群的音色与情绪控制效果。

---

### 4. 超管私聊控制台面板（全面板化管理）

所有新代码拆分到独立子模块，保持每个文件 ≤ 350 行：

#### [MODIFY] [states.py](file:///Users/qingjl/Code/MemoFlow/src/bot/states.py)
- 新增 `AdminTTSInputState(StatesGroup)`：`waiting_input = State()`（通过 state data 中的 `tts_action` / `entity_id` / `chat_id` 路由，与 `AdminPanelInputState` 彻底解耦）。

#### [NEW] [tts_keyboards.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/admin/tts_keyboards.py)
渲染文本（受控 HTML，动态字段全部 `html.escape`）与内联键盘：
- **全局语音与 TTS 总览 (`adm:ttshub`)**：展示全局总开关、全局默认音色、全局默认双阈值（自动 `80` 字 / 主动 `300` 字）及已注册 TTS 供应商列表。
- **TTS 供应商详情 (`adm:ttsprov:{id}`)**：展示名称、协议类型（`openai_compat`）、API Base、掩码 Key、自定义扩展头（如 `X-Fish-Latency`）、旗下音色列表，提供编辑/新增音色/删除（二次确认）按钮。
- **TTS 音色详情 (`adm:ttsvoice:{id}`)**：展示名称、`model_key`、`voice_id`、情绪语法（`fish_s3` / `none`）、语速、音频格式（`opus` / `mp3` / `wav`）、单价（Credits/1M 字节），提供字段编辑、切换情绪语法、切换格式、**`🔊 试听测试`**、设为全局默认、删除按钮。
- **按群语音设置子面板 (`adm:ttsmenu:{chat_id}`)**：展示全局总开关状态、本群开关、当前实际生效音色及其来源（群组覆盖 / 预设人设 / 全局默认）、本群自动阈值与主动上限（含继承标注），提供开关切换、选择群覆盖音色/恢复继承、修改双阈值、**`🔊 试听当前生效音色`**。
- **音色选择器 (`adm:ttspick:...`)**：复用支持全局默认 / 群组覆盖 / 预设人设三种目标绑定。

#### [NEW] [tts_hub.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/admin/tts_hub.py)
- 处理全局总览、全局总开关切换、TTS 供应商 CRUD、TTS 音色 CRUD、音色属性切换、以及 **`🔊 试听测试`**（调用 `tts_service.synthesize_preview` 直接在私聊发送一条带情绪示例的 `send_voice` 语音条！）。

#### [NEW] [tts_chat.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/admin/tts_chat.py)
- 处理群组设置面板中的「🔊 语音设置」子面板、按群开关、群级音色覆盖/恢复继承、群级双阈值配置与试听。

#### [NEW] [tts_inputs.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/admin/tts_inputs.py)
- 处理 `AdminTTSInputState.waiting_input` 的全部文本输入（含新增供应商 3 行格式输入并自动删除含 API Key 的私聊原消息、编辑 API Base/Key/Extra Headers JSON、新增/编辑音色字段、修改语速/单价/双阈值），严格校验合法性并在错误时保留输入状态允许重试。

#### [MODIFY] [keyboards.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/admin/keyboards.py) & [personas.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/admin/personas.py) & [persona_keyboards.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/admin/persona_keyboards.py) & [admin/\_\_init\_\_.py](file:///Users/qingjl/Code/MemoFlow/src/bot/handlers/admin/__init__.py)
- 控制台首页 `_build_root_keyboard` 第三行追加 `🔊 语音与 TTS`（`adm:ttshub`）。
- 群组设置首页 `_build_chat_menu_keyboard` 增加 `🔊 语音：已开 / 已关` 入口（`adm:ttsmenu:{cid}`），并在 `_render_chat_menu_text` 展示本群语音状态摘要。
- 预设人设详情面板展示已绑定的默认音色，并增加 `🔊 绑定默认音色` 按钮（`adm:persona:tts:{preset_id}`），点击复用 `tts_keyboards` 音色选择器绑定或清除。
- `admin/__init__.py` 按顺序注册 `tts_hub`、`tts_chat`、`tts_inputs`（位于 `proxy` 私聊兜底之前）。

---

## Verification Plan

### Automated Tests

全部新增单元测试使用 `pytest` + `pytest-asyncio` + `pytest-mock`（无需真实外部网络或真实数据库），并同步跑全量回归测试与代码规范检查：

1. **新增测试文件**：
   - `tests/test_tts_providers.py`：测试 `BaseTTSProvider` 注册工厂、`OpenAICompatTTSProvider` 请求体（显式 `response_format`、不发 `instructions`、`extra_headers` 透传、禁止覆写敏感头）、`401/402/429/500`/超时/空响应错误映射。
   - `tests/test_tts_script.py`：测试 `build_tts_prompt_section`（`fish_s3` vs `none`、`auto_max_chars=0` 仅主动模式）、`parse_tts_directive`（`<tts mode="explicit">`、`<tts mode="auto">`、未闭合标签防御剥离、情绪标签剥离后字数精确计算、显式超限提示、短文本无 `<tts>` 兜底、代码块/纯链接不触发兜底、`emotion_syntax="none"` 清洗）。
   - `tests/test_tts_config_and_billing.py`：测试 `resolve_chat_tts_config` 三级音色回退优先级（群覆盖 > 人设默认 > 全局默认）、双开关守卫（全局关/群关）、双阈值继承与 `0` 值生效、`calculate_tts_credits` 计费精度与 `LLMCallUsage` 生成。
   - `tests/test_voice_delivery.py`：测试 `safe_send_voice_with_text` 单气泡 `send_voice(caption=...)`、HTML 实体降级、被回复消息缺失降级、超 1024 字自动拆分、TTS 失败时 `explicit` 带提示降级与 `auto` 静默降级、以及在 `chat.py` / `proactive_worker.py` / `proxy.py` 中的集成路径与记忆去重入库。
   - `tests/test_admin_tts.py`：测试超管面板 TTS 供应商/音色 CRUD、API Key 消息自动删除、试听测试回调、群级开关/音色/阈值面板、以及预设人设音色绑定回调。
2. **执行命令**：
   ```bash
   uv run pytest tests/test_tts_providers.py tests/test_tts_script.py tests/test_tts_config_and_billing.py tests/test_voice_delivery.py tests/test_admin_tts.py
   uv run pytest
   uv run ruff check src tests
   ```

### Manual Verification

用户可在本地或测试环境按以下路径实测 Fish Audio 端到端链路：
1. 执行数据库迁移：`uv run alembic upgrade head`，确认 `0015_tts_support` 迁移成功（并可选验证 `downgrade -1` 再 `upgrade head`）。
2. 私聊 Bot 发送 `/start` → 进入 **「🔊 语音与 TTS」**：
   - 新增供应商：名称 `Fish Audio`，API Base `https://api.fish.audio/compat/v1`，API Key 填 Fish Audio Key（确认原消息被自动删除）；
   - 新增音色：模型 `fish-audio/s3-pro`（或 `fish-audio/s3-pro-free`），`voice_id` 填目标音色 ID（或留空用默认音色），情绪语法选 `Fish S3 自然语言控制`，格式 `opus`；
   - 点击 **「🔊 试听测试」**，确认收到带自然情绪表现的 Telegram 原生语音条；
   - 将该音色设为全局默认，并开启全局 TTS 总开关。
3. （可选）进入 **「🎭 预设人设」**，为某个人设绑定专属音色。
4. 进入 **「📋 群组管理」→ 目标群 →「🔊 语音设置」**：开启本群语音开关，确认音色来源标注正确，并通过 **「💬 代理对话」** 或直接在群内实测：
   - **短文本自动触发**：发一句日常打招呼（如 `@bot 晚安`），确认合成期展示“正在录制语音…”，最终发出单个「语音条 + 干净文本 + 积分尾巴」气泡，正文无 `[...]` 或 `<tts>` 泄漏；
   - **主动要求语音**：发 `@bot 用温柔悄悄话的语气发语音安慰我一下`，确认 S3 Pro 出现明显的耳语/情绪变化；
   - **主动请求超上限**：发 `@bot 用语音给我写一篇 500 字的科幻小故事`，确认仅发文字并附带超限提示，未强行截断语音；
   - **长文本普通问答**：发复杂群聊历史检索提问，确认仅发纯文字，无多余语音打扰。
