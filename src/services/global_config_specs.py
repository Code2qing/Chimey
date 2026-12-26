"""全局运行期配置分类与元数据注册表（纯声明式 Single Source of Truth）。"""

from dataclasses import dataclass
from typing import Any, Literal

from src.services.user_memory.config_specs import (
    build_user_memory_category,
    build_user_memory_specs,
)

ValueType = Literal[
    "str", "optional_str", "multiline_str", "url", "optional_url",
    "optional_regex", "int", "optional_int", "float", "bool", "choice",
]

MIN_AGENT_MAX_ITERATIONS = 1
MAX_AGENT_MAX_ITERATIONS = 20
DEFAULT_AGENT_MAX_ITERATIONS = 8
DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH = 500


@dataclass(frozen=True, slots=True)
class ConfigCategoryMeta:
    """全局配置面板分类元信息。"""

    key: str
    title: str
    short_label: str
    description: str
    parent_category: str | None = None
    parent_callback: str | None = None
    parent_label: str | None = None
    host_direct: bool = False


@dataclass(frozen=True, slots=True)
class ConfigSpec:
    """单个全局配置项的权威元数据定义。"""

    key: str
    category: str
    label: str
    value_type: ValueType
    default: Any
    hint: str
    is_secret: bool = False
    unit: str = ""
    min_val: float | None = None
    max_val: float | None = None
    min_exclusive: bool = False
    choices: tuple[str, ...] = ()
    allow_empty_str: bool = False


GLOBAL_CONFIG_CATEGORIES: dict[str, ConfigCategoryMeta] = {
    "general": ConfigCategoryMeta(
        key="general",
        title="🧩 基础与问答",
        short_label="🧩 基础与问答",
        description="未激活群联系提示、单次工具轮数与回复消耗提示",
    ),
    "retrieval": ConfigCategoryMeta(
        key="retrieval",
        title="🧠 向量与检索",
        short_label="🧠 向量与检索",
        description="Embedding 向量开关/凭据/时间窗口与 Rerank 精排接口",
    ),
    "web_search": ConfigCategoryMeta(
        key="web_search",
        title="🌐 网络搜索",
        short_label="🌐 网络搜索",
        description="实时联网搜索开关、服务商、Tavily Key 与返回限制",
    ),
    "proactive": ConfigCategoryMeta(
        key="proactive",
        title="📣 主动发言引擎",
        short_label="📣 主动发言引擎",
        description="退避冷静期、实用求助规则、初筛与 Jev 语义初筛",
    ),
    "proactive_systemone": ConfigCategoryMeta(
        key="proactive_systemone",
        title="🤖 Jev 语义初筛",
        short_label="🤖 Jev 语义初筛",
        description="可选 Jev 兼容语义初筛接口、模型、密钥与阈值",
        parent_category="proactive",
    ),
    "llm": ConfigCategoryMeta(
        key="llm",
        title="🌐 模型与供应商",
        short_label="🌐 模型与供应商",
        description="LLM 对话调用超时（托管于模型与供应商中心）",
        parent_callback="adm:llmhub",
        parent_label="模型与供应商",
        host_direct=True,
    ),
    "vision": ConfigCategoryMeta(
        key="vision",
        title="🖼️ 看图缩放与超时",
        short_label="🖼️ 看图参数",
        description="看图缩放边长、JPEG 压缩质量与调用超时",
        parent_callback="adm:llmhub",
        parent_label="模型与供应商",
    ),
    "tts": ConfigCategoryMeta(
        key="tts",
        title="🔊 语音与 TTS",
        short_label="🔊 语音与 TTS",
        description="TTS 语音合成请求超时（托管于语音与 TTS 中心）",
        parent_callback="adm:ttshub",
        parent_label="语音与 TTS",
        host_direct=True,
    ),
    "pipeline": ConfigCategoryMeta(
        key="pipeline",
        title="🔧 流水线运维",
        short_label="🔧 流水线运维",
        description="进阶运维参数（一般保持默认即可）",
    ),
    "user_memory": build_user_memory_category(ConfigCategoryMeta),
}

