"""排班算法服务

核心逻辑：给定起始组、起始日期、待排日期列表，按组顺序轮转排班。

v1（切换点前）：所有日期共用一条组序列轮转（generate_schedule）。
v2（切换点起）：日期按性质 × 班次时段分流到各条线，每条线绑定独立组序列，
同一日期同一组覆盖它负责的全部时段（一个值班项、游标只推进一次）
（generate_schedule_v2）。
"""
from datetime import date, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.group import ShiftGroup
from app.models.day_info import DayInfo
from app.models.schedule import Schedule
from app.models.track import ScheduleRule, Track, TrackGroup, DAY_TYPE_LABELS
from app.models.state_log import EmployeeStateLog


DEFAULT_SLOT_DEFS = [
    {"code": "day", "name": "日间"},
    {"code": "night", "name": "夜间"},
]


def default_slots() -> list[dict]:
    """新建条线类规则版本的默认班次时段（返回副本，避免共享引用）"""
    return [dict(s) for s in DEFAULT_SLOT_DEFS]


def normalize_slots(raw) -> list[dict]:
    """把数据库里的 slots JSON 规范化为 [{code,name}]（仅保留完整项）"""
    result: list[dict] = []
    if not isinstance(raw, list):
        return result
    for s in raw:
        if not isinstance(s, dict):
            continue
        code = str(s.get("code") or "").strip()
        name = str(s.get("name") or "").strip()
        if code and name:
            result.append({"code": code, "name": name})
    return result


def normalize_coverages(raw) -> dict[str, list[str]]:
    """把 coverages JSON 规范化：只保留合法日期性质与非空时段列表"""
    if not isinstance(raw, dict):
        return {}
    result: dict[str, list[str]] = {}
    for dt, codes in raw.items():
        if dt not in DAY_TYPE_LABELS or not isinstance(codes, list):
            continue
        clean: list[str] = []
        for c in codes:
            if isinstance(c, str) and c and c not in clean:
                clean.append(c)
        if clean:
            result[dt] = clean
    return result


def normalize_coverage_plan(raw, slots: list[dict] | None = None) -> dict[str, dict[str, object]]:
    """规范化规则级覆盖计划：{日期性质: {时段代号: 条线ID | "off"}}

    缺失键表示「未安排」（软提醒、生成留空）；"off" 表示「无需值班」。
    """
    result: dict[str, dict[str, object]] = {}
    if not isinstance(raw, dict):
        return result
    valid_slots = {s["code"] for s in slots} if slots is not None else None
    for dt, cells in raw.items():
        if dt not in DAY_TYPE_LABELS or not isinstance(cells, dict):
            continue
        clean: dict[str, object] = {}
        for code, val in cells.items():
            if valid_slots is not None and code not in valid_slots:
                continue
            if val == "off":
                clean[code] = "off"
            elif isinstance(val, int) and not isinstance(val, bool) and val > 0:
                clean[code] = val
        if clean:
            result[dt] = clean
    return result


def plan_owner(plan: dict, day_type: str, slot_code: str):
    """读取某格的归属值：条线ID / "off" / None（未安排）"""
    cells = (plan or {}).get(day_type)
    if not isinstance(cells, dict):
        return None
    return cells.get(slot_code)


def derive_track_coverages(
    slots: list[dict], plan: dict, track_id: int
) -> dict[str, list[str]]:
    """从规则级覆盖计划派生某条线负责的时段（保持规则时段顺序）"""
    result: dict[str, list[str]] = {}
    for dt in DAY_TYPE_LABELS:
        codes = []
        for slot in slots:
            if plan_owner(plan, dt, slot["code"]) == track_id:
                codes.append(slot["code"])
        if codes:
            result[dt] = codes
    return result


def coverage_warnings(slots: list[dict], plan: dict) -> list[dict]:
    """列出未安排的 (日期性质, 时段)：保存与生成不阻止，只做提醒"""
    warnings: list[dict] = []
    for dt, dt_label in DAY_TYPE_LABELS.items():
        for slot in slots:
            val = plan_owner(plan, dt, slot["code"])
            if val == "off" or isinstance(val, int) and not isinstance(val, bool):
                continue
            warnings.append({
                "day_type": dt,
                "day_type_label": dt_label,
                "slot_code": slot["code"],
                "slot_name": slot["name"],
                "message": f"{dt_label} · {slot['name']} 未安排条线（生成时该时段留空）",
            })
    return warnings


