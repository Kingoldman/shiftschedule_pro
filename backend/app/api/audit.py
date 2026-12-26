"""操作日志（操作审计）查询接口

AuditLog 自建表起就一直在被各写接口写入（组/员工的增删改、排班的生成与保存、
日期设置、登录登出等），但此前**没有任何查询入口**，「谁在什么时候改了什么」
只能靠翻数据库。人员变更日志（EmployeeStateLog）则被塞进每月排班快照里代劳，
既语义错位（它是全局时间线，不是某月排班的附属），又会随月份越堆越多。

本模块把操作日志扶正成独立只读接口：
- 只读，不写；写入仍由各业务接口的 `_add_audit` 负责；
- 仅管理员可访问（记录里含操作人与业务细节）。
"""
from datetime import date, datetime, time as dtime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_admin
from app.models.audit_log import AuditLog

router = APIRouter()


@router.get("", dependencies=[Depends(get_current_admin)])
def list_audit_logs(
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1, description="页码，从 1 开始"),
    page_size: int = Query(50, ge=1, le=200, description="每页条数"),
    start_date: date | None = Query(None, description="起始日期（含）"),
    end_date: date | None = Query(None, description="结束日期（含）"),
    action: str | None = Query(None, description="动作类型，如 create/update/delete/lock"),
    target_type: str | None = Query(None, description="对象类型，如 employee/group/schedule"),
    actor: str | None = Query(None, description="操作者用户名（支持模糊匹配）"),
    keyword: str | None = Query(None, description="在描述/对象标识/操作者中模糊匹配"),
):
    """分页查询操作日志，按时间倒序"""
    q = db.query(AuditLog)

    if start_date:
        q = q.filter(AuditLog.created_at >= datetime.combine(start_date, dtime.min))
    if end_date:
        q = q.filter(AuditLog.created_at <= datetime.combine(end_date, dtime.max))
    if action:
        q = q.filter(AuditLog.action == action)
    if target_type:
        q = q.filter(AuditLog.target_type == target_type)
    if actor and actor.strip():
        # 模糊匹配：前端是输入框，输入部分字符即可筛（不再要求从一堆账号里精确选中）
        q = q.filter(AuditLog.actor.like(f"%{actor.strip()}%"))
    if keyword:
        like = f"%{keyword}%"
        q = q.filter(
            or_(
                AuditLog.detail.like(like),
                AuditLog.target_id.like(like),
                AuditLog.actor.like(like),
            )
        )

    total = q.count()
    items = (
        q.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            {
                "id": a.id,
                "actor": a.actor,
                "action": a.action,
                "target_type": a.target_type,
                "target_id": a.target_id,
                "detail": a.detail,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in items
        ],
    }


@router.get("/facets", dependencies=[Depends(get_current_admin)])
def audit_facets(db: Session = Depends(get_db)):
    """筛选项：库里实际出现过的动作类型 / 对象类型 / 操作人（去重，供前端下拉）"""
    actions = sorted({r[0] for r in db.query(AuditLog.action).distinct() if r[0]})
    target_types = sorted({r[0] for r in db.query(AuditLog.target_type).distinct() if r[0]})
    actors = sorted({r[0] for r in db.query(AuditLog.actor).distinct() if r[0]})
    return {"actions": actions, "target_types": target_types, "actors": actors}
