"""原生 httpx 多协议 LLM 客户端统一对外导出。"""

from src.services.llm.base import BaseLLMProtocol, build_http_timeout
from src.services.llm.errors import (
    LLMAuthError,
    LLMError,
    LLMRateLimitError,
    LLMRequestError,
)
from src.services.llm.factory import (
    close_llm_http_clients,
    get_llm_protocol,
    get_shared_http_client,
    llm_complete,
    llm_list_models,
    llm_test_connection,
)
from src.services.llm.types import (
    DEFAULT_LLM_CONNECT_TIMEOUT,
    DEFAULT_LLM_PROTOCOL,
    DEFAULT_LLM_TIMEOUT,
    LLM_PROTOCOL_LABELS,
    SUPPORTED_LLM_PROTOCOLS,
    LLMChoice,
    LLMCompletionRequest,
    LLMMessage,
    LLMResponse,
    LLMToolCall,
    LLMUsage,
    RemoteModelInfo,
    ToolCallFunction,
    get_llm_protocol_label,
    normalize_llm_protocol,
)

__all__ = [
    "DEFAULT_LLM_CONNECT_TIMEOUT",
    "DEFAULT_LLM_PROTOCOL",
    "DEFAULT_LLM_TIMEOUT",
    "LLM_PROTOCOL_LABELS",
    "SUPPORTED_LLM_PROTOCOLS",
    "BaseLLMProtocol",
    "LLMAuthError",
    "LLMChoice",
    "LLMCompletionRequest",
    "LLMError",
    "LLMMessage",
    "LLMRateLimitError",
    "LLMRequestError",
    "LLMResponse",
    "LLMToolCall",
    "LLMUsage",
    "RemoteModelInfo",
    "ToolCallFunction",
    "build_http_timeout",
    "close_llm_http_clients",
    "get_llm_protocol",
    "get_llm_protocol_label",
    "get_shared_http_client",
    "llm_complete",
    "llm_list_models",
    "llm_test_connection",
    "normalize_llm_protocol",
]
