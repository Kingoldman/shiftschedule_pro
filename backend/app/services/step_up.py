"""管理员二次验证（step-up）服务

用于保护不可逆的高风险修改：已封印的历史排班、旧单线规则配置。
流程：前端先取确认短句 → 管理员输入当前密码 + 完整短句（+ 可选原因）→
后端校验通过后签发 5 分钟有效、绑定具体对象范围、只能使用一次的凭证；
真正执行保存时校验并消耗凭证，操作完成后对象保持封印/只读并写入审计。
"""
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.admin import Admin
from app.models.schedule import Schedule
from app.models.step_up import StepUpToken
from app.models.track import ScheduleRule, RULE_KIND_LEGACY_SINGLE, RULE_KIND_TRACK_BASED

STEP_UP_TTL_SECONDS = 300
_SCHEDULE_SCOPE_RE = re.compile(r"^schedule:(\d{4})-(0[1-9]|1[0-2])$")
_RULE_SCOPE_RE = re.compile(r"^rule:(\d+)$")


def _utcnow() -> datetime:
    """与项目其他时间字段一致：存 naive UTC"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def schedule_scope(year: int, month: int) -> str:
    return f"schedule:{year:04d}-{month:02d}"


def rule_scope(rule_id: int) -> str:
    return f"rule:{rule_id}"


def schedule_phrase(year: int, month: int) -> str:
    return f"确认修改 {year}年{month:02d}月 已封印排班"


def legacy_rule_phrase(rule: ScheduleRule) -> str:
    return f"确认修改旧规则 {rule.name}"


def _record_is_sealed(db: Session, record: Schedule) -> bool:
    """判定排班记录是否属于旧单线规则封印（与 schedule.py 的 _is_sealed 一致）"""
    rule = None
    if record.rule_version:
        rule = (
            db.query(ScheduleRule)
            .filter(ScheduleRule.code == record.rule_version)
            .first()
        )
    if rule is None:
        key = f"{record.year:04d}-{record.month:02d}"
        rule = (
            db.query(ScheduleRule)
            .filter(ScheduleRule.effective_from <= key)
            .order_by(ScheduleRule.effective_from.desc(), ScheduleRule.id.desc())
            .first()
        )
    legacy = rule is None or rule.kind != RULE_KIND_TRACK_BASED
    return legacy and bool(record.locked)


def resolve_scope(db: Session, scope: str) -> dict:
    """校验范围合法且对象确实处于受保护状态，返回确认短句与对象信息"""
    scope = str(scope or "").strip()
    m = _SCHEDULE_SCOPE_RE.match(scope)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        record = (
            db.query(Schedule)
            .filter(Schedule.year == year, Schedule.month == month)
            .first()
        )
        if not record:
            raise HTTPException(status_code=404, detail="排班记录不存在")
        if not _record_is_sealed(db, record):
            raise HTTPException(
                status_code=400, detail="该月份不是已封印的旧规则排班，无需二次验证"
            )
        return {
            "scope": scope,
            "target_label": f"{year}年{month:02d}月排班",
            "phrase": schedule_phrase(year, month),
        }
    m = _RULE_SCOPE_RE.match(scope)
    if m:
        rule = db.get(ScheduleRule, int(m.group(1)))
        if not rule:
            raise HTTPException(status_code=404, detail="规则版本不存在")
        if rule.kind != RULE_KIND_LEGACY_SINGLE:
            raise HTTPException(
                status_code=400, detail="该规则不是旧单线规则，无需二次验证"
            )
        return {
            "scope": scope,
            "target_label": f"旧规则「{rule.name}」",
            "phrase": legacy_rule_phrase(rule),
        }
    raise HTTPException(status_code=400, detail="不支持的二次验证范围")


def create_step_up_token(
    db: Session, admin: Admin, scope: str, reason: str | None
) -> tuple[StepUpToken, str]:
    clean_reason = str(reason or "").strip()
    if len(clean_reason) > 200:
        raise HTTPException(status_code=400, detail="操作原因不超过 200 字")
    raw = secrets.token_urlsafe(32)
    now = _utcnow()
    token = StepUpToken(
        token_hash=_hash_token(raw),
        admin_id=admin.id,
        scope=scope,
        reason=clean_reason or None,
        expires_at=now + timedelta(seconds=STEP_UP_TTL_SECONDS),
    )
    db.add(token)
    db.flush()
    return token, raw


def verify_step_up_token(
    db: Session, raw: str | None, admin_id: int, scope: str
) -> StepUpToken:
    """校验一次性凭证（不消耗）：缺失/无效/过期/已用/范围不符均拒绝"""
    if not raw:
        raise HTTPException(
            status_code=403,
            detail="该操作需要管理员二次验证（密码 + 确认短句），请先完成验证",
        )
    token = (
        db.query(StepUpToken)
        .filter(
            StepUpToken.token_hash == _hash_token(str(raw)),
            StepUpToken.admin_id == admin_id,
            StepUpToken.scope == scope,
        )
        .first()
    )
    if token is None:
        raise HTTPException(
            status_code=403, detail="二次验证凭证无效或与当前操作不匹配，请重新验证"
        )
    if token.used_at is not None:
        raise HTTPException(
            status_code=403, detail="二次验证凭证已使用（一次操作后失效），请重新验证"
        )
    if token.expires_at < _utcnow():
        raise HTTPException(
            status_code=403, detail="二次验证已过期（有效期 5 分钟），请重新验证"
        )
    return token


def consume_step_up_token(token: StepUpToken) -> None:
    """操作成功时消耗凭证，确保一次验证只执行一次修改"""
    token.used_at = _utcnow()


def step_up_audit_note(token: StepUpToken) -> str:
    reason = token.reason or "未填写"
    return f"【管理员二次验证临时修改】原因：{reason}；操作后保持封印/只读"
