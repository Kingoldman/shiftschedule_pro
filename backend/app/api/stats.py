"""统计接口

支持按月、按年、累计、自定义区间统计。
调休补班（vacation）视为工作日一并统计。
"""
import time
import calendar
from datetime import date
from copy import deepcopy
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CurrentUser, assert_admin_or_self, get_current_admin, get_current_user
from app.models.schedule import Schedule
from app.services.schedule_service import (
    compute_statistics,
    compute_eligible_days,
    slot_label_of,
)

router = APIRouter()

# 调休补班视为工作日统计
STAT_DAY_TYPES = ["workday", "weekend", "holiday", "vacation"]

# 简易进程内缓存：key -> (result, timestamp)
_stats_cache: dict[str, tuple[dict, float]] = {}
_CACHE_TTL = 30  # 30秒缓存有效期


def clear_stats_cache(year: int | None = None, month: int | None = None):
    """清除统计缓存。指定年月则只清对应 key，否则清全部。"""
    if year is not None and month is not None:
        key = f"monthly_{year}_{month}"
        _stats_cache.pop(key, None)
    else:
        _stats_cache.clear()


def _normalize_day_type(item: dict) -> dict:
    """把调休补班统一视为工作日"""
    item = deepcopy(item)
    if item.get("day_type") == "vacation":
        item["day_type"] = "workday"
    return item


def _unique_day_count(items: list[dict]) -> int:
    """按唯一日期计数（同一天多条值班项只算 1 天）"""
    return len({
        item.get("date") or f"__idx_{i}" for i, item in enumerate(items)
    })


def _collect_items_in_range(
    records: list[Schedule],
    start: date | None = None,
    end: date | None = None,
) -> list[dict]:
    """从排班记录中收集指定区间内的条目，并把调休补班归一为工作日

    此前 yearly / custom / cumulative 三个接口各自内联了几乎相同的
    遍历与过滤逻辑（含一个从未被调用的 _collect_schedule_data），
    这里统一收敛成一个函数。start/end 传 None 表示不限制。
    """
    start_str = start.isoformat() if start else None
    end_str = end.isoformat() if end else None
    items: list[dict] = []
    for record in records:
        for item in record.schedule_json:
            item_date = item.get("date", "")
            if start_str and item_date < start_str:
                continue
            if end_str and item_date > end_str:
                continue
            if item.get("day_type") not in STAT_DAY_TYPES:
                continue
            items.append(_normalize_day_type(item))
    return items


def _collect_schedule_records(db: Session, start: date, end: date) -> list[Schedule]:
    """收集时间范围内的排班记录（含 group_snapshot）"""
    return (
        db.query(Schedule)
        .filter(
            (Schedule.year * 100 + Schedule.month) >= (start.year * 100 + start.month),
            (Schedule.year * 100 + Schedule.month) <= (end.year * 100 + end.month),
        )
        .all()
    )


def _enrich_with_eligible(db: Session, result: dict, schedule_items: list[dict], group_snapshot: dict | None = None) -> dict:
    """为 by_employee 中的每个员工添加 eligible_days 字段

    eligible 天数的计算范围仅限于已保存排班的日期，而非整个月/年。
    """
    emp_ids = [e["id"] for e in result.get("by_employee", [])]
    if not emp_ids:
        return result
    # 从排班数据中提取实际日期范围
    dates = [item.get("date") for item in schedule_items if item.get("date")]
    if not dates:
        return result
    start = date.fromisoformat(min(dates))
    end = date.fromisoformat(max(dates))
    eligible = compute_eligible_days(db, emp_ids, start, end, group_snapshot=group_snapshot)
    for emp in result["by_employee"]:
        eid = emp["id"]
        e = eligible.get(eid, {"workday": 0, "weekend": 0, "holiday": 0, "total": 0})
        emp["eligible_workday"] = e["workday"]
        emp["eligible_weekend"] = e["weekend"]
        emp["eligible_holiday"] = e["holiday"]
        emp["eligible_total"] = e["total"]
    return result


