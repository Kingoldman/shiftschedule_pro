"""排班规则版本与条线管理接口

规则版本（ScheduleRule）：按生效月份切换的一套排班规则。
- 旧单线规则（v1）只读，用于历史年份补排
- 条线规则拥有自己的班次时段列表（默认日间/夜间，可改名/增删，至少保留一个），
  并用规则级 `coverage_plan` 作为唯一归属源：
    {日期性质: {时段代号: 条线ID | "off"}}
  缺失键 = 未安排（保存合法、界面提醒、生成留空）；"off" = 明确无需值班。
  重复归属在这个结构中不可能出现。
- 条线的负责范围、组序列由计划/配置决定；旧 Track.coverages/day_types 列仅保留作迁移来源。
规则版本支持整版原子保存（编辑弹窗草稿）与锁定/解锁。
"""
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_admin
from app.models.admin import Admin
from app.models.group import ShiftGroup
from app.models.schedule import Schedule
from app.models.track import (
    ScheduleRule,
    Track,
    TrackGroup,
    DAY_TYPE_LABELS,
    RULE_KIND_LEGACY_SINGLE,
    RULE_KIND_TRACK_BASED,
)
from app.models.audit_log import AuditLog
from app.services.step_up import (
    consume_step_up_token,
    rule_scope,
    step_up_audit_note,
    verify_step_up_token,
)
from app.services.schedule_service import (
    coverage_warnings,
    default_slots,
    derive_track_coverages,
    get_earliest_data_month,
    normalize_coverages,
    normalize_coverage_plan,
    normalize_slots,
)

router = APIRouter()

_EFFECTIVE_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_SLOT_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,20}$")

LEGACY_READONLY_MSG = "旧单线规则为历史存档，不可修改"


def _add_audit(
    db: Session,
    current: Admin | None,
    action: str,
    target_id: str = "",
    detail: str | None = None,
    target_type: str = "track",
) -> None:
    """写操作日志。规则版本类操作传 target_type="rule"，条线类操作保持 "track"。"""
    db.add(
        AuditLog(
            actor=current.username if current else "",
            action=action,
            target_type=target_type,
            target_id=target_id,
            detail=detail,
        )
    )


def _rule_slots(rule: ScheduleRule | None) -> list[dict]:
    if rule is None or rule.kind == RULE_KIND_LEGACY_SINGLE:
        return []
    slots = normalize_slots(rule.slots)
    return slots if slots else default_slots()


def _effective_plan(db: Session, rule: ScheduleRule | None) -> dict[str, dict[str, object]]:
    """读取规则级覆盖计划；只有旧数据未迁移时才从条线旧列派生（不写库）"""
    if rule is None or rule.kind == RULE_KIND_LEGACY_SINGLE:
        return {}
    slots = _rule_slots(rule)
    if rule.coverage_plan is not None:
        return normalize_coverage_plan(rule.coverage_plan, slots)
    valid_codes = [s["code"] for s in slots]
    plan: dict[str, dict[str, object]] = {}
    tracks = (
        db.query(Track).filter(Track.rule_id == rule.id).order_by(Track.id.asc()).all()
    )
    for t in tracks:
        raw_cov = t.coverages
        if raw_cov is None:
            raw_cov = {dt: list(valid_codes) for dt in (t.day_types or [])}
        for dt, codes in normalize_coverages(raw_cov).items():
            for code in codes:
                if code in valid_codes:
                    plan.setdefault(dt, {}).setdefault(code, t.id)
    return normalize_coverage_plan(plan, slots)


def _serialize_track(
    db: Session,
    t: Track,
    rule: ScheduleRule | None = None,
    plan: dict | None = None,
) -> dict:
    rows = (
        db.query(TrackGroup, ShiftGroup)
        .join(ShiftGroup, ShiftGroup.id == TrackGroup.group_id)
        .filter(TrackGroup.track_id == t.id)
        .order_by(TrackGroup.order_id.asc())
        .all()
    )
    if rule is None and t.rule_id is not None:
        rule = db.get(ScheduleRule, t.rule_id)
    if plan is None:
        plan = _effective_plan(db, rule)
    coverages = derive_track_coverages(_rule_slots(rule), plan, t.id)
    return {
        "id": t.id,
        "code": t.code,
        "name": t.name,
        "rule_id": t.rule_id,
        "coverages": coverages,
        "groups": [
            {
                "group_id": g.id,
                "group_name": g.name,
                "order_id": tg.order_id,
            }
            for tg, g in rows
        ],
    }


