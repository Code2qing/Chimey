"""用户记忆与群公共常识的底层常量（无任何业务层依赖，供 DB 模型、仓储与服务层共享）。"""

from __future__ import annotations

MEMORY_MODE_OFF = "off"
MEMORY_MODE_EXPLICIT_ONLY = "explicit_only"
MEMORY_MODE_INTERACTIVE = "interactive"
MEMORY_MODE_AUTO_BACKGROUND = "auto_background"

USER_MEMORY_MODES: tuple[str, ...] = (
    MEMORY_MODE_OFF,
    MEMORY_MODE_EXPLICIT_ONLY,
    MEMORY_MODE_INTERACTIVE,
    MEMORY_MODE_AUTO_BACKGROUND,
)
DEFAULT_USER_MEMORY_MODE = MEMORY_MODE_OFF

USER_MEMORY_CATEGORIES: tuple[str, ...] = (
    "preference",
    "profile",
    "fact",
    "status",
)
CATEGORY_PRIORITY: dict[str, int] = {
    "preference": 0,
    "profile": 1,
    "status": 2,
    "fact": 3,
}

SOURCE_EXPLICIT = "explicit"
SOURCE_INFERRED = "inferred"
USER_MEMORY_SOURCES: tuple[str, ...] = (SOURCE_EXPLICIT, SOURCE_INFERRED)

STATUS_ACTIVE = "active"
STATUS_SUPERSEDED = "superseded"
STATUS_EXPIRED = "expired"
STATUS_DELETED = "deleted"
USER_MEMORY_STATUSES: tuple[str, ...] = (
    STATUS_ACTIVE,
    STATUS_SUPERSEDED,
    STATUS_EXPIRED,
    STATUS_DELETED,
)

GROUP_MEMORY_CATEGORIES: tuple[str, ...] = ("lore", "rule", "context")
DEFAULT_GROUP_MEMORY_CATEGORY = "context"

USER_MEMORY_CONTENT_MAX_LEN = 200
GROUP_MEMORY_CONTENT_MAX_LEN = 300