def _enrich_with_eligible_multi(
    db: Session,
    result: dict,
    records: list[Schedule],
    range_start: date | None = None,
    range_end: date | None = None,
) -> dict:
    """跨多月统计：逐月计算统计天数后累加。

    简化算法：排班以整月为单位，每月有值班记录的员工获得该月整月天数。
    不再依赖 group_snapshot 或 state_logs。
    """
    emp_ids = [e["id"] for e in result.get("by_employee", [])]
    if not emp_ids:
        return result

    total_eligible: dict[int, dict[str, int]] = {
        eid: {"workday": 0, "weekend": 0, "holiday": 0, "total": 0}
        for eid in emp_ids
    }

    for record in records:
        items = [
            _normalize_day_type(item)
            for item in record.schedule_json
            if item.get("day_type") in STAT_DAY_TYPES
        ]
        if not items:
            continue
        # 找出该月有值班记录的员工
        month_emp_ids = set()
        for item in items:
            for emp in item.get("employees", []):
                eid = emp.get("id")
                if eid and eid in total_eligible:
                    month_emp_ids.add(eid)
        if not month_emp_ids:
            continue
        dates = [item.get("date") for item in items if item.get("date")]
        if not dates:
            continue
        start = date.fromisoformat(min(dates))
        end = date.fromisoformat(max(dates))
        eligible = compute_eligible_days(db, list(month_emp_ids), start, end)
        for eid, e in eligible.items():
            if eid in total_eligible:
                total_eligible[eid]["workday"] += e.get("workday", 0)
                total_eligible[eid]["weekend"] += e.get("weekend", 0)
                total_eligible[eid]["holiday"] += e.get("holiday", 0)
                total_eligible[eid]["total"] += e.get("total", 0)

    for emp in result["by_employee"]:
        eid = emp["id"]
        e = total_eligible.get(eid, {"workday": 0, "weekend": 0, "holiday": 0, "total": 0})
        emp["eligible_workday"] = e["workday"]
        emp["eligible_weekend"] = e["weekend"]
        emp["eligible_holiday"] = e["holiday"]
        emp["eligible_total"] = e["total"]
    return result


@router.get("/monthly/{year}/{month}", dependencies=[Depends(get_current_admin)])
def get_monthly_stats(year: int, month: int, db: Session = Depends(get_db)):
    """获取某月排班统计"""
    cache_key = f"monthly_{year}_{month}"
    # 使用 dict.get() 原子操作避免多线程竞态：防止 in 检查后、[] 取值前被 clear_stats_cache 清除
    cached = _stats_cache.get(cache_key)
    if cached is not None:
        cached_result, cached_at = cached
        if time.time() - cached_at < _CACHE_TTL:
            return cached_result

    record = (
        db.query(Schedule)
        .filter(Schedule.year == year, Schedule.month == month)
        .first()
    )
    if not record:
        return {"by_employee": [], "by_day_type": {
            "workday": 0, "weekend": 0, "holiday": 0,
        }, "total_days": 0, "assignment_count": 0, "period_label": f"{year}年{month}月"}
    filtered = [_normalize_day_type(item) for item in record.schedule_json if item.get("day_type") in STAT_DAY_TYPES]
    result = compute_statistics(filtered)
    result["total_days"] = _unique_day_count(filtered)
    result["assignment_count"] = len(filtered)
    result["period_label"] = f"{year}年{month}月"

    # 优先使用该月保存时的快照
    result = _enrich_with_eligible(db, result, filtered, group_snapshot=record.group_snapshot)
    _stats_cache[cache_key] = (result, time.time())
    return result


@router.get("/yearly/{year}", dependencies=[Depends(get_current_admin)])
def get_yearly_stats(year: int, db: Session = Depends(get_db)):
    """获取某年排班统计"""
    start = date(year, 1, 1)
    end = date(year, 12, 31)
    records = _collect_schedule_records(db, start, end)
    all_items = _collect_items_in_range(records, start, end)
    if not all_items:
        return {"by_employee": [], "by_day_type": {
            "workday": 0, "weekend": 0, "holiday": 0,
        }, "total_days": 0, "assignment_count": 0, "period_label": f"{year}年"}
    result = compute_statistics(all_items)
    result["total_days"] = _unique_day_count(all_items)
    result["assignment_count"] = len(all_items)
    result["period_label"] = f"{year}年"
    result = _enrich_with_eligible_multi(db, result, records)
    return result


