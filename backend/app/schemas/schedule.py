"""排班 Schema"""
from datetime import date
from pydantic import BaseModel, Field, ConfigDict


class ScheduleItemEmployee(BaseModel):
    """排班项中的员工信息"""
    id: int
    name: str


class ScheduleItem(BaseModel):
    """单日排班"""
    date: date
    day_type: str
    holiday_name: str | None = None
    # v2 双条线：该日所属条线（v1 记录无此字段）
    track_id: int | None = None
    track_name: str | None = None
    # 班次时段：该值班项覆盖的时段（旧记录/旧规则无此字段，按全天解释）
    slot_codes: list[str] | None = None
    slot_names: list[str] | None = None
    all_day: bool | None = None
    group_id: int | None = None
    group_name: str | None = None
    employees: list[ScheduleItemEmployee] = []


class ScheduleItemIn(ScheduleItem):
    """保存时的单日排班

    date 用 date 类型接收，由 Pydantic 保证格式必须是 YYYY-MM-DD。
    此前用裸 str，传入 "2026/07/01" 之类也能入库，而统计逻辑大量依赖
    日期字符串比较做过滤与排序，会静默出错且难以排查。
    落库前由 API 层统一转成 isoformat 字符串。
    """
    date: date


class ScheduleSave(BaseModel):
    """保存月度排班"""
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)
    schedule: list[ScheduleItemIn]
    # 生成排班时选择的起始组，随排班一起落库。
    # 此前不存这个字段，重新进入界面时只能回退到"第 1 组"，
    # 导致已保存月份的起始组显示错误。
    start_group_id: int | None = None
    # 乐观锁：客户端提交时带上读到的版本号，服务端不一致则拒绝（409）
    expected_version: int | None = Field(
        None, description="期望的当前版本号，用于并发冲突检测"
    )
    # 已封印的历史月份修改时需要的管理员二次验证一次性凭证
    step_up_token: str | None = None


class ScheduleGenerate(BaseModel):
    """生成排班请求

    v1（切换点前）：start_group_id 单线轮转。
    v2（切换点起）：track_starts 指定每条线的起始组 {track_id: group_id}。
    """
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)
    start_group_id: int | None = None
    track_starts: dict[int, int] | None = None
    start_date: date
    days: list[date]


class ScheduleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    year: int
    month: int
    schedule_json: list
    start_group_id: int | None = None
    group_snapshot: dict | None = None
    locked: bool = False
    version: int = 1
    # 排班规则版本：v1（旧规则，永久封印）/ v2（双条线）
    rule_version: str | None = None
    track_cursors: dict | None = None