_SPEC_LIST: tuple[ConfigSpec, ...] = (
    # 🧩 基础与问答
    ConfigSpec(
        key="default_language",
        category="general",
        label="默认界面语言",
        value_type="choice",
        default="auto",
        choices=("auto", "zh-cn", "en"),
        hint="控制实例默认界面语言：auto（优先 .env 种子或按客户端自动适配，兜底中文）/ zh-cn（简体中文）/ en（English）；单群可在基础设置中独立覆写",
    ),
    ConfigSpec(
        key="inactive_prompt_admin_username",
        category="general",
        label="未激活群联系管理员",
        value_type="optional_str",
        default=None,
        hint="请输入展示给未激活群的管理员用户名（可带或不带 @），发送 <code>-</code> 清除",
    ),
    ConfigSpec(
        key="llm_max_iterations",
        category="general",
        label="单次最多工具轮数",
        value_type="int",
        default=DEFAULT_AGENT_MAX_ITERATIONS,
        unit="轮",
        min_val=MIN_AGENT_MAX_ITERATIONS,
        max_val=MAX_AGENT_MAX_ITERATIONS,
        hint=f"单次问答最多调用几轮检索/搜索工具（{MIN_AGENT_MAX_ITERATIONS}~{MAX_AGENT_MAX_ITERATIONS}，默认 {DEFAULT_AGENT_MAX_ITERATIONS}；单群可在流控中覆盖）",
    ),
    ConfigSpec(
        key="usage_footer_mode",
        category="general",
        label="回复消耗提示",
        value_type="choice",
        default="auto",
        choices=("auto", "on", "off"),
        hint="控制群聊回复末尾是否显示 Credits/Tokens 消耗：auto（配了单价时自动显示）/ on（始终显示）/ off（始终隐藏）",
    ),
    # 🧠 向量与检索
    ConfigSpec(
        key="embedding_enabled",
        category="retrieval",
        label="Embedding 向量开关",
        value_type="bool",
        default=False,
        hint="开启后混合检索将启用向量语义召回，后台按从新到旧限速补齐窗口内分块的向量；关闭时仍保留全量纯文本分块与 BM25 检索",
    ),
    ConfigSpec(
        key="embedding_model",
        category="retrieval",
        label="Embedding 模型",
        value_type="optional_str",
        default=None,
        hint="请输入厂商原生向量模型 ID（如 <code>@cf/qwen/qwen3-embedding-0.6b</code>、<code>BAAI/bge-m3</code>，无需加 <code>openai/</code> 前缀），发送 <code>-</code> 清空",
    ),
    ConfigSpec(
        key="embedding_api_base",
        category="retrieval",
        label="Embedding API Base",
        value_type="optional_url",
        default=None,
        hint="请输入 OpenAI 兼容 Embedding 地址（如 <code>https://api.siliconflow.cn/v1</code> 或使用「🧭 Embedding 向导」自动拼装），发送 <code>-</code> 清空",
    ),
    ConfigSpec(
        key="embedding_api_key",
        category="retrieval",
        label="Embedding API Key",
        value_type="str",
        default="",
        is_secret=True,
        allow_empty_str=True,
        hint="请输入 Embedding API Key（私聊发送后将自动撤回并加密保存；发送 <code>-</code> 清空）",
    ),
    ConfigSpec(
        key="embedding_query_instruction",
        category="retrieval",
        label="Embedding Query 指令前缀",
        value_type="multiline_str",
        default="",
        allow_empty_str=True,
        hint="请输入检索 Query 前缀指令（默认为空；使用 Qwen3-Embedding 等非对称模型可填 <code>Instruct: 给定用户查询，检索出与之最相关的历史群聊记录或对话分块。\\nQuery: </code>，发送 <code>-</code> 清空）",
    ),
    ConfigSpec(
        key="embedding_recent_days",
        category="retrieval",
        label="向量化最近天数窗口",
        value_type="optional_int",
        default=90,
        unit="天",
        min_val=1,
        max_val=3650,
        hint="请输入后台 EmbeddingWorker 仅向量化最近 N 天内的分块（1 ~ 3650 整数，默认 90），发送 <code>-</code> 设为全量历史",
    ),
    ConfigSpec(
        key="rerank_enabled",
        category="retrieval",
        label="Rerank 精排开关",
        value_type="bool",
        default=False,
        hint="开启后混合检索第二阶段将调用 Rerank 模型重排",
    ),
    ConfigSpec(
        key="rerank_model",
        category="retrieval",
        label="Rerank 模型",
        value_type="optional_str",
        default=None,
        hint="请输入精排模型原生 ID（如 <code>@cf/baai/bge-reranker-base</code>、<code>BAAI/bge-reranker-v2-m3</code>），发送 <code>-</code> 清空",
    ),
    ConfigSpec(
        key="rerank_api_base",
        category="retrieval",
        label="Rerank API Base",
        value_type="optional_url",
        default=None,
        hint="请输入 Rerank 接口地址（支持填写基础地址或完整 <code>/rerank</code> 端点，也可使用「🧭 Rerank 向导」），发送 <code>-</code> 清空",
    ),
    ConfigSpec(
        key="rerank_api_key",
        category="retrieval",
        label="Rerank API Key",
        value_type="str",
        default="",
        is_secret=True,
        allow_empty_str=True,
        hint="请输入 Rerank API Key（私聊发送后将自动撤回并加密保存；发送 <code>-</code> 清空）",
    ),
    # 🌐 网络搜索
    ConfigSpec(
        key="web_search_enabled",
        category="web_search",
        label="网络搜索开关",
        value_type="bool",
        default=True,
        hint="开启后问答时可自动联网搜索最新信息（默认免 Key 使用 DuckDuckGo，配 Tavily Key 后自动优先）",
    ),
    ConfigSpec(
        key="web_search_provider",
        category="web_search",
        label="搜索服务商",
        value_type="choice",
        default="auto",
        choices=("auto", "tavily", "duckduckgo"),
        hint="可选 auto（优先 Tavily，未配 Key 自动降级 DuckDuckGo）/ tavily / duckduckgo",
    ),
    ConfigSpec(
        key="tavily_api_key",
        category="web_search",
        label="Tavily API Key",
        value_type="optional_str",
        default=None,
        is_secret=True,
        hint="请输入 Tavily API Key（私聊发送后将自动撤回并加密保存；发送 <code>-</code> 清空）",
    ),
    ConfigSpec(
        key="web_search_max_results",
        category="web_search",
        label="搜索结果条数",
        value_type="int",
        default=5,
        unit="条",
        min_val=1,
        max_val=50,
        hint="请输入单次网络搜索默认返回条数（整数，1 ~ 50，默认 5）",
    ),
    ConfigSpec(
        key="web_search_timeout",
        category="web_search",
        label="搜索超时时间",
        value_type="float",
        default=8.0,
        unit="s",
        min_val=0.0,
        max_val=120.0,
        min_exclusive=True,
        hint="请输入网络搜索请求超时秒数（0 ~ 120 正数，默认 8.0）",
    ),
    ConfigSpec(
        key="web_search_content_max_length",
        category="web_search",
        label="单条摘要截断长度",
        value_type="int",
        default=500,
        unit="字",
        min_val=50,
        max_val=10000,
        hint="请输入单条搜索结果内容截断字符数（整数，50 ~ 10000，默认 500）",
    ),
    # 📣 主动发言引擎
    ConfigSpec(
        key="proactive_rejection_cooldown_seconds",
        category="proactive",
        label="决策被拒退避冷静期",
        value_type="int",
        default=300,
        unit="s",
        min_val=0,
        max_val=86400 * 7,
        hint="请输入打分被拒或保持沉默后的退避秒数（0 表示关闭，最大 604800，默认 300）",
    ),
    ConfigSpec(
        key="proactive_generation_failure_cooldown_seconds",
        category="proactive",
        label="LLM 失败退避冷静期",
        value_type="int",
        default=300,
        unit="s",
        min_val=0,
        max_val=86400 * 7,
        hint="请输入主 LLM 生成异常后的退避秒数（0 表示关闭，最大 604800，默认 300）",
    ),
    ConfigSpec(
        key="proactive_utility_keywords_regex",
        category="proactive",
        label="实用意图正则覆盖",
        value_type="optional_regex",
        default=None,
        hint="请输入自定义正则表达式以覆盖内置实用求助规则，发送 <code>-</code> 恢复内置正则",
    ),
    ConfigSpec(
        key="proactive_stage1_context_window",
        category="proactive",
        label="初筛参考上文",
        value_type="int",
        default=4,
        unit="条",
        min_val=0,
        max_val=50,
        hint="传给语义初筛的最近群聊上文条数（0~50，默认 4）",
    ),
    ConfigSpec(
        key="proactive_stage1_max_text_length",
        category="proactive",
        label="初筛单条字数上限",
        value_type="int",
        default=100,
        unit="字",
        min_val=0,
        max_val=10000,
        hint="允许进入主动插话初筛的单条消息最大字数（0 不限制，默认 100）",
    ),
    ConfigSpec(
        key="proactive_stream_max_age_seconds",
        category="proactive",
        label="积压消息跳过阈值",
        value_type="float",
        default=120.0,
        unit="s",
        min_val=0.0,
        max_val=86400.0,
        hint="超过该秒数的积压旧消息将跳过主动评估（0 不限制，默认 120）",
    ),
    # 🤖 Jev 语义初筛子页
    ConfigSpec(
        key="proactive_stage1_systemone_enabled",
        category="proactive_systemone",
        label="Jev 语义初筛开关",
        value_type="bool",
        default=False,
        hint="开启后正则未命中时调用外部 Jev 兼容接口 (/v1/systemone) 做语义初筛",
    ),
    ConfigSpec(
        key="proactive_stage1_systemone_url",
        category="proactive_systemone",
        label="Jev 接口地址",
        value_type="optional_url",
        default=None,
        hint="请输入 Jev 兼容服务基础地址（<code>http://</code> 或 <code>https://</code> 开头），发送 <code>-</code> 清空",
    ),
    ConfigSpec(
        key="proactive_stage1_systemone_api_key",
        category="proactive_systemone",
        label="Jev API Key",
        value_type="optional_str",
        default=None,
        is_secret=True,
        hint="请输入 Jev API Key（可选，发送后自动撤回并加密保存；发送 <code>-</code> 清空）",
    ),
    ConfigSpec(
        key="proactive_stage1_systemone_model",
        category="proactive_systemone",
        label="Jev 模型名",
        value_type="str",
        default="vega-stage1",
        hint="请输入 Jev 请求模型名（默认 <code>vega-stage1</code>）",
    ),
    ConfigSpec(
        key="proactive_stage1_systemone_timeout",
        category="proactive_systemone",
        label="Jev 超时",
        value_type="float",
        default=5.0,
        unit="s",
        min_val=0.0,
        max_val=120.0,
        min_exclusive=True,
        hint="请输入 Jev HTTP 请求超时秒数（0 ~ 120 正数，默认 5.0）",
    ),
    ConfigSpec(
        key="proactive_stage1_systemone_threshold",
        category="proactive_systemone",
        label="Jev 命中阈值",
        value_type="float",
        default=0.6,
        min_val=0.0,
        max_val=1.0,
        hint="请输入 Jev 判定命中阈值（0.0 ~ 1.0 之间小数，默认 0.6）",
    ),
    # 🌐 LLM 对话调用参数（托管于模型与供应商中心主面板）
    ConfigSpec(
        key="llm_timeout",
        category="llm",
        label="LLM 调用超时",
        value_type="float",
        default=120.0,
        unit="s",
        min_val=0.0,
        max_val=600.0,
        min_exclusive=True,
        hint="请输入主问答与插话判断模型单次调用超时秒数（0 ~ 600 正数，默认 120.0；建连超时上限保持 15s）",
    ),
    # 🖼️ 视觉转写参数（归属模型与供应商子页）
    ConfigSpec(
        key="vision_max_dimension",
        category="vision",
        label="图片最大边长",
        value_type="int",
        default=1280,
        unit="px",
        min_val=128,
        max_val=8192,
        hint="请输入视觉转写前图片长边缩放上限像素（整数，128 ~ 8192，默认 1280）",
    ),
    ConfigSpec(
        key="vision_jpeg_quality",
        category="vision",
        label="JPEG 压缩质量",
        value_type="int",
        default=85,
        min_val=1,
        max_val=100,
        hint="请输入视觉转写图片 JPEG 压缩质量（1 ~ 100 整数，默认 85）",
    ),
    ConfigSpec(
        key="vision_timeout",
        category="vision",
        label="视觉调用超时",
        value_type="float",
        default=30.0,
        unit="s",
        min_val=0.0,
        max_val=300.0,
        min_exclusive=True,
        hint="请输入视觉模型单次调用超时秒数（0 ~ 300 正数，默认 30.0）",
    ),
    # 🔊 语音与 TTS 参数（托管于语音与 TTS 中心主面板）
    ConfigSpec(
        key="tts_timeout",
        category="tts",
        label="TTS 合成超时",
        value_type="float",
        default=25.0,
        unit="s",
        min_val=0.0,
        max_val=300.0,
        min_exclusive=True,
        hint="请输入单次 TTS 语音合成 HTTP 超时秒数（0 ~ 300 正数，默认 25.0）",
    ),
    # 🔧 流水线运维
    ConfigSpec(
        key="redis_stream_retention_days",
        category="pipeline",
        label="Stream 消息保留天数",
        value_type="int",
        default=3,
        unit="天",
        min_val=1,
        max_val=365,
        hint="请输入 Redis Stream 写入裁剪保留天数（整数，1 ~ 365，默认 3）",
    ),
    ConfigSpec(
        key="stream_pending_sweep_seconds",
        category="pipeline",
        label="Pending 巡检间隔",
        value_type="float",
        default=60.0,
        unit="s",
        min_val=1.0,
        max_val=86400.0,
        hint="请输入 IngestionWorker 定期重捞 pending 的间隔秒数（1 ~ 86400，默认 60）",
    ),
    ConfigSpec(
        key="chunker_single_message_max_length",
        category="pipeline",
        label="切片单条最大字数",
        value_type="int",
        default=DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH,
        unit="字",
        min_val=50,
        max_val=10000,
        hint="请输入会话分块中单条消息写入 search_text 及动态拼装分块正文时的截断上限字数（50 ~ 10000 整数，默认 500）",
    ),
    *build_user_memory_specs(ConfigSpec),
)

GLOBAL_CONFIG_SPECS: dict[str, ConfigSpec] = {spec.key: spec for spec in _SPEC_LIST}


def get_specs_by_category(category: str) -> list[ConfigSpec]:
    """按注册顺序返回指定分类下的所有全局配置元数据。"""
    return [spec for spec in _SPEC_LIST if spec.category == category]