def get_earliest_data_month(db: Session) -> str | None:
    """动态计算最早有数据的月份（YYYY-MM）

    优先取已保存排班记录的最小月份；没有任何已保存排班时回退到最早日期
    配置（day_info）的月份；两者都没有则返回 None。每次实时查询，不写死。
    """
    row = db.query(func.min(Schedule.year * 100 + Schedule.month)).scalar()
    if row is not None:
        y, m = divmod(int(row), 100)
        return f"{y:04d}-{m:02d}"
    min_date = db.query(func.min(DayInfo.date)).scalar()
    if min_date is None:
        return None
    if isinstance(min_date, str):
        return min_date[:7]
    return min_date.strftime("%Y-%m")


def generate_schedule(
    db: Session,
    year: int,
    month: int,
    start_group_id: int,
    start_date: date,
    days: list[date],
) -> list[dict]:
    """生成排班数据

    Args:
        db: 数据库 Session
        year/month: 年月，仅用于上下文
        start_group_id: 从哪个组开始轮转
        start_date: 排班起始日期
        days: 需要排班的日期列表

    Returns:
        排班结果列表，每项形如:
        {
            "date": "2026-07-01",
            "day_type": "workday",
            "group_id": 1,
            "group_name": "一组",
            "employees": [{"id":1,"name":"张三"}]
        }
    """
    # 取所有组按 order_id 排序，构造轮转序列
    all_groups = (
        db.query(ShiftGroup)
        .order_by(ShiftGroup.order_id.asc())
        .all()
    )
    if not all_groups:
        return []

    # 预加载每个组的值班员工（state=1），按 order_id 排序
    group_employees: dict[int, list[dict]] = {}
    for g in all_groups:
        emps = (
            db.query(Employee)
            .filter(
                Employee.group_id == g.id,
                Employee.state == 1,
                Employee.deleted_at.is_(None),
            )
            .order_by(Employee.order_id.asc())
            .all()
        )
        group_employees[g.id] = [{"id": e.id, "name": e.name} for e in emps]

    # 过滤掉空组（无值班人员的组不参与轮转）
    groups = [g for g in all_groups if group_employees.get(g.id)]
    if not groups:
        return []

    # 找到起始组在序列中的位置
    start_index = 0
    for i, g in enumerate(groups):
        if g.id == start_group_id:
            start_index = i
            break

    # 预加载日期性质
    day_infos = {
        d.date: d
        for d in db.query(DayInfo).filter(DayInfo.date.in_(days)).all()
    }

    # 待排日期按时间排序
    sorted_days = sorted(days)
    result = []
    for offset, day in enumerate(sorted_days):
        # 轮转取组：起始位置 + 偏移量取模
        group = groups[(start_index + offset) % len(groups)]
        di = day_infos.get(day)
        day_type = di.day_type if di else "workday"
        holiday_name = di.remark if di and di.remark else None
        result.append({
            "date": day.isoformat(),
            "day_type": day_type,
            "holiday_name": holiday_name,
            "group_id": group.id,
            "group_name": group.name,
            "employees": group_employees.get(group.id, []),
        })

    return result


