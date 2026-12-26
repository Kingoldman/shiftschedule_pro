"""排班管理接口

规则版本（ScheduleRule，按生效月份切换）：
- legacy_single：旧单线全日期轮转；已保存记录永久封印（仅历史月份补排）。
- track_based：按条线分流轮转，按规则版本的班次时段与规则级 coverage_plan
  （归属条线 / off 无需值班 / 未安排留空），每条线绑定自己的组序列与轮转游标。
"""
import calendar
from datetime import date, timedelta
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_admin
from app.models.admin import Admin
from app.models.schedule import Schedule
from app.models.group import ShiftGroup
from app.models.employee import Employee
from app.models.day_info import DayInfo
from app.models.track import (
    ScheduleRule,
    Track,
    TrackGroup,
    RULE_KIND_TRACK_BASED,
)
from app.models.state_log import EmployeeStateLog
from app.models.audit_log import AuditLog
from app.services.schedule_service import (
    generate_schedule,
    generate_schedule_v2,
    compute_track_cursors,
    load_rule_tracks,
    get_earliest_data_month,
    normalize_slots,
    normalize_coverage_plan,
    coverage_warnings,
    track_has_coverage,
)
from app.api.stats import clear_stats_cache
from app.schemas.schedule import ScheduleSave, ScheduleOut, ScheduleGenerate
from app.services.step_up import (
    consume_step_up_token,
    schedule_scope,
    step_up_audit_note,
    verify_step_up_token,
)

router = APIRouter()


def _add_audit(
    db: Session,
    current: Admin | None,
    action: str,
    target_id: str = "",
    detail: str | None = None,
    target_type: str = "schedule",
) -> None:
    """记录一条操作审计日志"""
    db.add(
        AuditLog(
            actor=current.username if current else "",
            action=action,
            target_type=target_type,
            target_id=target_id,
            detail=detail,
        )
    )


def _all_rules(db: Session) -> list[ScheduleRule]:
    """全部规则版本（按生效月份升序）"""
    return (
        db.query(ScheduleRule)
        .order_by(ScheduleRule.effective_from.asc(), ScheduleRule.id.asc())
        .all()
    )


def _applicable_rule(db: Session, year: int, month: int) -> ScheduleRule | None:
    """某月适用的规则版本：生效月不晚于该月的最近版本

    若该月早于所有规则（异常场景）则回退到最早版本。
    """
    key = f"{year:04d}-{month:02d}"
    rule = (
        db.query(ScheduleRule)
        .filter(ScheduleRule.effective_from <= key)
        .order_by(ScheduleRule.effective_from.desc(), ScheduleRule.id.desc())
        .first()
    )
    if rule is None:
        rule = (
            db.query(ScheduleRule)
            .order_by(ScheduleRule.effective_from.asc(), ScheduleRule.id.asc())
            .first()
        )
    return rule


def _record_rule(db: Session, record: Schedule) -> ScheduleRule | None:
    """已保存排班记录所属的规则版本（优先按记录的 rule_version 查）"""
    if record.rule_version:
        rule = (
            db.query(ScheduleRule)
            .filter(ScheduleRule.code == record.rule_version)
            .first()
        )
        if rule:
            return rule
    return _applicable_rule(db, record.year, record.month)


def _is_sealed(db: Session, record: Schedule) -> bool:
    """旧单线规则记录封印判定：legacy_single 且已锁定 → 永久封印。

    解锁接口对旧规则记录直接 403，因此"未锁定的旧规则记录"只有一种来源：
    迁移时因数据损坏自动解封的记录（schedule_json 为空），它需要允许
    重新生成后再次保存并锁定，其余旧规则记录一律不可修改。
    """
    rule = _record_rule(db, record)
    legacy = rule is None or rule.kind != RULE_KIND_TRACK_BASED
    return legacy and bool(record.locked)


