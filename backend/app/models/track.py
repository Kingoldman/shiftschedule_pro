"""排班规则版本与条线模型

ScheduleRule（规则版本）：按生效月份切换的一套排班规则。
- kind='legacy_single'：旧单线轮转（所有日期共用全局组序列，保留用于历史补排，只读）
- kind='track_based'：按条线分流轮转；slots 定义该版本自己的班次时段列表
  （默认日间/夜间，可改名/增删，至少保留一个；旧单线规则不适用）

Track（条线）：归属某个规则版本。归属关系由 ScheduleRule.coverage_plan 单源决定：
每个 (日期性质, 时段) 最多归属一条线，也可标记 "off"（无需值班）或留空（未安排）。
Track.coverages / day_types 是旧的条线级覆盖列，仅保留作迁移来源，不再作为真源。
TrackGroup：条线-组关联，每条线手选部分组并独立排序，互不干扰。
"""
from datetime import datetime

from sqlalchemy import String, Integer, Boolean, DateTime, JSON, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

RULE_KIND_LEGACY_SINGLE = "legacy_single"
RULE_KIND_TRACK_BASED = "track_based"

# 日期性质及界面展示名（唯一定义，接口/校验/前端展示均以此为准）
DAY_TYPE_LABELS = {
    "workday": "工作日",
    "weekend": "周末",
    "holiday": "法定节假日",
    "vacation": "调休补班",
}


class ScheduleRule(Base):
    __tablename__ = "schedule_rule"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # 规则版本代号（v1、v2…），Schedule.rule_version 引用它
    code: Mapped[str] = mapped_column(String(10), unique=True, comment="规则版本代号")
    name: Mapped[str] = mapped_column(String(30), comment="规则版本名称")
    # 生效起始月（含），格式 YYYY-MM；某月适用生效月不晚于该月的最近版本
    effective_from: Mapped[str] = mapped_column(String(7), index=True, comment="生效起始月")
    kind: Mapped[str] = mapped_column(
        String(20), default=RULE_KIND_TRACK_BASED, comment="规则类型"
    )
    # 锁定标志：锁定后该规则版本的一切修改/删除操作均被拒绝
    locked: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False, comment="锁定标志"
    )
    # 班次时段列表（JSON）：[{"code": "day", "name": "日间"}, ...]
    slots: Mapped[list | None] = mapped_column(JSON, nullable=True, comment="班次时段列表")
    # 规则级覆盖计划（唯一归属源）：{day_type: {slot_code: track_id | "off"}}
    # 缺失键 = 未安排（仅提醒、生成留空）；"off" = 明确无需值班
    coverage_plan: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="日期性质×时段归属计划")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp()
    )


class Track(Base):
    __tablename__ = "track"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # 条线代号：仅作内部标识（历史种子为 weekend/workday），不参与日期分流判断
    code: Mapped[str] = mapped_column(String(20), unique=True, comment="条线代号")
    name: Mapped[str] = mapped_column(String(30), comment="显示名称")
    rule_id: Mapped[int | None] = mapped_column(Integer, index=True, comment="所属规则版本")
    # 旧的日期性质归属列（兼容迁移来源；新写入以 coverages 为准并同步本列）
    day_types: Mapped[list | None] = mapped_column(JSON, nullable=True, comment="负责的日期性质（旧列）")
    # 日期性质 × 时段覆盖矩阵：{"weekend": ["day","night"], ...}
    coverages: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="日期性质×时段覆盖矩阵")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp()
    )


class TrackGroup(Base):
    __tablename__ = "track_group"
    __table_args__ = (
        UniqueConstraint("track_id", "group_id", name="uq_track_group"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    track_id: Mapped[int] = mapped_column(Integer, index=True, comment="条线ID")
    group_id: Mapped[int] = mapped_column(Integer, index=True, comment="值班组ID")
    # 该组在本条线内的轮转顺序，1 开始；与全局 ShiftGroup.order_id 无关
    order_id: Mapped[int] = mapped_column(Integer, default=1, comment="条线内轮转顺序")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp()
    )