def load_rule_tracks(db: Session, rule_id: int) -> list[dict]:
    """加载指定规则版本下的全部条线（含从覆盖计划派生的负责范围与组序列、值班员工）

    返回按条线 id 排序：
    [{"id", "name", "code", "coverages": {day_type: [slot_code]},
      "day_types": [day_type], "groups": [{"group_id","group_name","employees":[...]}]}]
    """
    rule = db.get(ScheduleRule, rule_id)
    slots = normalize_slots(rule.slots) if rule else []
    slot_codes = [s["code"] for s in slots]

    tracks = (
        db.query(Track)
        .filter(Track.rule_id == rule_id)
        .order_by(Track.id.asc())
        .all()
    )
    # 唯一归属源是规则级 coverage_plan；只有旧数据未迁移时才临时从条线旧列派生
    if rule is not None and rule.coverage_plan is not None:
        plan = normalize_coverage_plan(rule.coverage_plan, slots)
    else:
        plan = {}
        valid_codes = set(slot_codes)
        for t in tracks:
            raw_cov = t.coverages
            if raw_cov is None:
                # 旧数据兜底：只有 day_types 时，视为覆盖全部时段（全天）
                raw_cov = {dt: list(slot_codes) for dt in (t.day_types or [])}
            for dt, codes in normalize_coverages(raw_cov).items():
                for code in codes:
                    if code in valid_codes:
                        plan.setdefault(dt, {}).setdefault(code, t.id)

    result = []
    for t in tracks:
        coverages = derive_track_coverages(slots, plan, t.id)
        rows = (
            db.query(TrackGroup, ShiftGroup)
            .join(ShiftGroup, ShiftGroup.id == TrackGroup.group_id)
            .filter(TrackGroup.track_id == t.id)
            .order_by(TrackGroup.order_id.asc())
            .all()
        )
        groups = []
        for tg, g in rows:
            emps = (
                db.query(Employee)
                .filter(
                    Employee.group_id == g.id,
                    Employee.state == 1,
                    Employee.deleted_at.is_(None),
                )
                .order_by(Employee.order_id.asc())
                .all()
            )
            groups.append({
                "group_id": g.id,
                "group_name": g.name,
                "employees": [{"id": e.id, "name": e.name} for e in emps],
            })
        result.append({
            "id": t.id,
            "name": t.name,
            "code": t.code,
            "coverages": coverages,
            "day_types": sorted(coverages.keys()),
            "groups": groups,
        })
    return result


def track_has_coverage(track: dict) -> bool:
    """条线是否负责了至少一个 (日期性质, 时段)"""
    return any(bool(codes) for codes in (track.get("coverages") or {}).values())


