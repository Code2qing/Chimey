"""用户记忆模块专属的全局配置分类与参数元数据（供 global_config_specs 组合引用）。"""

from __future__ import annotations

from typing import Any

from src.services.user_memory.constants import (
    DEFAULT_EXTRACT_BATCH_MAX_CHARS,
    DEFAULT_MEMORY_MIN_CONFIDENCE,
    DEFAULT_MEMORY_WORKER_INTERVAL_SECONDS,
    DEFAULT_STATUS_TTL_DAYS,
    MAX_STATUS_TTL_DAYS,
    MIN_STATUS_TTL_DAYS,
)


def build_user_memory_category(category_cls: type[Any]) -> Any:
    return category_cls(
        key="user_memory",
        title="🪪 用户记忆",
        short_label="🪪 用户记忆",
        description="短期状态过期天数、后台提炼置信度阈值、批次大小与巡检间隔",
    )


def build_user_memory_specs(spec_cls: type[Any]) -> tuple[Any, ...]:
    return (
        spec_cls(
            key="user_memory_status_ttl_days",
            category="user_memory",
            label="短期状态默认有效期",
            value_type="int",
            default=DEFAULT_STATUS_TTL_DAYS,
            unit="天",
            min_val=MIN_STATUS_TTL_DAYS,
            max_val=MAX_STATUS_TTL_DAYS,
            hint=(
                f"请输入 status 类别短期近况记忆默认保留天数"
                f"（{MIN_STATUS_TTL_DAYS}~{MAX_STATUS_TTL_DAYS}，默认 {DEFAULT_STATUS_TTL_DAYS}）"
            ),
        ),
        spec_cls(
            key="user_memory_min_confidence",
            category="user_memory",
            label="后台提炼最低置信度",
            value_type="float",
            default=DEFAULT_MEMORY_MIN_CONFIDENCE,
            min_val=0.1,
            max_val=1.0,
            hint="请输入后台异步提炼落库的最低置信度阈值（0.1 ~ 1.0，默认 0.75）",
        ),
        spec_cls(
            key="user_memory_extract_batch_max_chars",
            category="user_memory",
            label="后台提炼单批字数上限",
            value_type="int",
            default=DEFAULT_EXTRACT_BATCH_MAX_CHARS,
            unit="字",
            min_val=500,
            max_val=10000,
            hint="请输入后台提炼每次打包送审分块的文本字符上限（500 ~ 10000，默认 2500）",
        ),
        spec_cls(
            key="user_memory_worker_interval_seconds",
            category="user_memory",
            label="后台记忆巡检间隔",
            value_type="float",
            default=DEFAULT_MEMORY_WORKER_INTERVAL_SECONDS,
            unit="s",
            min_val=10.0,
            max_val=3600.0,
            hint="请输入 UserMemoryWorker 定期扫描过期状态与增量分块的间隔秒数（10 ~ 3600，默认 60）",
        ),
    )