def _load_active_tracks(db: Session, rule_id: int) -> list[dict]:
    """加载规则版本下的条线及有效轮转序列（过滤空组）

    返回 [{"id","name","coverages","groups":[{"group_id","group_name"}]}]
    """
    result = []
    for t in load_rule_tracks(db, rule_id):
        groups = [
            {"group_id": g["group_id"], "group_name": g["group_name"]}
            for g in t["groups"] if g["employees"]
        ]
        result.append({
            "id": t["id"],
            "name": t["name"],
            "coverages": t["coverages"],
            "groups": groups,
        })
    return result


def _month_dates(y: int, m: int) -> list[date]:
    last_day = calendar.monthrange(y, m)[1]
    return [date(y, m, d) for d in range(1, last_day + 1)]


def _ensure_not_before_boundary(db: Session, year: int, month: int) -> None:
    """禁止通过接口进入早于最早数据边界的空月份"""
    earliest = get_earliest_data_month(db)
    if not earliest:
        return
    key = f"{year:04d}-{month:02d}"
    if key < earliest:
        raise HTTPException(
            status_code=400,
            detail=f"该月份早于最早有排班数据的月份（{earliest}），无法查看或生成",
        )


# 只读：排班管理页允许未登录访客查看，month-bounds 决定月份下限，必须匿名可读
@router.get("/month-bounds")
def month_bounds(db: Session = Depends(get_db)):
    """最早有数据的月份边界（前端月份选择器/上个月按钮据此限制不能更早）"""
    return {"earliest_month": get_earliest_data_month(db)}


def _track_day_counts(
    db: Session, all_tracks: list[dict], slots: list[dict], y: int, m: int
) -> dict[int, int]:
    """某月各条线的值班天数（用于跨月推进轮转游标）

    同一条线一天覆盖多个时段只算 1 天（游标当天只推进一次）。
    all_tracks 需包含 coverages 配置；未配置 day_info 的日期按星期兜底。
    """
    dates = _month_dates(y, m)
    infos = {
        d.date: d.day_type
        for d in db.query(DayInfo).filter(DayInfo.date.in_(dates)).all()
    }
    counts: dict[int, int] = {}
    for d in dates:
        dt = infos.get(d) or ("weekend" if d.weekday() >= 5 else "workday")
        for t in all_tracks:
            if (t.get("coverages") or {}).get(dt):
                counts[t["id"]] = counts.get(t["id"], 0) + 1
    return counts


@router.post("/generate", dependencies=[Depends(get_current_admin)])
def generate(body: ScheduleGenerate, db: Session = Depends(get_db)):
    """生成排班（不保存）

    条线规则月份要求 track_starts 指定每条线起始组；
    旧单线规则月份要求 start_group_id。
    前端调用此接口得到排班预览，用户确认后再调用 save 保存。
    """
    _ensure_not_before_boundary(db, body.year, body.month)
    rule = _applicable_rule(db, body.year, body.month)
    try:
        if rule and rule.kind == RULE_KIND_TRACK_BASED:
            if not body.track_starts:
                raise HTTPException(
                    status_code=400, detail="请为每条条线指定起始组"
                )
            result = generate_schedule_v2(
                db, rule.id, body.year, body.month, body.track_starts, body.days
            )
        else:
            if not body.start_group_id:
                raise HTTPException(status_code=400, detail="请指定起始组")
            if not db.get(ShiftGroup, body.start_group_id):
                raise HTTPException(status_code=400, detail="起始组不存在")
            result = generate_schedule(
                db, body.year, body.month, body.start_group_id, body.start_date, body.days
            )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"schedule": result}


# 只读：未保存月份的在屏预览（不落库）。排班管理页未登录可看，故匿名可访问
@router.get("/auto-preview/{year}/{month}")
def auto_preview(year: int, month: int, db: Session = Depends(get_db)):
    """自动预览排班（按适用规则版本分流）"""
    _ensure_not_before_boundary(db, year, month)
    rule = _applicable_rule(db, year, month)
    if rule and rule.kind == RULE_KIND_TRACK_BASED:
        return _auto_preview_track_rule(rule, year, month, db)
    return _auto_preview_v1(year, month, db)


