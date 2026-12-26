"""员工模型

员工是排班的最小单位，归属于一个值班组。
state=1 表示参与值班，state=0 表示不参与（如请假、不再值班）。

【软删除】deleted_at 非空即「已删除」（从人员列表移出、不再排班，不代表离职）：
- 删除员工只打标记，不物理删。历史排班记录里的 employees 存的是当时的
  (id, name) 快照，统计按 id 匹配——物理删除后重建同名人员会拿到新 id，
  旧记录一条都匹配不上，历史统计直接断链。
- 姓名唯一只在「在册者」之间校验；已删除者不占名，
  因此同一个人回来时可以新建同名，再选择「接续历史」复用原 id。
"""
from datetime import datetime

from sqlalchemy import String, DateTime, Integer, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Employee(Base):
    __tablename__ = "employee"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(10), comment="姓名")
    # 组内排序号，用于组内展示顺序
    order_id: Mapped[int] = mapped_column(Integer, default=1, comment="组内排序")
    # 是否参与值班：1=值班 0=不值班
    state: Mapped[int] = mapped_column(Integer, default=1, comment="是否参与值班")
    # 所属组：删除组时置空
    group_id: Mapped[int | None] = mapped_column(
        ForeignKey("shift_group.id", ondelete="SET NULL"), nullable=True
    )
    # 软删除标记：非空表示已删除（移出列表），历史统计仍按 id 追溯
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp()
    )

    group: Mapped["ShiftGroup | None"] = relationship(back_populates="employees")
