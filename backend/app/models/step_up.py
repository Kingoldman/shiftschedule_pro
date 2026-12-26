"""管理员二次验证（step-up）一次性限时凭证"""
from datetime import datetime

from sqlalchemy import String, Integer, DateTime, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class StepUpToken(Base):
    __tablename__ = "step_up_token"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # 只存原始凭证的 SHA-256，不落明文
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    admin_id: Mapped[int] = mapped_column(Integer, index=True)
    # 绑定操作范围：schedule:YYYY-MM / rule:<id>
    scope: Mapped[str] = mapped_column(String(64), index=True)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp()
    )