def _auto_preview_v1(year: int, month: int, db: Session) -> dict:
    """v1 自动预览

    从最近有保存记录的月份推断起始组，生成当月预览。
    支持跨月连续：从最近的已保存月份开始，逐月模拟预览，
    确保未保存月份之间也按顺序接续（如7月最后是27组，8月从28组开始，
    8月最后是2组，则9月从3组开始）。
    """
    groups = db.query(ShiftGroup).order_by(ShiftGroup.order_id.asc()).all()
    if not groups:
        return {"schedule": [], "start_group_id": None}

    # 获取每个组的值班人数，过滤空组
    from sqlalchemy import func
    group_counts = dict(
        db.query(Employee.group_id, func.count(Employee.id))
        .filter(
            Employee.state == 1,
            Employee.group_id.isnot(None),
            Employee.deleted_at.is_(None),
        )
        .group_by(Employee.group_id)
        .all()
    )
    non_empty_groups = [g for g in groups if group_counts.get(g.id, 0) > 0]
    if not non_empty_groups:
        return {"schedule": [], "start_group_id": None}

    group_ids = [g.id for g in non_empty_groups]

    import calendar
    from app.models.day_info import DayInfo

    def _month_dates(y: int, m: int) -> list[date]:
        last_day = calendar.monthrange(y, m)[1]
        return [date(y, m, d) for d in range(1, last_day + 1)]

    # 1. 从当月往前搜索，找到最近的有排班记录的月份
    last_saved_group_id = None
    search_year, search_month = year, month
    for _ in range(24):
        if search_month == 1:
            prev_year, prev_month = search_year - 1, 12
        else:
            prev_year, prev_month = search_year, search_month - 1

        prev_record = (
            db.query(Schedule)
            .filter(Schedule.year == prev_year, Schedule.month == prev_month)
            .first()
        )
        if prev_record and prev_record.schedule_json:
            last_item = prev_record.schedule_json[-1]
            last_saved_group_id = last_item.get("group_id")
            break
        search_year, search_month = prev_year, prev_month

    # 2. 计算起始组
    if last_saved_group_id and last_saved_group_id in group_ids:
        idx = group_ids.index(last_saved_group_id)
        start_group_id = non_empty_groups[(idx + 1) % len(group_ids)].id
        # search_year/search_month 是搜索过程中最后停在的月份
        # 它是"最近保存月的下一个月"（因为找到保存月时 break，未更新 search_*）
        # 直接作为模拟起始月，不需要再 +1
        sim_year, sim_month = search_year, search_month
    else:
        # 无历史记录，从第一个非空组开始
        start_group_id = non_empty_groups[0].id
        sim_year, sim_month = year, month

    # 3. 逐月模拟：从最近保存月的下一个月到目标月，逐月生成预览以追踪末尾组
    while (sim_year, sim_month) < (year, month):
        # 计算下一个月
        next_month_date = date(sim_year, sim_month, 1) + timedelta(days=32)
        sim_year_next, sim_month_next = next_month_date.year, next_month_date.month

        # 生成当前模拟月的排班
        sim_dates = _month_dates(sim_year, sim_month)
        sim_to_arrange = [d.isoformat() for d in sim_dates]
        if sim_to_arrange:
            sim_result = generate_schedule(
                db, sim_year, sim_month, start_group_id,
                date.fromisoformat(sim_to_arrange[0]),
                [date.fromisoformat(d) for d in sim_to_arrange]
            )
            # 取该月最后一个值班组，作为下个月的起始
            if sim_result:
                last_g = sim_result[-1].get("group_id")
                if last_g and last_g in group_ids:
                    idx = group_ids.index(last_g)
                    start_group_id = non_empty_groups[(idx + 1) % len(group_ids)].id

        sim_year, sim_month = sim_year_next, sim_month_next

    # 4. 生成目标月的预览
    all_dates = _month_dates(year, month)
    to_arrange = [d.isoformat() for d in all_dates]

    if not to_arrange:
        return {"schedule": [], "start_group_id": start_group_id}

    start_date = date.fromisoformat(to_arrange[0])
    result = generate_schedule(
        db, year, month, start_group_id, start_date,
        [date.fromisoformat(d) for d in to_arrange]
    )
    return {"schedule": result, "start_group_id": start_group_id}


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _saved_track_day_count(record: Schedule, track_id: int) -> int:
    """已保存排班里某条线实际值班的天数（同一天多时段只算 1 天）"""
    dates = {
        item.get("date")
        for item in (record.schedule_json or [])
        if isinstance(item, dict) and item.get("track_id") == track_id
    }
    return len(dates)


