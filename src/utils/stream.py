"""Redis Stream 通用小工具。"""

from datetime import UTC, datetime, timedelta


def retention_minid(days: int) -> str:
    """计算按时间裁剪的 MINID：只保留最近 `days` 天的消息。

    Stream 消息 ID 格式为 "<毫秒时间戳>-<序号>"，取 `days` 天前那一刻的
    "<ms>-0" 作为 MINID，XADD / XTRIM 会删掉 ID 更小的老消息。
    """
    cutoff_ms = int(
        (datetime.now(UTC) - timedelta(days=days)).timestamp() * 1000
    )
    return f"{cutoff_ms}-0"