def _display_effective_from(rule: ScheduleRule, earliest: str | None) -> str:
    """规则页展示用的生效初始时间：不早于真实数据边界"""
    if not earliest:
        return rule.effective_from
    if rule.kind == RULE_KIND_LEGACY_SINGLE:
        return earliest
    return max(rule.effective_from, earliest)


def _serialize_rule(db: Session, r: ScheduleRule) -> dict:
    slots = _rule_slots(r)
    plan = _effective_plan(db, r)
    tracks = (
        db.query(Track).filter(Track.rule_id == r.id).order_by(Track.id.asc()).all()
    )
    warnings = (
        coverage_warnings(slots, plan)
        if r.kind == RULE_KIND_TRACK_BASED else []
    )
    earliest = get_earliest_data_month(db)
    return {
        "id": r.id,
        "code": r.code,
        "name": r.name,
        "effective_from": r.effective_from,
        "display_effective_from": _display_effective_from(r, earliest),
        "kind": r.kind,
        "legacy": r.kind == RULE_KIND_LEGACY_SINGLE,
        "locked": bool(r.locked),
        "slots": slots,
        "coverage_plan": plan,
        "coverage_warnings": warnings,
        "tracks": [_serialize_track(db, t, r, plan) for t in tracks],
    }


def _get_rule_or_404(db: Session, rule_id: int) -> ScheduleRule:
    rule = db.get(ScheduleRule, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="规则版本不存在")
    return rule


def _get_track_or_404(db: Session, track_id: int) -> Track:
    t = db.get(Track, track_id)
    if not t:
        raise HTTPException(status_code=404, detail="条线不存在")
    return t


def _ensure_rule_mutable(rule: ScheduleRule | None, legacy_detail: str = LEGACY_READONLY_MSG) -> None:
    """规则版本写入守卫：旧单线规则只读；锁定后拒绝一切修改"""
    if rule is None:
        return
    if rule.kind == RULE_KIND_LEGACY_SINGLE:
        raise HTTPException(status_code=400, detail=legacy_detail)
    if rule.locked:
        raise HTTPException(status_code=400, detail="规则版本已锁定，请先解锁")


def _validate_rule_name(raw) -> str:
    name = str(raw or "").strip()
    if not name or len(name) > 30:
        raise HTTPException(status_code=400, detail="规则名称必填，且不超过 30 字")
    return name


def _validate_effective_from(db: Session, raw, exclude_rule_id: int | None = None) -> str:
    effective_from = str(raw or "").strip()
    if not _EFFECTIVE_RE.match(effective_from):
        raise HTTPException(status_code=400, detail="生效月份格式应为 YYYY-MM")
    q = db.query(ScheduleRule).filter(ScheduleRule.effective_from == effective_from)
    if exclude_rule_id is not None:
        q = q.filter(ScheduleRule.id != exclude_rule_id)
    if q.first():
        raise HTTPException(status_code=400, detail=f"生效月份 {effective_from} 已存在规则版本")
    return effective_from


def _validate_slots(raw) -> list[dict]:
    """校验规则版本的班次时段列表：至少一个，名称必填且代号不重复"""
    if not isinstance(raw, list) or not raw:
        raise HTTPException(status_code=400, detail="规则版本至少需要保留一个班次时段")
    seen: set[str] = set()
    result: list[dict] = []
    for idx, s in enumerate(raw):
        if not isinstance(s, dict):
            raise HTTPException(status_code=400, detail=f"第 {idx + 1} 个班次时段配置格式不正确")
        name = str(s.get("name", "")).strip()
        if not name or len(name) > 20:
            raise HTTPException(
                status_code=400, detail=f"第 {idx + 1} 个班次时段名称必填，且不超过 20 字"
            )
        code = str(s.get("code") or "").strip()
        if not code:
            code = f"s{uuid.uuid4().hex[:8]}"
        if not _SLOT_CODE_RE.match(code):
            raise HTTPException(status_code=400, detail=f"班次时段代号非法：{code}")
        if code in seen:
            raise HTTPException(status_code=400, detail=f"班次时段代号重复：{code}")
        seen.add(code)
        result.append({"code": code, "name": name})
    return result