def _auto_preview_track_rule(rule: ScheduleRule, year: int, month: int, db: Session) -> dict:
    """条线规则自动预览：每条线独立从自己的轮转游标续接

    起始组口径（对所有条线一致，逐线独立计算，互不影响）：
    - 规则版本尚无任何保存记录：从规则生效月起，每条线都从自己在条线配置中的
      第一个「有效组」（有值班人员、按 TrackGroup.order_id 排序）开始；若目标月
      是生效月之后的月份，则逐月按各线实际值班天数推演（因此 1 月排完直接看
      2 月也会自动从上次用完的下一组继续，不必先保存 1 月）。
    - 同一规则版本有保存记录：取该线最近一次有游标的保存月，起始组 = 该月末组
      在条线序列中的下一组；若中间还有未保存月份，继续按各线值班天数推演；
      中间某月已保存但该线没有游标（该月无值班项）时按实际 0 天处理，不阻断续接。
    - 某线已有保存记录但从未产生游标（如后来新增的条线）：从最近保存月的下个月
      起，从该线第一个有效组开始。
    - 游标组已被移出条线序列时不擅自回退，needs_manual=True，
      交由用户在界面上手动指定该线起始组。
    """
    slots = normalize_slots(rule.slots)
    all_tracks = load_rule_tracks(db, rule.id)
    # 覆盖计划唯一来源；未迁移数据从派生出的条线负责范围兜底
    if rule.coverage_plan is None:
        plan: dict[str, dict[str, object]] = {}
        for t in all_tracks:
            for dt, codes in (t.get("coverages") or {}).items():
                for code in codes:
                    plan.setdefault(dt, {}).setdefault(code, t["id"])
        plan = normalize_coverage_plan(plan, slots)
    else:
        plan = normalize_coverage_plan(rule.coverage_plan, slots)
    warnings = coverage_warnings(slots, plan)

    tracks = [
        {
            "id": t["id"],
            "name": t["name"],
            "coverages": t["coverages"],
            "groups": [
                {"group_id": g["group_id"], "group_name": g["group_name"]}
                for g in t["groups"] if g["employees"]
            ],
        }
        for t in all_tracks
    ]
    required = [t for t in tracks if track_has_coverage(t)]
    if not required:
        # 没有任何时段归属条线（全部 off 或未安排）：合法配置，当月无值班项
        return {
            "schedule": [], "track_starts": {}, "needs_manual": False,
            "tracks": tracks, "slots": slots, "warnings": warnings,
        }
    if any(not t["groups"] for t in required):
        # 有条线没配置可值班的组序列，无法自动生成
        return {
            "schedule": [], "track_starts": None, "needs_manual": True,
            "tracks": tracks, "slots": slots, "warnings": warnings,
        }

    target_ym = year * 12 + month
    saved_records = (
        db.query(Schedule)
        .filter(
            Schedule.rule_version == rule.code,
            Schedule.year * 12 + Schedule.month < target_ym,
        )
        .order_by((Schedule.year * 12 + Schedule.month).asc())
        .all()
    )
    saved_by_ym = {(r.year, r.month): r for r in saved_records}

    try:
        eff_y, eff_m = (int(x) for x in rule.effective_from.split("-"))
    except (TypeError, ValueError):
        eff_y, eff_m = year, month
    if (eff_y, eff_m) > (year, month):
        eff_y, eff_m = year, month

    def _advance_months(tid: int, idx: int, size: int, after_y: int, after_m: int) -> int:
        """从 after 月之后逐月推进到目标月之前：已保存月按实际条数，未保存月按推演天数"""
        y, m = after_y, after_m
        while True:
            y, m = _next_month(y, m)
            if (y, m) >= (year, month):
                break
            rec = saved_by_ym.get((y, m))
            if rec is not None:
                days = _saved_track_day_count(rec, tid)
            else:
                days = _track_day_counts(db, all_tracks, slots, y, m).get(tid, 0)
            idx = (idx + days) % size
        return idx

    track_starts: dict[int, int] = {}
    needs_manual = False

    for t in required:
        tid = t["id"]
        seq = t["groups"]            # 已过滤空组，与 generate_schedule_v2 的有效序列一致
        gids = [g["group_id"] for g in seq]
        size = len(gids)
        if size == 0:
            needs_manual = True
            continue

        latest_rec = None
        latest_gid = None
        for rec in reversed(saved_records):
            gid = (rec.track_cursors or {}).get(str(tid))
            if gid is not None:
                latest_rec = rec
                latest_gid = gid
                break

        if latest_rec is not None:
            if latest_gid not in gids:
                # 游标组已被移出当前条线序列：不擅自回退到其他组
                needs_manual = True
                continue
            idx = (gids.index(latest_gid) + 1) % size
            idx = _advance_months(tid, idx, size, latest_rec.year, latest_rec.month)
        elif saved_records:
            # 规则已有历史、该线从未有游标（如后来新增）：从最近保存月的下月起排
            last_rec = saved_records[-1]
            idx = _advance_months(tid, 0, size, last_rec.year, last_rec.month)
        else:
            # 规则尚无保存记录：从生效月起逐月推演，首月从第一个有效组开始
            idx = 0
            y, m = eff_y, eff_m
            while (y, m) < (year, month):
                rec = saved_by_ym.get((y, m))
                if rec is not None:
                    days = _saved_track_day_count(rec, tid)
                else:
                    days = _track_day_counts(db, all_tracks, slots, y, m).get(tid, 0)
                idx = (idx + days) % size
                y, m = _next_month(y, m)
        track_starts[tid] = gids[idx]

    if needs_manual or len(track_starts) < len(required):
        return {
            "schedule": [],
            "track_starts": track_starts or None,
            "needs_manual": True,
            "tracks": tracks,
            "slots": slots,
            "warnings": warnings,
        }

    all_dates = _month_dates(year, month)
    try:
        result = generate_schedule_v2(db, rule.id, year, month, track_starts, all_dates)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "schedule": result,
        "track_starts": track_starts,
        "needs_manual": False,
        "tracks": tracks,
        "slots": slots,
        "warnings": warnings,
    }


