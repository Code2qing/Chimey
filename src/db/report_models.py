"""群聊零成本定期报告（日报 / 周报 / 月报）配置与发送游标 ORM 模型。"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base

DEFAULT_REPORT_MIN_MESSAGES = 10
MIN_REPORT_MIN_MESSAGES = 1
MAX_REPORT_MIN_MESSAGES = 10000

REPORT_PERIOD_ATTR_MAP: dict[str, str] = {
    "daily": "last_daily_period",
    "weekly": "last_weekly_period",
    "monthly": "last_monthly_period",
}
REPORT_ENABLED_ATTR_MAP: dict[str, str] = {
    "daily": "daily_enabled",
    "weekly": "weekly_enabled",
    "monthly": "monthly_enabled",
}


class ChatReportConfig(Base):
    """按群配置的日报 / 周报 / 月报零点定时推送开关与防重游标表。"""

    __tablename__ = "chat_report_configs"

    chat_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("chats.chat_id", ondelete="CASCADE"),
        primary_key=True,
    )
    daily_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    weekly_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    monthly_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    min_messages: Mapped[int] = mapped_column(
        Integer,
        default=DEFAULT_REPORT_MIN_MESSAGES,
        server_default=str(DEFAULT_REPORT_MIN_MESSAGES),
        nullable=False,
    )
    last_daily_period: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_weekly_period: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_monthly_period: Mapped[str | None] = mapped_column(String(16), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        CheckConstraint(
            f"min_messages >= {MIN_REPORT_MIN_MESSAGES} AND min_messages <= {MAX_REPORT_MIN_MESSAGES}",
            name="ck_chat_report_configs_min_messages_range",
        ),
    )