def _validate_day_types(raw) -> list[str]:
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="day_types 必须为列表")
    seen: set[str] = set()
    for dt in raw:
        if dt not in DAY_TYPE_LABELS:
            raise HTTPException(status_code=400, detail=f"未知日期性质：{dt}")
        if dt in seen:
            raise HTTPException(status_code=400, detail=f"日期性质重复：{dt}")
        seen.add(dt)
    return list(raw)


def _validate_coverages(raw, slots: list[dict]) -> dict[str, list[str]]:
    """校验一组条线负责范围（未知性质/未知时段/重复项），按时段顺序规范输出"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="coverages 必须为对象")
    slot_codes = [s["code"] for s in slots]
    slot_names = {s["code"]: s["name"] for s in slots}
    result: dict[str, list[str]] = {}
    for dt, codes in raw.items():
        if dt not in DAY_TYPE_LABELS:
            raise HTTPException(status_code=400, detail=f"未知日期性质：{dt}")
        dt_label = DAY_TYPE_LABELS[dt]
        if codes is None:
            codes = []
        if not isinstance(codes, list):
            raise HTTPException(
                status_code=400, detail=f"日期性质「{dt_label}」的时段配置必须为列表"
            )
        seen: set[str] = set()
        for c in codes:
            if c not in slot_names:
                raise HTTPException(
                    status_code=400,
                    detail=f"日期性质「{dt_label}」配置了不存在的时段：{c}",
                )
            if c in seen:
                raise HTTPException(
                    status_code=400,
                    detail=f"日期性质「{dt_label}」的时段「{slot_names[c]}」重复",
                )
            seen.add(c)
        ordered = [c for c in slot_codes if c in seen]
        if ordered:
            result[dt] = ordered
    return result


def _validate_group_ids(db: Session, raw) -> list[int]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="group_ids 必须为列表")
    seen: set[int] = set()
    for gid in raw:
        if not isinstance(gid, int) or isinstance(gid, bool):
            raise HTTPException(status_code=400, detail="group_ids 中存在非法项")
        if gid in seen:
            raise HTTPException(status_code=400, detail=f"组 {gid} 在条线中重复出现")
        seen.add(gid)
        if not db.get(ShiftGroup, gid):
            raise HTTPException(status_code=400, detail=f"组 {gid} 不存在，请刷新后重试")
    return list(raw)


def _parse_legacy_track_coverages(rt: dict, slots: list[dict]) -> dict[str, list[str]]:
    """兼容旧的 tracks[].coverages 或 day_types（视为全天）输入"""
    slot_codes = [s["code"] for s in slots]
    if "coverages" in rt:
        return _validate_coverages(rt.get("coverages"), slots)
    if "day_types" in rt:
        day_types = _validate_day_types(rt.get("day_types"))
        return {dt: list(slot_codes) for dt in day_types} if slot_codes else {}
    return {}


def _normalize_tracks_payload(
    db: Session, rule_id: int | None, raw_tracks
) -> list[dict]:
    """校验编辑弹窗提交的条线草稿（不写库）"""
    if not isinstance(raw_tracks, list):
        raise HTTPException(status_code=400, detail="tracks 必须为列表")
    existing_by_id: dict[int, Track] = {}
    if rule_id is not None:
        existing_by_id = {
            t.id: t for t in db.query(Track).filter(Track.rule_id == rule_id).all()
        }
    seen_ids: set[int] = set()
    seen_keys: set[str] = set()
    normalized: list[dict] = []
    for idx, rt in enumerate(raw_tracks):
        if not isinstance(rt, dict):
            raise HTTPException(status_code=400, detail=f"第 {idx + 1} 条条线配置格式不正确")
        tname = str(rt.get("name", "")).strip()
        if not tname or len(tname) > 30:
            raise HTTPException(
                status_code=400, detail=f"第 {idx + 1} 条条线名称必填，且不超过 30 字"
            )
        tid = rt.get("id")
        if tid is not None:
            if not isinstance(tid, int) or isinstance(tid, bool):
                raise HTTPException(status_code=400, detail="条线 ID 非法")
            if tid in seen_ids:
                raise HTTPException(status_code=400, detail=f"条线「{tname}」重复提交")
            if tid not in existing_by_id:
                raise HTTPException(
                    status_code=400, detail=f"条线「{tname}」不存在或不属于该规则版本"
                )
            seen_ids.add(tid)
        client_key = str(rt.get("client_key") or "").strip()
        if not client_key:
            client_key = f"auto_{idx}"
        if client_key in seen_keys:
            raise HTTPException(status_code=400, detail=f"条线「{tname}」的草稿标识重复")
        seen_keys.add(client_key)
        normalized.append({
            "id": tid,
            "client_key": client_key,
            "name": tname,
            "group_ids": _validate_group_ids(db, rt.get("group_ids", [])),
            "legacy_coverages": {},
            "_raw": rt,
        })
    return normalized


def _attach_legacy_coverages(normalized: list[dict], slots: list[dict]) -> None:
    for item in normalized:
        item["legacy_coverages"] = _parse_legacy_track_coverages(item["_raw"], slots)


def _normalize_pending_plan(
    db: Session,
    rule_id: int | None,
    raw_plan,
    slots: list[dict],
    normalized_tracks: list[dict],
) -> dict[str, dict[str, object]]:
    """把草稿归属解析为待落库计划（新条线用 client_key 占位，事务内映射成真实 ID）

    值可能是 ("out", 已有条线ID) / ("new", 草稿client_key) / "off"。
    """
    existing_by_id: dict[int, Track] = {}
    if rule_id is not None:
        existing_by_id = {
            t.id: t for t in db.query(Track).filter(Track.rule_id == rule_id).all()
        }
    draft_existing_ids = {
        t["id"] for t in normalized_tracks if t["id"] is not None
    }
    draft_new = {
        t["client_key"]: t for t in normalized_tracks if t["id"] is None
    }
    draft_names = {t["id"]: t["name"] for t in normalized_tracks if t["id"] is not None}
    draft_names.update({t["client_key"]: t["name"] for t in normalized_tracks if t["id"] is None})
    slot_names = {s["code"]: s["name"] for s in slots}

    plan: dict[str, dict[str, object]] = {}

    if raw_plan is None:
        # 兼容旧版按条线 coverages/day_types 的提交：汇总并检查重复归属
        owners: dict[tuple[str, str], tuple[tuple, str]] = {}
        for t in normalized_tracks:
            cov = t.get("legacy_coverages") or {}
            ref = ("out", t["id"]) if t["id"] is not None else ("new", t["client_key"])
            for dt, codes in cov.items():
                for code in codes:
                    prev = owners.get((dt, code))
                    if prev is not None and prev[0] != ref:
                        dt_label = DAY_TYPE_LABELS.get(dt, dt)
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"日期性质「{dt_label}」的时段「{slot_names.get(code, code)}」"
                                f"被多条条线重复负责：{prev[1]}、{t['name']}"
                            ),
                        )
                    owners[(dt, code)] = (ref, t["name"])
        for (dt, code), (ref, _) in owners.items():
            plan.setdefault(dt, {})[code] = ref
        return plan

    if not isinstance(raw_plan, dict):
        raise HTTPException(status_code=400, detail="coverage_plan 必须为对象")
    for dt, cells in raw_plan.items():
        if dt not in DAY_TYPE_LABELS:
            raise HTTPException(status_code=400, detail=f"未知日期性质：{dt}")
        if cells is None:
            continue
        if not isinstance(cells, dict):
            raise HTTPException(
                status_code=400, detail=f"日期性质「{DAY_TYPE_LABELS[dt]}」的覆盖配置必须为对象"
            )
        for code, val in cells.items():
            if code not in slot_names:
                raise HTTPException(
                    status_code=400,
                    detail=f"日期性质「{DAY_TYPE_LABELS[dt]}」包含不存在的时段：{code}",
                )
            if val is None or val == "" or val == "unset":
                continue
            if val == "off":
                plan.setdefault(dt, {})[code] = "off"
                continue
            if isinstance(val, str) and val.startswith("track:"):
                raw_id = val.split(":", 1)[1]
                if not raw_id.isdigit():
                    raise HTTPException(status_code=400, detail=f"无效的条线归属：{val}")
                tid = int(raw_id)
                if tid not in existing_by_id or tid not in draft_existing_ids:
                    raise HTTPException(
                        status_code=400,
                        detail=f"日期性质「{DAY_TYPE_LABELS[dt]}」的时段「{slot_names[code]}」引用了无效条线",
                    )
                plan.setdefault(dt, {})[code] = ("out", tid)
                continue
            if isinstance(val, str) and val.startswith("new:"):
                key = val.split(":", 1)[1]
                if key not in draft_new:
                    raise HTTPException(
                        status_code=400,
                        detail=f"日期性质「{DAY_TYPE_LABELS[dt]}」的时段「{slot_names[code]}」引用了不存在的草稿条线",
                    )
                plan.setdefault(dt, {})[code] = ("new", key)
                continue
            if isinstance(val, int) and not isinstance(val, bool):
                if val not in existing_by_id or val not in draft_existing_ids:
                    raise HTTPException(
                        status_code=400,
                        detail=f"日期性质「{DAY_TYPE_LABELS[dt]}」的时段「{slot_names[code]}」引用了无效条线",
                    )
                plan.setdefault(dt, {})[code] = ("out", val)
                continue
            raise HTTPException(
                status_code=400,
                detail=f"日期性质「{DAY_TYPE_LABELS[dt]}」的时段「{slot_names[code]}」归属值非法：{val}",
            )
    return plan


def _apply_tracks(
    db: Session,
    rule: ScheduleRule,
    normalized: list[dict],
    pending_plan: dict[str, dict[str, object]],
) -> None:
    """把已校验的条线草稿与覆盖计划写入数据库（不提交事务）"""
    existing = {
        t.id: t for t in db.query(Track).filter(Track.rule_id == rule.id).all()
    }
    keep_ids: set[int] = set()
    key_to_id: dict[tuple, int] = {}
    for item in normalized:
        if item["id"] is not None:
            t = existing[item["id"]]
        else:
            t = Track(
                code=f"t{uuid.uuid4().hex[:8]}",
                name=item["name"],
                rule_id=rule.id,
            )
            db.add(t)
            db.flush()
            key_to_id[("new", item["client_key"])] = t.id
        t.name = item["name"]
        keep_ids.add(t.id)
        key_to_id[("out", t.id)] = t.id
        db.query(TrackGroup).filter(TrackGroup.track_id == t.id).delete(
            synchronize_session=False
        )
        for order, gid in enumerate(item["group_ids"], 1):
            db.add(TrackGroup(track_id=t.id, group_id=gid, order_id=order))
    for tid, t in existing.items():
        if tid not in keep_ids:
            db.query(TrackGroup).filter(TrackGroup.track_id == tid).delete(
                synchronize_session=False
            )
            db.delete(t)

    final_plan: dict[str, dict[str, object]] = {}
    for dt, cells in pending_plan.items():
        for code, val in cells.items():
            if val == "off":
                final_plan.setdefault(dt, {})[code] = "off"
            else:
                tid = key_to_id.get(val)
                if tid is None:
                    raise HTTPException(status_code=400, detail="条线归属解析失败，请刷新后重试")
                final_plan.setdefault(dt, {})[code] = tid
    rule.coverage_plan = final_plan


def _clear_track_ownership(plan: dict, track_id: int) -> None:
    for dt in list(plan.keys()):
        cells = plan[dt]
        for code in list(cells.keys()):
            if cells[code] == track_id:
                del cells[code]
        if not cells:
            del plan[dt]


def _assign_track_ownership(plan: dict, track_id: int, coverages: dict[str, list[str]]) -> None:
    for dt, codes in coverages.items():
        for code in codes:
            plan.setdefault(dt, {})[code] = track_id


def _coverage_desc(coverages: dict[str, list[str]], slots: list[dict]) -> str:
    if not coverages:
        return "（空）"
    slot_names = {s["code"]: s["name"] for s in slots}
    parts = []
    for dt, codes in coverages.items():
        label = DAY_TYPE_LABELS.get(dt, dt)
        names = "+".join(slot_names.get(c, c) for c in codes)
        parts.append(f"{label}:{names}")
    return "、".join(parts)


# 只读：排班管理页按规则版本判断条线/时段，未登录访客只读浏览也需要
@router.get(
    "/rules",
    response_model=list[dict],
)
def list_rules(db: Session = Depends(get_db)):
    """规则版本列表（含时段、覆盖计划、未安排提醒、条线与组序列）"""
    rules = (
        db.query(ScheduleRule)
        .order_by(ScheduleRule.effective_from.asc(), ScheduleRule.id.asc())
        .all()
    )
    return [_serialize_rule(db, r) for r in rules]


# 只读：规则页只读查看时也会取默认时段（仅静态默认值，非敏感数据）；
# 员工账号可查看排班规则页，因此不要求管理员身份
@router.get("/rule-defaults")
def rule_defaults():
    """新建规则版本的默认配置（默认班次时段），由后端单一来源下发"""
    return {"slots": default_slots()}


@router.post("/rules", response_model=dict)
def create_rule(
    body: dict,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """新增规则版本（可携带时段、条线草稿与覆盖计划原子创建）"""
    name = _validate_rule_name(body.get("name"))
    effective_from = _validate_effective_from(db, body.get("effective_from"))
    slots = (
        _validate_slots(body.get("slots"))
        if "slots" in body
        else default_slots()
    )
    raw_tracks = body.get("tracks")
    normalized = None
    pending_plan = None
    if raw_tracks is not None:
        if isinstance(raw_tracks, list):
            for idx, rt in enumerate(raw_tracks):
                if isinstance(rt, dict) and rt.get("id") is not None:
                    raise HTTPException(
                        status_code=400,
                        detail=f"新增规则的第 {idx + 1} 条条线不能携带已有 ID",
                    )
        normalized = _normalize_tracks_payload(db, None, raw_tracks)
        _attach_legacy_coverages(normalized, slots)
        pending_plan = _normalize_pending_plan(
            db, None,
            body.get("coverage_plan") if "coverage_plan" in body else None,
            slots, normalized,
        )

    codes = [r.code for r in db.query(ScheduleRule).all()]
    nums = [int(c[1:]) for c in codes if c.startswith("v") and c[1:].isdigit()]
    try:
        rule = ScheduleRule(
            code=f"v{max(nums, default=0) + 1}",
            name=name,
            effective_from=effective_from,
            kind=RULE_KIND_TRACK_BASED,
            locked=False,
            slots=slots,
            coverage_plan={},
        )
        db.add(rule)
        db.flush()
        if normalized is not None and pending_plan is not None:
            _apply_tracks(db, rule, normalized, pending_plan)
        _add_audit(
            db, current, "create", target_id=rule.code, target_type="rule",
            detail=f"新增规则版本「{name}」（{effective_from} 起生效）",
        )
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise
    db.refresh(rule)
    return _serialize_rule(db, rule)


@router.put("/rules/{rule_id}/config", response_model=dict)
def save_rule_config(
    rule_id: int,
    body: dict,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """编辑配置弹窗的整版原子保存

    允许部分覆盖与显式「无需值班」：未安排只产生提醒，不阻止保存；
    重复归属在规则级覆盖计划中结构上不可能出现。
    """
    rule = _get_rule_or_404(db, rule_id)
    _ensure_rule_mutable(rule)

    name = _validate_rule_name(body.get("name", rule.name))
    effective_from = _validate_effective_from(
        db, body.get("effective_from", rule.effective_from), exclude_rule_id=rule.id
    )
    if "slots" in body:
        slots = _validate_slots(body.get("slots"))
    else:
        slots = _rule_slots(rule)
    if "tracks" not in body:
        raise HTTPException(status_code=400, detail="缺少条线配置 tracks")

    normalized = _normalize_tracks_payload(db, rule.id, body.get("tracks"))
    _attach_legacy_coverages(normalized, slots)
    pending_plan = _normalize_pending_plan(
        db, rule.id,
        body.get("coverage_plan") if "coverage_plan" in body else None,
        slots, normalized,
    )
    # 提醒只统计「未安排」的格：已归属条线（tuple）或显式 off 都不提醒
    assigned_plan: dict[str, dict[str, object]] = {}
    for dt, cells in pending_plan.items():
        for code, val in cells.items():
            assigned_plan.setdefault(dt, {})[code] = (
                1 if isinstance(val, tuple) else val
            )
    warnings = coverage_warnings(
        slots, normalize_coverage_plan(assigned_plan, slots)
    )

    old_desc = f"{rule.name}（{rule.effective_from} 起）"
    try:
        rule.name = name
        rule.effective_from = effective_from
        rule.slots = [dict(s) for s in slots]
        _apply_tracks(db, rule, normalized, pending_plan)
        _add_audit(
            db, current, "update", target_id=rule.code, target_type="rule",
            detail=(
                f"规则版本保存：{old_desc} → {name}（{effective_from} 起），"
                f"共 {len(slots)} 个时段、{len(normalized)} 条条线"
                + (f"，{len(warnings)} 个时段未安排" if warnings else "")
            ),
        )
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise
    db.refresh(rule)
    return _serialize_rule(db, rule)


@router.put("/rules/{rule_id}", response_model=dict)
def update_rule(
    rule_id: int,
    body: dict,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """修改规则版本名称/生效月份

    旧单线规则默认只读；管理员完成二次验证（密码+确认短句）后可临时修改一次，
    修改后仍保持只读并写入审计。其他锁定规则仍须先解锁。
    """
    rule = _get_rule_or_404(db, rule_id)
    step_up = None
    if rule.kind == RULE_KIND_LEGACY_SINGLE:
        step_up = verify_step_up_token(
            db, body.get("step_up_token"), current.id if current else 0, rule_scope(rule.id)
        )
    else:
        _ensure_rule_mutable(rule)

    old_desc = f"{rule.name}（{rule.effective_from} 起）"
    if "name" in body:
        rule.name = _validate_rule_name(body.get("name"))
    if "effective_from" in body:
        rule.effective_from = _validate_effective_from(
            db, body.get("effective_from"), exclude_rule_id=rule.id
        )

    detail = f"规则版本修改：{old_desc} → {rule.name}（{rule.effective_from} 起）"
    if step_up is not None:
        consume_step_up_token(step_up)
        detail += "；" + step_up_audit_note(step_up)
    _add_audit(db, current, "update", target_id=rule.code, detail=detail, target_type="rule")
    db.commit()
    db.refresh(rule)
    return _serialize_rule(db, rule)


@router.delete("/rules/{rule_id}")
def delete_rule(
    rule_id: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """删除规则版本（旧规则/锁定规则/被排班记录引用的规则不可删）"""
    rule = _get_rule_or_404(db, rule_id)
    _ensure_rule_mutable(rule, "旧单线规则为历史存档，不可删除")
    used = db.query(Schedule.id).filter(Schedule.rule_version == rule.code).first()
    if used:
        raise HTTPException(
            status_code=400, detail=f"规则版本「{rule.name}」已用于排班记录，不可删除"
        )
    track_ids = [t.id for t in db.query(Track).filter(Track.rule_id == rule_id).all()]
    if track_ids:
        db.query(TrackGroup).filter(TrackGroup.track_id.in_(track_ids)).delete(
            synchronize_session=False
        )
    db.query(Track).filter(Track.rule_id == rule_id).delete(synchronize_session=False)
    db.delete(rule)
    _add_audit(db, current, "delete", target_id=rule.code, detail=f"删除规则版本「{rule.name}」", target_type="rule")
    db.commit()
    return {"deleted": True}


@router.post("/rules/{rule_id}/lock", response_model=dict)
def lock_rule(
    rule_id: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """锁定规则版本：锁定后前后端均拒绝修改与删除"""
    rule = _get_rule_or_404(db, rule_id)
    if rule.kind == RULE_KIND_LEGACY_SINGLE:
        raise HTTPException(status_code=400, detail="旧单线规则为历史存档，无需锁定")
    if not rule.locked:
        rule.locked = True
        _add_audit(
            db, current, "lock", target_id=rule.code, target_type="rule",
            detail=f"锁定规则版本「{rule.name}」",
        )
        db.commit()
        db.refresh(rule)
    return _serialize_rule(db, rule)


@router.post("/rules/{rule_id}/unlock", response_model=dict)
def unlock_rule(
    rule_id: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """解锁规则版本（解锁后允许重新编辑配置）"""
    rule = _get_rule_or_404(db, rule_id)
    if rule.kind == RULE_KIND_LEGACY_SINGLE:
        raise HTTPException(status_code=400, detail="旧单线规则为历史存档，不可解锁")
    if rule.locked:
        rule.locked = False
        _add_audit(
            db, current, "unlock", target_id=rule.code, target_type="rule",
            detail=f"解锁规则版本「{rule.name}」",
        )
        db.commit()
        db.refresh(rule)
    return _serialize_rule(db, rule)


@router.post("/rules/{rule_id}/tracks", response_model=dict)
def create_track(
    rule_id: int,
    body: dict,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """在规则版本下新增条线（增量接口；可附带负责范围并写入覆盖计划）"""
    rule = _get_rule_or_404(db, rule_id)
    _ensure_rule_mutable(rule, "旧单线规则为历史存档，不可新增条线")
    name = str(body.get("name", "")).strip()
    if not name or len(name) > 30:
        raise HTTPException(status_code=400, detail="条线名称必填，且不超过 30 字")

    slots = _rule_slots(rule)
    coverages = None
    if "coverages" in body or "day_types" in body:
        coverages = _parse_legacy_track_coverages(body, slots)
    t = Track(
        code=f"t{uuid.uuid4().hex[:8]}",
        name=name,
        rule_id=rule.id,
    )
    db.add(t)
    db.flush()
    if coverages is not None:
        plan = _effective_plan(db, rule)
        _assign_track_ownership(plan, t.id, coverages)
        rule.coverage_plan = plan
    _add_audit(
        db, current, "create_track", target_id=str(t.id),
        detail=(
            f"规则「{rule.name}」新增条线「{name}」，负责范围："
            f"{_coverage_desc(coverages or {}, slots)}"
        ),
    )
    db.commit()
    db.refresh(t)
    return _serialize_track(db, t, rule, _effective_plan(db, rule))


@router.put("/{track_id}", response_model=dict)
def update_track(
    track_id: int,
    body: dict,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """更新条线名称和/或负责范围（增量接口；完整编辑请使用整版保存）"""
    t = _get_track_or_404(db, track_id)
    rule = _get_rule_or_404(db, t.rule_id) if t.rule_id is not None else None
    _ensure_rule_mutable(rule)
    slots = _rule_slots(rule)
    plan = _effective_plan(db, rule) if rule is not None else {}

    changes = []
    if "name" in body:
        name = str(body.get("name", "")).strip()
        if not name or len(name) > 30:
            raise HTTPException(status_code=400, detail="条线名称必填，且不超过 30 字")
        t.name = name
        changes.append(f"名称→{name}")
    if "coverages" in body or "day_types" in body:
        coverages = _parse_legacy_track_coverages(body, slots)
        _clear_track_ownership(plan, t.id)
        _assign_track_ownership(plan, t.id, coverages)
        if rule is not None:
            rule.coverage_plan = plan
        changes.append("负责范围→" + _coverage_desc(coverages, slots))

    if changes:
        _add_audit(
            db, current, "update_track", target_id=str(t.id),
            detail=f"条线「{t.name}」修改：" + "；".join(changes),
        )
    db.commit()
    db.refresh(t)
    return _serialize_track(db, t, rule, _effective_plan(db, rule) if rule else {})


@router.delete("/{track_id}")
def delete_track(
    track_id: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """删除条线（其覆盖格变为「未安排」；历史记录中的条线名称保留在排班 JSON 内）"""
    t = _get_track_or_404(db, track_id)
    rule = db.get(ScheduleRule, t.rule_id) if t.rule_id is not None else None
    _ensure_rule_mutable(rule, "旧单线规则为历史存档，不可删除条线")
    if rule is not None and rule.kind == RULE_KIND_TRACK_BASED:
        plan = _effective_plan(db, rule)
        _clear_track_ownership(plan, t.id)
        rule.coverage_plan = plan
    db.query(TrackGroup).filter(TrackGroup.track_id == track_id).delete(
        synchronize_session=False
    )
    name = t.name
    db.delete(t)
    _add_audit(db, current, "delete_track", target_id=str(track_id), detail=f"删除条线「{name}」")
    db.commit()
    return {"deleted": True}


@router.put("/{track_id}/groups")
def set_track_groups(
    track_id: int,
    body: dict,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """整体更新某条线的组序列（顺序即轮转顺序，允许只选部分组）"""
    track = _get_track_or_404(db, track_id)
    rule = db.get(ScheduleRule, track.rule_id) if track.rule_id is not None else None
    _ensure_rule_mutable(rule)
    group_ids = _validate_group_ids(db, body.get("group_ids"))

    old_rows = (
        db.query(TrackGroup, ShiftGroup)
        .join(ShiftGroup, ShiftGroup.id == TrackGroup.group_id)
        .filter(TrackGroup.track_id == track_id)
        .order_by(TrackGroup.order_id.asc())
        .all()
    )
    old_desc = " → ".join(g.name for _, g in old_rows) or "（空）"
    new_names = [
        g.name for g in (
            db.query(ShiftGroup).filter(ShiftGroup.id.in_(group_ids)).all()
            if group_ids else []
        )
    ]

    db.query(TrackGroup).filter(TrackGroup.track_id == track_id).delete()
    for order, gid in enumerate(group_ids, 1):
        db.add(TrackGroup(track_id=track_id, group_id=gid, order_id=order))

    _add_audit(
        db, current, "set_groups", target_id=str(track_id),
        detail=f"条线「{track.name}」组序列变更：{old_desc} → {' → '.join(new_names) or '（空）'}",
    )
    db.commit()
    return {"msg": "已更新", "track_id": track_id, "count": len(group_ids)}