def _infer_start_group_id(schedule_json: list[dict] | None) -> int | None:
    """从排班结果反推起始组

    轮转规则是「起始组排第一个值班日」，所以第一个值班日所在的组就是起始组。
    仅用于兼容没有 start_group_id 的历史记录（该字段是后来才加的）。
    注意：只改内存中的响应对象，不写回数据库。
    """
    if not schedule_json:
        return None
    return schedule_json[0].get("group_id")


def _to_out(record: Schedule) -> ScheduleOut:
    """ORM 记录转响应体，起始组缺失时按排班结果反推"""
    out = ScheduleOut.model_validate(record)
    if out.start_group_id is None:
        out.start_group_id = _infer_start_group_id(record.schedule_json)
    return out


# 只读：查询已保存排班。未登录访客只读浏览排班管理页需要此接口
@router.get(
    "/{year}/{month}",
    response_model=ScheduleOut | None,
)
def get_schedule(year: int, month: int, db: Session = Depends(get_db)):
    """获取某月排班数据。不存在返回 null，前端按 null 显示"未排班"。"""
    _ensure_not_before_boundary(db, year, month)
    record = (
        db.query(Schedule)
        .filter(Schedule.year == year, Schedule.month == month)
        .first()
    )
    if record is None:
        return None
    return _to_out(record)