@router.get("/custom", dependencies=[Depends(get_current_admin)])
def get_custom_stats(
    start_date: date = Query(..., description="起始日期"),
    end_date: date = Query(..., description="结束日期"),
    db: Session = Depends(get_db),
):
    """自定义区间统计"""
    if end_date < start_date:
        return {"by_employee": [], "by_day_type": {
            "workday": 0, "weekend": 0, "holiday": 0,
        }, "total_days": 0, "assignment_count": 0, "period_label": "无效区间"}
    records = _collect_schedule_records(db, start_date, end_date)
    all_items = _collect_items_in_range(records, start_date, end_date)
    if not all_items:
        return {"by_employee": [], "by_day_type": {
            "workday": 0, "weekend": 0, "holiday": 0,
        }, "total_days": 0, "assignment_count": 0, "period_label": f"{start_date} ~ {end_date}"}
    result = compute_statistics(all_items)
    result["total_days"] = _unique_day_count(all_items)
    result["assignment_count"] = len(all_items)
    result["period_label"] = f"{start_date} ~ {end_date}"
    result = _enrich_with_eligible_multi(db, result, records, range_start=start_date, range_end=end_date)
    return result


@router.get("/cumulative", dependencies=[Depends(get_current_admin)])
def get_cumulative_stats(db: Session = Depends(get_db)):
    """累计统计（所有已保存的排班）"""
    records = (
        db.query(Schedule)
        .order_by(Schedule.year.asc(), Schedule.month.asc())
        .all()
    )
    all_items = _collect_items_in_range(records)

    if not all_items:
        return {"by_employee": [], "by_day_type": {
            "workday": 0, "weekend": 0, "holiday": 0,
        }, "total_days": 0, "assignment_count": 0, "period_label": "累计", "period_range": ""}
    result = compute_statistics(all_items)
    result["total_days"] = _unique_day_count(all_items)
    result["assignment_count"] = len(all_items)
    # 计算时间区间
    if records:
        first = records[0]
        last = records[-1]
        result["period_label"] = f"{first.year}年{first.month}月—{last.year}年{last.month}月"
        result["period_range"] = f"{first.year}年{first.month}月—{last.year}年{last.month}月"
    else:
        result["period_label"] = "累计"
        result["period_range"] = ""
    result = _enrich_with_eligible_multi(db, result, records)
    return result


def _name_related_ids(
    db: Session,
    employee_id: int,
    name: str | None,
    records: list[Schedule] | None = None,
) -> list[int]:
    """返回与 employee_id 同名的人员 id（含自身）：员工表（含已删除）+ 历史快照里的旧 id

    人员靠 id 关联排班历史。早期物理删除人员后再建同名账号会拿到新 id，
    个人查询里同一个人会被拆成「在册」「已删除」两条同名记录。现在在册姓名
    唯一、删除是软删除，同名多 id 只能是同一个人的旧记录 + 新记录，因此按姓名整合。
    """
    from app.models.employee import Employee

    if not name:
        return [employee_id]
    ids = {employee_id}
    for (eid,) in db.query(Employee.id).filter(Employee.name == name).all():
        ids.add(eid)
    if records is None:
        records = db.query(Schedule).all()
    for record in records:
        for item in record.schedule_json or []:
            for e in item.get("employees", []) or []:
                if e.get("name") == name and e.get("id") is not None:
                    ids.add(e["id"])
    return sorted(ids)


