"""员工管理接口

注意：batch/sort 路由必须放在 /{emp_id} 之前。

【软删除】删除员工只置 deleted_at，不物理删。原因：历史排班记录里的
employees 存的是当时的 (id, name)，统计按 id 匹配；物理删除后重建同名人员
会拿到新 id，旧记录一条都匹配不上，历史统计直接断链。
因此姓名唯一只在「在册者」之间校验，同名已删除者不占名，
新建时可选择「接续历史」复用原 id。
「已删除」只是从列表移出、不再参与排班，不代表离职；历史统计仍保留。
如需彻底移除，再调 DELETE /{emp_id}/purge（需先删除，前端会二次确认）。
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_admin
from app.core.security import hash_password
from app.models.admin import Admin
from app.models.employee import Employee
from app.models.group import ShiftGroup
from app.models.state_log import EmployeeStateLog
from app.models.audit_log import AuditLog
from app.models.employee_account import EmployeeAccount
from app.schemas.employee import (
    EmployeeCreate, EmployeeUpdate, EmployeeOut, EmployeeBatchSort,
    EmployeeAccountIn, EmployeeAccountOut,
)

router = APIRouter()


def _add_audit(
    db: Session,
    current: Admin | None,
    action: str,
    target_id: str = "",
    detail: str | None = None,
) -> None:
    """记录一条操作审计日志"""
    db.add(
        AuditLog(
            actor=current.username if current else "",
            action=action,
            target_type="employee",
            target_id=target_id,
            detail=detail,
        )
    )


# 只读：排班管理页展示值班人员、计算组内人数需要员工名单，未登录访客也能查看
# （只返回姓名/组/状态等展示字段，不含账号、密码等敏感信息；所有写操作仍需管理员）
@router.get(
    "",
    response_model=list[EmployeeOut],
)
def list_employees(
    response: Response,
    group_id: int | None = Query(None, description="按组筛选"),
    state: int | None = Query(None, description="按状态筛选 1值班 0不值班"),
    keyword: str | None = Query(None, description="姓名搜索"),
    page: int | None = Query(None, ge=1, description="页码，从 1 开始；不传则返回全部"),
    page_size: int | None = Query(
        None, ge=1, le=500, description="每页条数；需与 page 同时使用"
    ),
    include_deleted: bool = Query(False, description="是否包含已删除（软删除）人员"),
    db: Session = Depends(get_db),
):
    """获取员工列表，支持按组、状态、姓名筛选，并支持可选分页

    说明：分页是可选的。人员管理页需要一次性拿到全量数据做拖拽排序，
    因此默认不分页、保持与旧版一致的返回结构；数据量变大后可传
    page/page_size 启用分页，总条数通过响应头 X-Total-Count 返回。
    """
    q = db.query(Employee)
    # 默认只看在册人员；人员管理页可显式带上已删除者
    if not include_deleted:
        q = q.filter(Employee.deleted_at.is_(None))
    if group_id is not None:
        q = q.filter(Employee.group_id == group_id)
    if state is not None:
        q = q.filter(Employee.state == state)
    if keyword:
        q = q.filter(Employee.name.like(f"%{keyword}%"))

    total = q.count()
    response.headers["X-Total-Count"] = str(total)

    q = q.order_by(Employee.group_id.asc(), Employee.order_id.asc())
    if page is not None and page_size is not None:
        q = q.offset((page - 1) * page_size).limit(page_size)

    emps = q.all()

    group_map = {g.id: g.name for g in db.query(ShiftGroup).all()}

    result = []
    for e in emps:
        out = EmployeeOut.model_validate(e)
        out.group_name = group_map.get(e.group_id) if e.group_id else None
        result.append(out)
    return result


@router.get("/check-name", dependencies=[Depends(get_current_admin)])
def check_name(
    name: str = Query(..., min_length=1, max_length=10, description="待新建的姓名"),
    db: Session = Depends(get_db),
):
    """新建前预检姓名：是否与在册人员重名、是否存在同名已删除人员

    前端据此决定要不要问用户「接续历史」——同名的已删除者很可能就是
    同一个人回来了（删掉 A 又新建 A），接续才能让历史统计接上。
    """
    active = (
        db.query(Employee)
        .filter(Employee.name == name, Employee.deleted_at.is_(None))
        .first()
    )
    if active:
        return {"active": True, "deleted": None}

    deleted = (
        db.query(Employee)
        .filter(Employee.name == name, Employee.deleted_at.isnot(None))
        .order_by(Employee.deleted_at.desc())
        .first()
    )
    if not deleted:
        return {"active": False, "deleted": None}

    return {
        "active": False,
        "deleted": {
            "id": deleted.id,
            "name": deleted.name,
            "deleted_at": deleted.deleted_at.isoformat() if deleted.deleted_at else None,
        },
    }


@router.post("", response_model=EmployeeOut)
def create_employee(
    body: EmployeeCreate,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """新增员工

    body.restore_id 非空时表示「接续历史」：复用该已删除人员的 id，
    恢复为在职并按本次提交覆盖姓名/组/状态/序号。
    """
    # 重名校验只在在册人员之间：已删除者不占名
    dup = (
        db.query(Employee)
        .filter(Employee.name == body.name, Employee.deleted_at.is_(None))
        .first()
    )
    if dup:
        raise HTTPException(status_code=400, detail="姓名已存在，请修改后重试")
    if body.group_id and not db.get(ShiftGroup, body.group_id):
        raise HTTPException(status_code=400, detail="所选组不存在")
    # 不值班时不能分配组
    if body.state == 0 and body.group_id:
        raise HTTPException(status_code=400, detail="不值班状态无法分配组")

    restoring = None
    if body.restore_id is not None:
        restoring = db.get(Employee, body.restore_id)
        if not restoring:
            raise HTTPException(status_code=404, detail="要接续的人员不存在")
        if restoring.deleted_at is None:
            raise HTTPException(status_code=400, detail="该人员仍在职，无需接续")

    if restoring:
        e = restoring
        e.name = body.name
        e.order_id = body.order_id
        e.state = body.state
        e.group_id = body.group_id if body.state == 1 else None
        e.deleted_at = None
        verb = "接续历史并恢复在职"
    else:
        e = Employee(**body.model_dump(exclude={"restore_id"}))
        if e.state == 0:
            e.group_id = None
        db.add(e)
        verb = "新增员工"

    db.commit()
    db.refresh(e)
    # 记录新增日志：只查一次组，避免原实现里对 db.get 的三次重复往返
    group = db.get(ShiftGroup, e.group_id) if e.group_id else None
    desc = f"{verb}:{e.name}"
    if group:
        desc += f"，分配至第{group.order_id}组「{group.name}」"
    db.add(EmployeeStateLog(
        employee_id=e.id,
        employee_name=desc,
        old_state=0,
        new_state=e.state,
    ))
    _add_audit(db, current, "create", target_id=str(e.id), detail=desc)
    db.commit()
    return EmployeeOut.model_validate(e)


# batch/sort 必须在 /{emp_id} 之前注册
@router.put("/batch/sort", dependencies=[Depends(get_current_admin)])
def batch_sort_employees(body: EmployeeBatchSort, db: Session = Depends(get_db)):
    """批量调整员工排序/分组，前端拖拽后整体提交"""
    group_map = {g.id: g for g in db.query(ShiftGroup).all()}
    for item in body.items:
        e = db.get(Employee, item["id"])
        if e:
            if "order_id" in item and item["order_id"] != e.order_id:
                db.add(EmployeeStateLog(
                    employee_id=e.id,
                    employee_name=f"排序变更:{e.name}，{e.order_id}→{item['order_id']}",
                    old_state=e.order_id,
                    new_state=item["order_id"],
                ))
                e.order_id = item["order_id"]
            if "group_id" in item and item.get("group_id") != e.group_id:
                old_g = group_map.get(e.group_id)
                new_g = group_map.get(item.get("group_id"))
                old_desc = f"第{old_g.order_id}组「{old_g.name}」" if old_g else "未分组"
                new_desc = f"第{new_g.order_id}组「{new_g.name}」" if new_g else "未分组"
                db.add(EmployeeStateLog(
                    employee_id=e.id,
                    employee_name=f"组变更:{e.name}，{old_desc}→{new_desc}",
                    old_state=0,
                    new_state=0,
                ))
                e.group_id = item["group_id"]
    db.commit()
    return {"msg": "已更新"}


@router.put("/{emp_id}", response_model=EmployeeOut)
def update_employee(
    emp_id: int,
    body: EmployeeUpdate,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """更新员工信息"""
    e = db.get(Employee, emp_id)
    if not e:
        raise HTTPException(status_code=404, detail="员工不存在")
    data = body.model_dump(exclude_unset=True)
    if e.deleted_at is not None:
        raise HTTPException(status_code=400, detail="该人员已删除，请先恢复后再编辑")
    # 重名校验：排除自身，且只看在册人员（已删除者不占名）
    if "name" in data and data["name"] != e.name:
        if (
            db.query(Employee)
            .filter(
                Employee.name == data["name"],
                Employee.id != emp_id,
                Employee.deleted_at.is_(None),
            )
            .first()
        ):
            raise HTTPException(status_code=400, detail="姓名已存在，请修改后重试")
    # 处理 group_id：前端传 null 表示清除分组
    if "group_id" in data:
        gid = data["group_id"]
        if gid is not None and not db.get(ShiftGroup, gid):
            raise HTTPException(status_code=400, detail="所选组不存在")

    # 不值班时强制清除分组（无论请求中是否带 group_id，与 create 逻辑保持一致）
    new_state = data.get("state", e.state)
    if new_state == 0:
        data["group_id"] = None

    # 记录变更日志
    old_state = e.state
    old_group_id = e.group_id
    old_order_id = e.order_id

    group_map = {g.id: g for g in db.query(ShiftGroup).all()}

    for k, v in data.items():
        setattr(e, k, v)

    if "state" in data and data["state"] != old_state:
        state_desc = "值班" if data["state"] == 1 else "不值班"
        old_desc = "值班" if old_state == 1 else "不值班"
        db.add(EmployeeStateLog(
            employee_id=e.id,
            employee_name=f"状态变更:{e.name}，{old_desc}→{state_desc}",
            old_state=old_state,
            new_state=data["state"],
        ))
    if "group_id" in data and data.get("group_id") != old_group_id:
        old_g = group_map.get(old_group_id)
        new_g = group_map.get(data.get("group_id"))
        old_gdesc = f"第{old_g.order_id}组「{old_g.name}」" if old_g else "未分组"
        new_gdesc = f"第{new_g.order_id}组「{new_g.name}」" if new_g else "未分组"
        db.add(EmployeeStateLog(
            employee_id=e.id,
            employee_name=f"组变更:{e.name}，{old_gdesc}→{new_gdesc}",
            old_state=0,
            new_state=0,
        ))
    if "order_id" in data and data["order_id"] != old_order_id:
        db.add(EmployeeStateLog(
            employee_id=e.id,
            employee_name=f"排序变更:{e.name}，{old_order_id}→{data['order_id']}",
            old_state=old_order_id,
            new_state=data["order_id"],
        ))

    changes = [k for k in ("name", "state", "group_id", "order_id") if k in data]
    if changes:
        _add_audit(
            db,
            current,
            "update",
            target_id=str(e.id),
            detail=f"更新员工:{e.name}（{'、'.join(changes)}）",
        )
    db.commit()
    db.refresh(e)
    return EmployeeOut.model_validate(e)


@router.delete("/{emp_id}")
def delete_employee(
    emp_id: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """删除员工（软删除：从列表移出、不再参与排班）

    只置 deleted_at 并清空所属组、停用自助账号，**不物理删除**。
    注意这里的「删除」不是「离职」——只是这个人不再值班了。
    历史排班记录里的 employees 存的是当时的 (id, name)，统计按 id 匹配：
    物理删除后若重建同名人员会拿到新 id，旧记录一条都匹配不上，历史统计断链。
    因此这里保留 id，并在新建同名人员时提供「接续历史」复用它；
    确实要彻底移除时，可再调 /{emp_id}/purge（前端会二次确认）。
    """
    e = db.get(Employee, emp_id)
    if not e:
        raise HTTPException(status_code=404, detail="员工不存在")
    if e.deleted_at is not None:
        raise HTTPException(status_code=400, detail="该人员已删除")

    # 记录删除日志：只查一次组
    group = db.get(ShiftGroup, e.group_id) if e.group_id else None
    desc = f"删除员工:{e.name}"
    if group:
        desc += f"，原属第{group.order_id}组「{group.name}」"
    db.add(EmployeeStateLog(
        employee_id=e.id,
        employee_name=desc,
        old_state=e.state,
        new_state=-1,
    ))
    _add_audit(db, current, "delete", target_id=str(e.id), detail=desc)

    e.deleted_at = datetime.now()
    e.group_id = None
    e.state = 0
    # 自助账号一并停用：已删除人员不应还能登录
    account = (
        db.query(EmployeeAccount).filter(EmployeeAccount.employee_id == e.id).first()
    )
    if account:
        account.is_active = False
        account.token_version = (account.token_version or 1) + 1

    db.commit()
    return {"msg": "已删除", "id": e.id}


@router.delete("/{emp_id}/purge")
def purge_employee(
    emp_id: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """彻底删除已删除的人员（不可恢复）

    只允许对已软删除的人员调用（防误删：必须先删除、再彻底删除，前端会二次确认）。
    彻底删除后人员表不再有这条记录，但历史排班的 schedule_json 里存的是当时的人员
    快照（id + 姓名），因此「个人查询」仍能按历史记录查到其值班统计，数据不会丢。
    """
    e = db.get(Employee, emp_id)
    if not e:
        raise HTTPException(status_code=404, detail="员工不存在")
    if e.deleted_at is None:
        raise HTTPException(status_code=400, detail="请先删除该人员，再彻底删除")

    desc = f"彻底删除员工:{e.name}"
    _add_audit(db, current, "delete", target_id=str(e.id), detail=desc)
    # 自助账号连同凭据一并删掉，避免残留可登录入口
    db.query(EmployeeAccount).filter(EmployeeAccount.employee_id == e.id).delete()
    db.delete(e)
    db.commit()
    return {"msg": "已彻底删除", "id": emp_id}


@router.post("/{emp_id}/restore", response_model=EmployeeOut)
def restore_employee(
    emp_id: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """把已删除人员恢复（保留原 id，历史统计自然接续）"""
    e = db.get(Employee, emp_id)
    if not e:
        raise HTTPException(status_code=404, detail="员工不存在")
    if e.deleted_at is None:
        raise HTTPException(status_code=400, detail="该人员未被删除")

    # 恢复时姓名可能已被别人占用
    dup = (
        db.query(Employee)
        .filter(
            Employee.name == e.name,
            Employee.id != emp_id,
            Employee.deleted_at.is_(None),
        )
        .first()
    )
    if dup:
        raise HTTPException(
            status_code=400,
            detail=f"姓名「{e.name}」已被在册人员占用，请先为其中一人改名",
        )

    e.deleted_at = None
    e.state = 1
    e.order_id = 1
    desc = f"恢复员工:{e.name}"
    db.add(EmployeeStateLog(
        employee_id=e.id,
        employee_name=desc,
        old_state=0,
        new_state=1,
    ))
    _add_audit(db, current, "update", target_id=str(e.id), detail=desc)
    db.commit()
    db.refresh(e)
    return EmployeeOut.model_validate(e)


# ---------------------------------------------------------------------------
# 员工自助账号管理
# ---------------------------------------------------------------------------

def _get_employee_or_404(emp_id: int, db: Session) -> Employee:
    e = db.get(Employee, emp_id)
    if not e:
        raise HTTPException(status_code=404, detail="员工不存在")
    return e


@router.get("/accounts")
def list_employee_accounts(
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """批量查询员工账号状态

    单独提供批量接口是为了避免列表页对每个员工发一次请求（N+1）。
    """
    accounts = db.query(EmployeeAccount).all()
    return [
        {
            "employee_id": a.employee_id,
            "username": a.username,
            "is_active": a.is_active,
            "last_login_at": a.last_login_at.isoformat() if a.last_login_at else None,
        }
        for a in accounts
    ]


def _validate_username(username: str, db: Session, exclude_account_id: int | None) -> str:
    """用户名需全局唯一：员工账号之间、以及与管理员账号都不能重名

    登录是统一入口（先查 admin 再查 employee_account），
    若两边重名，admin 会永久抢占该用户名，员工将永远登不进来。
    """
    username = username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="用户名不能为空")
    if db.query(EmployeeAccount).filter(
        EmployeeAccount.username == username,
        EmployeeAccount.id != exclude_account_id,
    ).first():
        raise HTTPException(status_code=400, detail="用户名已被占用")
    if db.query(Admin).filter(Admin.username == username).first():
        raise HTTPException(status_code=400, detail="用户名与管理员账号冲突")
    return username


@router.get("/{emp_id}/account", response_model=EmployeeAccountOut)
def get_employee_account(
    emp_id: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """查询员工是否已开通自助账号"""
    e = _get_employee_or_404(emp_id, db)
    acc = (
        db.query(EmployeeAccount)
        .filter(EmployeeAccount.employee_id == emp_id)
        .first()
    )
    if not acc:
        return EmployeeAccountOut(exists=False, employee_id=emp_id, employee_name=e.name)
    return EmployeeAccountOut(
        exists=True,
        employee_id=emp_id,
        employee_name=e.name,
        username=acc.username,
        is_active=acc.is_active,
        last_login_at=acc.last_login_at,
    )


@router.put("/{emp_id}/account", response_model=EmployeeAccountOut)
def upsert_employee_account(
    emp_id: int,
    body: EmployeeAccountIn,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """开通或修改员工自助账号

    - 首次开通必须提供用户名和密码；
    - 已存在时可只重置密码、或只改启用状态；
    - 重置密码会自增 token_version，使该员工已登录的会话立即失效。
    """
    e = _get_employee_or_404(emp_id, db)
    acc = (
        db.query(EmployeeAccount)
        .filter(EmployeeAccount.employee_id == emp_id)
        .first()
    )

    if acc is None:
        if not body.username or not body.password:
            raise HTTPException(status_code=400, detail="首次开通需同时设置用户名和密码")
        username = _validate_username(body.username, db, exclude_account_id=None)
        acc = EmployeeAccount(
            employee_id=emp_id,
            username=username,
            hashed_password=hash_password(body.password),
            is_active=body.is_active if body.is_active is not None else True,
        )
        db.add(acc)
        db.flush()
        action = "创建"
        detail = f"为员工 {e.name} 开通自助账号「{username}」"
    else:
        action = "修改"
        parts = []
        if body.username and body.username.strip() != acc.username:
            acc.username = _validate_username(body.username, db, acc.id)
            parts.append(f"用户名改为「{acc.username}」")
        if body.password:
            acc.hashed_password = hash_password(body.password)
            # 重置密码即踢下线：避免旧密码持有者继续访问
            acc.token_version = (acc.token_version or 1) + 1
            parts.append("重置密码")
        if body.is_active is not None and body.is_active != acc.is_active:
            acc.is_active = body.is_active
            parts.append("启用" if body.is_active else "停用")
        if not parts:
            raise HTTPException(status_code=400, detail="没有需要更新的内容")
        detail = f"修改员工 {e.name} 的自助账号：" + "、".join(parts)

    db.add(
        AuditLog(
            actor=current.username,
            action=f"account_{action}",
            target_type="employee_account",
            target_id=str(emp_id),
            detail=detail,
        )
    )
    db.commit()
    db.refresh(acc)
    return EmployeeAccountOut(
        exists=True,
        employee_id=emp_id,
        employee_name=e.name,
        username=acc.username,
        is_active=acc.is_active,
        last_login_at=acc.last_login_at,
    )


@router.delete("/{emp_id}/account")
def delete_employee_account(
    emp_id: int,
    current: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """注销员工自助账号（不影响员工本人与其历史值班记录）"""
    e = _get_employee_or_404(emp_id, db)
    acc = (
        db.query(EmployeeAccount)
        .filter(EmployeeAccount.employee_id == emp_id)
        .first()
    )
    if not acc:
        raise HTTPException(status_code=404, detail="该员工尚未开通账号")
    db.delete(acc)
    db.add(
        AuditLog(
            actor=current.username,
            action="account_delete",
            target_type="employee_account",
            target_id=str(emp_id),
            detail=f"注销员工 {e.name} 的自助账号「{acc.username}」",
        )
    )
    db.commit()
    return {"msg": "账号已注销"}