def _build_group_snapshot(db: Session) -> dict:
    """构建当前组/员工快照，保存排班时自动写入。

    【操作日志已移出快照】此前这里会顺带塞一份人员变更日志（state_logs），有两个问题：
    1. 语义错位——人员变动是全局时间线，不是「某月排班」的附属信息；
    2. 越堆越多——首次保存某月时没有 prev_record，日志过滤条件为空，
       会把全部历史日志一次性灌进该月快照，之后每次保存再追加增量。
    现在操作日志统一由 /api/audit 提供（读 AuditLog，含操作人），
    快照只保留「原样渲染历史排班所必需」的东西：当时的组、组内成员及其排序。

    last_log_id 仅作为「本次保存时人员变更日志的游标」留档，便于将来追溯，
    不再携带日志本体。
    """
    groups = db.query(ShiftGroup).order_by(ShiftGroup.order_id.asc()).all()
    groups_data = []
    for g in groups:
        emps = (
            db.query(Employee)
            .filter(Employee.group_id == g.id, Employee.deleted_at.is_(None))
            .order_by(Employee.order_id.asc())
            .all()
        )
        groups_data.append({
            "id": g.id,
            "name": g.name,
            "order_id": g.order_id,
            "employees": [
                {"id": e.id, "name": e.name, "state": e.state, "order_id": e.order_id}
                for e in emps
            ],
        })

    last_log_id = db.query(func.max(EmployeeStateLog.id)).scalar()

    return {
        "groups": groups_data,
        "last_log_id": last_log_id,
    }


def _fill_employees(schedule_data: list[dict], db: Session) -> list[dict]:
    """保存前自动填充 employees：如果某天的 employees 为空，按 group_id 查询"""
    for item in schedule_data:
        gid = item.get("group_id")
        emps = item.get("employees", [])
        if (not emps) and gid:
            db_emps = (
                db.query(Employee)
                .filter(
                    Employee.group_id == gid,
                    Employee.state == 1,
                    Employee.deleted_at.is_(None),
                )
                .order_by(Employee.order_id.asc())
                .all()
            )
            item["employees"] = [{"id": e.id, "name": e.name} for e in db_emps]
    return schedule_data