@router.get("/employees-with-history", dependencies=[Depends(get_current_admin)])
def get_employees_with_history(db: Session = Depends(get_db)):
    """获取所有曾参与值班的人员列表（含已删除的），同名多 id 整合为一条

    员工是软删除，表中仍保留其 id，读表即可拿到完整名单；排班历史只用来补
    「表里已经没有的 id」——软删除上线前被物理删除、只留快照的旧账号。

    【同名整合】早期物理删除后再建同名账号会拿到新 id（同一姓名对应多个 id）。
    现在在册姓名唯一，同名多 id 只可能是同一个人的旧记录 + 新记录，所以这里
    按姓名合并成一条主记录（优先在册），其余 id 记入 merged_ids / merged_count，
    个人统计接口会一并汇总这些 id 的历史。
    """
    from app.models.employee import Employee
    from app.models.group import ShiftGroup

    group_names = {g.id: g.name for g in db.query(ShiftGroup).all()}

    items: list[dict] = []
    for emp in db.query(Employee).order_by(Employee.id.asc()).all():
        items.append({
            "id": emp.id,
            "name": emp.name,
            "state": emp.state,
            "group_id": emp.group_id,
            "group_name": group_names.get(emp.group_id) if emp.group_id else None,
            "deleted": emp.deleted_at is not None,
            "deleted_at": emp.deleted_at.isoformat() if emp.deleted_at else None,
            "merged_count": 0,
            "merged_ids": [],
        })

    # 补：软删除上线前被物理删除、只存在于排班历史里的 id
    seen_ids = {it["id"] for it in items}
    records = db.query(Schedule).order_by(Schedule.year.asc(), Schedule.month.asc()).all()
    for record in records:
        for item in record.schedule_json or []:
            for emp in item.get("employees", []) or []:
                eid = emp.get("id")
                if eid is not None and eid not in seen_ids:
                    seen_ids.add(eid)
                    items.append({
                        "id": eid,
                        "name": emp.get("name", f"员工{eid}"),
                        "state": None,
                        "group_id": None,
                        "group_name": None,
                        "deleted": True,
                        "deleted_at": None,
                        "merged_count": 0,
                        "merged_ids": [],
                    })

    # 同名整合：主记录优先「在册」，其次「员工表里的已删除」，最后才是历史孤儿 id
    by_name: dict[str, list[dict]] = {}
    for it in items:
        by_name.setdefault(it["name"], []).append(it)

    def _primary_rank(it: dict):
        return (
            1 if it["deleted"] else 0,
            0 if it["deleted_at"] else 1,
            -(it["id"] or 0),
        )

    merged: list[dict] = []
    for group in by_name.values():
        if len(group) == 1:
            merged.append(group[0])
            continue
        group.sort(key=_primary_rank)
        primary = dict(group[0])
        others = group[1:]
        primary["merged_count"] = len(others)
        primary["merged_ids"] = sorted(o["id"] for o in others if o["id"] is not None)
        merged.append(primary)

    merged.sort(key=lambda x: x["id"] if x["id"] is not None else 0)
    return merged