def generate_schedule_v2(
    db: Session,
    rule_id: int,
    year: int,
    month: int,
    track_starts: dict[int, int],
    days: list[date],
) -> list[dict]:
    """条线规则排班算法（按日期性质 × 时段覆盖矩阵分流）

    语义：
    - 每个 (日期性质, 时段) 必须且只能归属一条条线，缺失/重复报错
    - 同一条线负责当天多个时段时：同一日期只生成一个值班项（携带全部时段），
      使用同一个组，该线轮转游标只推进一次
    - 日间/夜间由不同条线负责时：当天生成多个值班项，各自推进各自条线游标

    Args:
        rule_id: 规则版本 ID（决定时段列表、条线及覆盖矩阵）
        track_starts: {track_id: 起始组id}，每条线的起始轮转组
        days: 需要排班的日期列表

    Returns:
        排班项列表（按日期、时段顺序），每项在 v1 字段基础上携带
        track_id/track_name/slot_codes/slot_names/all_day。
    """
    rule = db.get(ScheduleRule, rule_id)
    slots = normalize_slots(rule.slots) if rule else []
    plan = normalize_coverage_plan(rule.coverage_plan if rule else None, slots)
    tracks = load_rule_tracks(db, rule_id)
    by_id = {t["id"]: t for t in tracks}
    all_slot_codes = {s["code"] for s in slots}
    slot_order = {s["code"]: i for i, s in enumerate(slots)}

    # 每条线过滤空组（无值班人员的组不参与轮转），与 v1 行为一致
    active: dict[int, list[dict]] = {}
    for t in tracks:
        if not track_has_coverage(t):
            continue
        non_empty = [g for g in t["groups"] if g["employees"]]
        if not non_empty:
            raise ValueError(f"条线「{t['name']}」没有可值班的组，请先配置条线组序列")
        active[t["id"]] = non_empty

    # 预加载日期性质
    day_infos = {
        d.date: d for d in db.query(DayInfo).filter(DayInfo.date.in_(days)).all()
    }

    # 游标按首次遇到的条线惰性初始化，这样未用到日期的条线不强制要求起始组
    cursor: dict[int, int] = {}
    result = []
    for day in sorted(days):
        di = day_infos.get(day)
        day_type = di.day_type if di else "workday"
        holiday_name = di.remark if di and di.remark else None
        dt_label = DAY_TYPE_LABELS.get(day_type, day_type)

        # 当天每个时段按覆盖计划取归属：off/未安排直接跳过（不生成值班项）
        # 同一条线负责多个时段时合并为一个值班项
        assignments: dict[int, list[dict]] = {}
        for slot in slots:
            owner = plan_owner(plan, day_type, slot["code"])
            if owner is None or owner == "off":
                continue
            if not isinstance(owner, int) or isinstance(owner, bool) or owner not in by_id:
                raise ValueError(
                    f"日期性质「{dt_label}」的时段「{slot['name']}」归属的条线不存在，"
                    "请到「人员管理 - 排班规则」重新配置"
                )
            if owner not in active:
                raise ValueError(
                    f"条线「{by_id[owner]['name']}」没有可值班的组，请先配置条线组序列"
                )
            assignments.setdefault(owner, []).append(slot)

        ordered = sorted(
            assignments.items(),
            key=lambda kv: min(slot_order.get(s["code"], 999) for s in kv[1]),
        )
        for tid, item_slots in ordered:
            seq = active[tid]
            if tid not in cursor:
                start_gid = track_starts.get(tid)
                idx = next(
                    (i for i, g in enumerate(seq) if g["group_id"] == start_gid), None
                )
                if idx is None:
                    raise ValueError(
                        f"条线「{by_id[tid]['name']}」的起始组无效（组不存在或未加入该条线）"
                    )
                cursor[tid] = idx

            entry = seq[cursor[tid] % len(seq)]
            cursor[tid] = (cursor[tid] + 1) % len(seq)

            slot_codes = [s["code"] for s in item_slots]
            slot_names = [s["name"] for s in item_slots]
            result.append({
                "date": day.isoformat(),
                "day_type": day_type,
                "holiday_name": holiday_name,
                "track_id": tid,
                "track_name": by_id[tid]["name"],
                "slot_codes": slot_codes,
                "slot_names": slot_names,
                "all_day": set(slot_codes) == all_slot_codes,
                "group_id": entry["group_id"],
                "group_name": entry["group_name"],
                "employees": entry["employees"],
            })

    return result


def compute_track_cursors(
    db: Session, rule_id: int, schedule_data: list[dict]
) -> dict[str, int]:
    """从排班数据反推每条线的轮转游标（该线最后一个值班日的组）

    保存时调用：用户可能在预览后手动调整过个别日期，
    所以游标以最终保存的数据为准，而不是生成时的内存状态。
    同一条线一天覆盖多个时段时只有一个值班项，游标自然只记一次。
    返回 {"<track_id>": <group_id>}；条线未排到任何日期时不出现在结果里。
    """
    if not schedule_data:
        return {}
    tracks = load_rule_tracks(db, rule_id)
    rule = db.get(ScheduleRule, rule_id)
    slot_order = {
        s["code"]: i
        for i, s in enumerate(normalize_slots(rule.slots) if rule else [])
    }
    valid_ids = {t["id"] for t in tracks}

    def _infer_track(item: dict) -> int | None:
        tid = item.get("track_id")
        if tid is not None and tid in valid_ids:
            return tid
        dt = item.get("day_type", "")
        item_codes = set(item.get("slot_codes") or [])
        owners = []
        for t in tracks:
            codes = (t.get("coverages") or {}).get(dt) or []
            if not codes:
                continue
            if not item_codes or set(codes) & item_codes:
                owners.append(t["id"])
        if len(owners) == 1:
            return owners[0]
        # 兼容无法唯一判定的旧数据：按条线顺序取第一条（游标仅是续接预填值）
        return owners[0] if owners else None

    def _sort_key(item: dict):
        codes = item.get("slot_codes") or []
        first_idx = min((slot_order.get(c, 999) for c in codes), default=999)
        return (item.get("date", ""), first_idx)

    cursors: dict[str, int] = {}
    for item in sorted(schedule_data, key=_sort_key):
        tid = _infer_track(item)
        gid = item.get("group_id")
        if tid is not None and gid is not None:
            cursors[str(tid)] = gid
    return cursors