@router.post("/save", response_model=ScheduleOut)
def save_schedule(
    body: ScheduleSave,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """保存月度排班（覆盖式）

    保存前自动填充 employees 和 group_snapshot。
    已锁定的排班不允许覆盖。

    并发保护：客户端需把读取时拿到的 version 放进 expected_version。
    若库中版本已不一致，说明期间被改过，返回 409 让前端刷新，
    避免两个会话互相静默覆盖。
    """
    record = (
        db.query(Schedule)
        .filter(Schedule.year == body.year, Schedule.month == body.month)
        .first()
    )
    step_up_token = None
    if record and _is_sealed(db, record):
        # 已封印的历史月份默认不可改；管理员完成密码+确认短句的二次验证后，
        # 可凭一次性凭证临时修改一次，操作后仍保持封印
        step_up_token = verify_step_up_token(
            db,
            body.step_up_token,
            current.id if current else 0,
            schedule_scope(body.year, body.month),
        )
    elif record and record.locked:
        raise HTTPException(status_code=403, detail="排班已锁定，请先解锁再修改")

    # 乐观锁校验
    if record and body.expected_version is not None:
        if (record.version or 1) != body.expected_version:
            raise HTTPException(
                status_code=409,
                detail="排班已被其他会话修改，请刷新后重新保存",
            )

    # date 类型转回 isoformat 字符串再入库（JSON 无法序列化 date 对象）
    raw_data = []
    for item in body.schedule:
        data = item.model_dump()
        data["date"] = item.date.isoformat()
        raw_data.append(data)

    filled_data = _fill_employees(raw_data, db)
    snapshot = _build_group_snapshot(db)

    # 规则版本按月份适用规则判定，随排班一起落库
    rule = _applicable_rule(db, body.year, body.month)
    rule_version = rule.code if rule else "v1"
    is_track_rule = bool(rule and rule.kind == RULE_KIND_TRACK_BASED)

    if is_track_rule:
        # 条线规则：轮转游标以最终保存的数据为准（用户可能调整过个别日期）
        track_cursors = compute_track_cursors(db, rule.id, filled_data)
        start_group_id = None
    else:
        # 旧单线规则：起始组随排班一起保存，重新进入界面时才能回显当时的选择。
        # 没传（老客户端）或组已被删除时，按排班结果反推，
        # 避免回显到一个不存在/错误的组。
        track_cursors = None
        start_group_id = body.start_group_id
        if start_group_id is None or not db.get(ShiftGroup, start_group_id):
            start_group_id = _infer_start_group_id(filled_data)

    if record:
        record.schedule_json = filled_data
        record.group_snapshot = snapshot
        record.start_group_id = start_group_id
        record.rule_version = rule_version
        record.track_cursors = track_cursors
        record.version = (record.version or 1) + 1
        action = "update"
    else:
        record = Schedule(
            year=body.year,
            month=body.month,
            schedule_json=filled_data,
            group_snapshot=snapshot,
            start_group_id=start_group_id,
            rule_version=rule_version,
            track_cursors=track_cursors,
            version=1,
        )
        db.add(record)
        action = "create"

    detail = f"{'更新' if action == 'update' else '新建'}排班，共 {len(filled_data)} 天"
    if step_up_token is not None:
        consume_step_up_token(step_up_token)
        detail += "；" + step_up_audit_note(step_up_token)
    _add_audit(
        db,
        current,
        action,
        target_id=f"{body.year}-{body.month:02d}",
        detail=detail,
    )
    db.commit()
    db.refresh(record)
    clear_stats_cache(body.year, body.month)
    return _to_out(record)


@router.post("/{year}/{month}/lock")
def lock_schedule(
    year: int,
    month: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """锁定月度排班"""
    record = (
        db.query(Schedule)
        .filter(Schedule.year == year, Schedule.month == month)
        .first()
    )
    if not record:
        raise HTTPException(status_code=404, detail="排班记录不存在")
    record.locked = True
    _add_audit(db, current, "lock", target_id=f"{year}-{month:02d}", detail="锁定排班")
    db.commit()
    return {"locked": True}


@router.post("/{year}/{month}/unlock")
def unlock_schedule(
    year: int,
    month: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """解锁月度排班"""
    record = (
        db.query(Schedule)
        .filter(Schedule.year == year, Schedule.month == month)
        .first()
    )
    if not record:
        raise HTTPException(status_code=404, detail="排班记录不存在")
    if _is_sealed(db, record):
        raise HTTPException(
            status_code=403,
            detail="旧规则（v1）排班永久锁定，不能解锁重排",
        )
    record.locked = False
    _add_audit(db, current, "unlock", target_id=f"{year}-{month:02d}", detail="解锁排班")
    db.commit()
    return {"locked": False}


@router.delete("/{year}/{month}")
def delete_schedule(
    year: int,
    month: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """删除已保存的排班记录，恢复为自动预览状态"""
    record = (
        db.query(Schedule)
        .filter(Schedule.year == year, Schedule.month == month)
        .first()
    )
    if not record:
        raise HTTPException(status_code=404, detail="排班记录不存在")
    if _is_sealed(db, record):
        raise HTTPException(
            status_code=403,
            detail="旧规则（v1）排班永久锁定，不能删除",
        )
    if record.locked:
        raise HTTPException(status_code=403, detail="排班已锁定，请先解锁再删除")
    db.delete(record)
    _add_audit(
        db, current, "delete", target_id=f"{year}-{month:02d}", detail="删除排班记录"
    )
    db.commit()
    clear_stats_cache(year, month)
    return {"deleted": True}