@router.get("/employee/{employee_id}")
def get_employee_stats(
    employee_id: int,
    current: CurrentUser = Depends(get_current_user),
    mode: str = Query("cumulative", description="统计模式: monthly/yearly/cumulative"),
    year: int | None = Query(None, description="年份"),
    month: int | None = Query(None, description="月份(1-12)"),
    duty_page: int | None = Query(
        None, ge=1, description="值班记录页码；不传则返回全部（导出 PDF 需要全量）"
    ),
    duty_page_size: int | None = Query(
        None, ge=1, le=200, description="值班记录每页条数；需与 duty_page 同时使用"
    ),
    db: Session = Depends(get_db),
):
    """单个员工的值班统计分析

    返回该员工在指定统计模式下的：
    - 概览（累计值班天数、应值班天数、频率）
    - 按月趋势（折线图数据）
    - 日期性质分布（饼图数据）
    - 月度频率明细表（含可值班天数、频率，支持排序）
    - 所有值班记录（明细表）
    - 所有值班日期列表

    mode 支持 monthly(需year+month)/yearly(需year)/cumulative(全部)。
    每月数据使用该记录的 group_snapshot 计算 eligible_days，
    确保历史统计不受后续人员/组变动影响。

    权限：管理员可查任意员工；员工账号只能查自己（越权返回 403）。
    """
    from app.models.employee import Employee
    from app.models.group import ShiftGroup

    assert_admin_or_self(current, employee_id)

    # 转换模式为日期范围
    if mode == "monthly":
        if not year or not month:
            return {"error": "monthly 模式需要 year 和 month 参数"}
        last_day = calendar.monthrange(year, month)[1]
        start_date = date(year, month, 1)
        end_date = date(year, month, last_day)
    elif mode == "yearly":
        if not year:
            return {"error": "yearly 模式需要 year 参数"}
        start_date = date(year, 1, 1)
        end_date = date(year, 12, 31)
    else:  # cumulative
        start_date = None
        end_date = None

    # 员工基本信息（可能已被删除；旧账号已被物理删除时从历史快照里找姓名）
    emp = db.get(Employee, employee_id)

    # 查询所有已保存排班记录，按时间升序
    records = (
        db.query(Schedule)
        .order_by(Schedule.year.asc(), Schedule.month.asc())
        .all()
    )

    person_name = emp.name if emp else None
    if person_name is None:
        for record in records:
            for item in record.schedule_json or []:
                for e in item.get("employees", []) or []:
                    if e.get("id") == employee_id and e.get("name"):
                        person_name = e["name"]
                        break
                if person_name:
                    break
            if person_name:
                break

    # 同名的旧 id（历史快照里被物理删除的账号）一并整合进这个人的统计
    related_ids = _name_related_ids(db, employee_id, person_name, records=records)
    related_id_set = set(related_ids)
    merged_ids = [i for i in related_ids if i != employee_id]

    employee_info = None
    if emp:
        group_name = None
        if emp.group_id:
            g = db.get(ShiftGroup, emp.group_id)
            if g:
                group_name = g.name
        employee_info = {
            "id": emp.id,
            "name": emp.name,
            "state": emp.state,
            "group_id": emp.group_id,
            "group_name": group_name,
            "deleted": emp.deleted_at is not None,
            "merged_count": len(merged_ids),
            "merged_ids": merged_ids,
        }

    # 区间筛选：将 start_date/end_date 转为字符串比较
    start_str = start_date.isoformat() if start_date else None
    end_str = end_date.isoformat() if end_date else None

    monthly_trend = []      # 按月趋势
    recent_duties = []      # 所有值班记录（每条值班项一条，含时段）
    duty_days = []           # 所有值班日期（按人日去重）
    duty_days_seen = set()
    total_workday = 0
    total_weekend = 0
    total_holiday = 0
    total_eligible = 0
    total_eligible_workday = 0
    total_eligible_weekend = 0
    total_eligible_holiday = 0

    # 若员工不在数据库中，名字已从历史快照里取到（person_name）
    fallback_name = person_name

    for record in records:
        # 该月内该员工参与的排班条目
        month_items = []
        for item in record.schedule_json:
            employees = item.get("employees", []) or []
            if not any(e.get("id") in related_id_set for e in employees):
                continue
            item_date = item.get("date", "")
            if not item_date:
                continue
            # 区间筛选
            if start_str and item_date < start_str:
                continue
            if end_str and item_date > end_str:
                continue
            day_type = item.get("day_type", "workday")
            if day_type == "vacation":
                day_type = "workday"
            group_name = item.get("group_name", "")
            coworkers = [e.get("name", "") for e in employees if e.get("id") not in related_id_set]

            slot_fields = {
                "slot_codes": item.get("slot_codes") or [],
                "slot_names": item.get("slot_names") or [],
                "all_day": item.get("all_day"),
                "slot_label": slot_label_of(item),
            }
            month_items.append({
                "date": item_date,
                "day_type": day_type,
                "holiday_name": item.get("holiday_name") or "",
                "group_name": group_name,
                "coworkers": coworkers,
                **slot_fields,
            })
            if item_date not in duty_days_seen:
                duty_days_seen.add(item_date)
                duty_days.append(item_date)
            recent_duties.append({
                "date": item_date,
                "day_type": day_type,
                "holiday_name": item.get("holiday_name") or "",
                "group_name": group_name,
                "coworkers": coworkers,
                **slot_fields,
            })

        if not month_items:
            continue

        # 按日期性质统计当月（同一员工同一天多个时段只计 1 天）
        m_workday = len({x["date"] for x in month_items if x["day_type"] == "workday"})
        m_weekend = len({x["date"] for x in month_items if x["day_type"] == "weekend"})
        m_holiday = len({x["date"] for x in month_items if x["day_type"] == "holiday"})
        m_total = len({x["date"] for x in month_items})

        # 该月统计天数：整月天数按性质拆分（简化算法）
        all_month_dates = [
            item.get("date") for item in record.schedule_json
            if item.get("date") and item.get("day_type") in STAT_DAY_TYPES
        ]
        if all_month_dates:
            start = date.fromisoformat(min(all_month_dates))
            end = date.fromisoformat(max(all_month_dates))
        else:
            dates = [x["date"] for x in month_items]
            start = date.fromisoformat(min(dates))
            end = date.fromisoformat(max(dates))
        eligible = compute_eligible_days(
            db, related_ids, start, end
        )
        e = eligible.get(employee_id, {"workday": 0, "weekend": 0, "holiday": 0, "total": 0})
        m_eligible = e.get("total", 0)
        m_eligible_workday = e.get("workday", 0)
        m_eligible_weekend = e.get("weekend", 0)
        m_eligible_holiday = e.get("holiday", 0)
        m_freq = round(m_eligible / m_total, 2) if m_total > 0 and m_eligible > 0 else 0

        # 该月值班时所在的组（同月跨组则取该月最后一条记录为准）
        month_group = month_items[-1].get("group_name") or ""

        monthly_trend.append({
            "month": f"{record.year}-{str(record.month).zfill(2)}",
            "group_name": month_group,
            "workday": m_workday,
            "weekend": m_weekend,
            "holiday": m_holiday,
            "total": m_total,
            "eligible": m_eligible,
            "eligible_workday": m_eligible_workday,
            "eligible_weekend": m_eligible_weekend,
            "eligible_holiday": m_eligible_holiday,
            "frequency": m_freq,
        })

        total_workday += m_workday
        total_weekend += m_weekend
        total_holiday += m_holiday
        total_eligible += m_eligible
        total_eligible_workday += m_eligible_workday
        total_eligible_weekend += m_eligible_weekend
        total_eligible_holiday += m_eligible_holiday

    total_duty = total_workday + total_weekend + total_holiday
    overall_freq = round(total_eligible / total_duty, 2) if total_duty > 0 and total_eligible > 0 else 0
    freq_workday = round(total_eligible_workday / total_workday, 2) if total_workday > 0 and total_eligible_workday > 0 else 0
    freq_weekend = round(total_eligible_weekend / total_weekend, 2) if total_weekend > 0 and total_eligible_weekend > 0 else 0
    freq_holiday = round(total_eligible_holiday / total_holiday, 2) if total_holiday > 0 and total_eligible_holiday > 0 else 0

    overview = {
        "total_duty_days": total_duty,
        "workday": total_workday,
        "weekend": total_weekend,
        "holiday": total_holiday,
        "eligible_total": total_eligible,
        "eligible_workday": total_eligible_workday,
        "eligible_weekend": total_eligible_weekend,
        "eligible_holiday": total_eligible_holiday,
        "frequency": overall_freq,
        "freq_workday": freq_workday,
        "freq_weekend": freq_weekend,
        "freq_holiday": freq_holiday,
    }

    day_type_distribution = [
        {"name": "工作日", "value": total_workday},
        {"name": "周末", "value": total_weekend},
        {"name": "节假日", "value": total_holiday},
    ]

    # 历史组轨迹：按时间顺序列出该员工值过班的每个组及其起止日期。
    # 概览区不再只显示「当前组」——换过组的人需要看得到自己待过哪些组。
    group_spans: dict[str, list[str]] = {}
    for d in sorted(recent_duties, key=lambda x: x["date"]):
        gname = d.get("group_name") or "未分组"
        if gname not in group_spans:
            group_spans[gname] = [d["date"], d["date"]]
        else:
            group_spans[gname][1] = d["date"]
    group_history = [
        {"group_name": g, "first_date": span[0], "last_date": span[1]}
        for g, span in group_spans.items()
    ]

    # 所有值班记录（按日期降序）
    recent_duties.sort(key=lambda x: x["date"], reverse=True)

    # 员工已删除但出现在历史排班中，用 fallback_name 构造 employee_info
    if employee_info is None and fallback_name is not None:
        employee_info = {
            "id": employee_id,
            "name": fallback_name,
            "state": None,
            "group_id": None,
            "group_name": None,
            "deleted": True,
            "merged_count": len(merged_ids),
            "merged_ids": merged_ids,
        }

    # 累计模式：计算时间区间
    period_range = ""
    if monthly_trend:
        first_month = monthly_trend[0]["month"]
        last_month = monthly_trend[-1]["month"]
        # 格式 "2024-06" → "2024年6月"
        def fmt(m):
            y, mo = m.split("-")
            return f"{y}年{int(mo)}月"
        period_range = f"{fmt(first_month)}—{fmt(last_month)}"

    # 值班记录明细分页：概览与月度趋势始终基于全量统计，
    # 只有明细列表切片。导出 PDF 时不传分页参数，即可拿到全部记录。
    duty_total = len(recent_duties)
    if duty_page is not None and duty_page_size is not None:
        offset = (duty_page - 1) * duty_page_size
        paged_duties = recent_duties[offset:offset + duty_page_size]
    else:
        paged_duties = recent_duties

    return {
        "employee": employee_info,
        "group_history": group_history,
        "overview": overview,
        "monthly_trend": monthly_trend,
        "day_type_distribution": day_type_distribution,
        "all_duties": paged_duties,
        "duty_total": duty_total,
        "duty_days": duty_days,
        "period_range": period_range,
    }