def slot_label_of(item: dict) -> str:
    """值班项时段展示标签：旧数据无时段字段 / 覆盖全部时段 → 全天"""
    codes = item.get("slot_codes") or []
    if not codes:
        return "全天"
    if item.get("all_day"):
        return "全天"
    names = item.get("slot_names") or []
    if names:
        return "+".join(names)
    return "+".join(codes)


def compute_statistics(schedule_json: list[dict]) -> dict:
    """统计某月排班结果

    统计口径按「人日」去重：同一员工同一天无论覆盖几个时段（几条值班项），
    值班天数只计 1 天；按日期性质分类也按唯一日期计数。
    旧数据一天只有一条值班项，结果与改造前完全一致。

    Returns:
        {
            "by_employee": [
                {"id":1,"name":"张三","workday":5,"weekend":2,"holiday":1,"total":8},
                ...
            ],
            "by_day_type": {"workday":22,"weekend":8,"holiday":0},
            "assignment_count": 30
        }
    """
    # 按员工聚合：employee_id -> {day_type -> set(date)}
    emp_days: dict[int, dict[str, set]] = {}
    emp_name: dict[int, str] = {}
    # 按日期性质聚合：day_type -> set(date)
    day_type_dates: dict[str, set] = {
        "workday": set(), "weekend": set(), "holiday": set(),
    }

    for idx, item in enumerate(schedule_json):
        day_type = item.get("day_type", "workday")
        date_key = item.get("date") or f"__idx_{idx}"
        if day_type in day_type_dates:
            day_type_dates[day_type].add(date_key)

        for emp in item.get("employees", []):
            eid = emp.get("id")
            ename = emp.get("name", "")
            if eid is None:
                continue
            if eid not in emp_days:
                emp_days[eid] = {
                    "workday": set(), "weekend": set(), "holiday": set(),
                    "total": set(),
                }
                emp_name[eid] = ename
            if day_type in emp_days[eid]:
                emp_days[eid][day_type].add(date_key)
            emp_days[eid]["total"].add(date_key)

    by_employee = []
    for eid, day_sets in emp_days.items():
        stats = {
            "workday": len(day_sets["workday"]),
            "weekend": len(day_sets["weekend"]),
            "holiday": len(day_sets["holiday"]),
            "total": len(day_sets["total"]),
        }
        by_employee.append({"id": eid, "name": emp_name[eid], **stats})
    by_employee.sort(key=lambda x: x["total"], reverse=True)

    return {
        "by_employee": by_employee,
        "by_day_type": {dt: len(dates) for dt, dates in day_type_dates.items()},
        "assignment_count": len(schedule_json),
    }


def compute_eligible_days(
    db: Session,
    employee_ids: list[int],
    start: date,
    end: date,
    group_snapshot: dict | None = None,
) -> dict[int, dict[str, int]]:
    """计算区间内每个员工的统计天数，按日期性质拆分。

    返回: {employee_id: {"workday": N, "weekend": N, "holiday": N, "total": N}}

    简化算法：排班以整月为单位，如果员工在某月有值班记录，
    则该月的统计天数 = 整月对应性质的天数。
    不再依赖 state_logs 或 group_snapshot，计算简单可靠。
    """
    # 预加载区间内每天的日期性质
    all_dates = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    day_infos = {
        d.date: d.day_type
        for d in db.query(DayInfo).filter(DayInfo.date.in_(all_dates)).all()
    }

    def _day_type(d: date) -> str:
        if d in day_infos:
            dt_val = day_infos[d]
            return "workday" if dt_val == "vacation" else dt_val
        return "weekend" if d.weekday() >= 5 else "workday"

    # 统计区间内各性质总天数
    total_by_type = {"workday": 0, "weekend": 0, "holiday": 0}
    for d in all_dates:
        dt_val = _day_type(d)
        if dt_val in total_by_type:
            total_by_type[dt_val] += 1

    # 所有员工都有相同的统计天数（整月天数）
    result = {}
    total = sum(total_by_type.values())
    for eid in employee_ids:
        result[eid] = {**total_by_type, "total": total}

    return result
