"""轻量数据库迁移

为什么需要它：SQLAlchemy 的 `create_all()` 只会创建**不存在**的表，
既不会给已有表补列，也不会修改已有表的约束。本项目的两处改动都触碰了这个边界：

1. 新增列：`schedule.version`、`schedule.start_group_id`、`admin.token_version`
   —— 老库没有这几列，直接查询会报 "no such column"。
2. 修改约束：`employee_state_log` 原本声明了
   `FOREIGN KEY(employee_id) REFERENCES employee(id) ON DELETE CASCADE`。
   现在该表改为「留档表」，要求删除员工时日志保留。但老库的建表语句里
   外键约束已经固化，光改 Python 模型对已有数据库无效 ——
   一旦启用 `PRAGMA foreign_keys=ON`，删除员工仍会连带删掉日志。
   SQLite 不支持 ALTER CONSTRAINT，只能重建表。

这里用最小代价处理：每次启动时检查，缺什么补什么，全部幂等（可重复执行）。
如果日后结构演进变复杂，建议换成 Alembic。
"""
import logging

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.database import Base, engine

logger = logging.getLogger(__name__)

# 需要补齐的列：{表名: [(列名, 列定义 SQL, 默认值)]}
_ADDED_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "schedule": [
        ("version", "ALTER TABLE schedule ADD COLUMN version INTEGER NOT NULL DEFAULT 1"),
        # 起始组：保存排班时记录，重新进入排班界面时原样回显
        (
            "start_group_id",
            "ALTER TABLE schedule ADD COLUMN start_group_id INTEGER",
        ),
        # 排班规则版本：v1=单线轮转（切换点前），v2=双条线；NULL 老记录回填 v1
        (
            "rule_version",
            "ALTER TABLE schedule ADD COLUMN rule_version VARCHAR(4)",
        ),
        # v2 轮转游标：每条线该月排到的最后一个组 {"<track_id>": <group_id>}
        (
            "track_cursors",
            "ALTER TABLE schedule ADD COLUMN track_cursors JSON",
        ),
    ],
    "employee": [
        # 软删除标记：删除员工改为打标记，保留 id 供历史统计追溯
        ("deleted_at", "ALTER TABLE employee ADD COLUMN deleted_at DATETIME"),
    ],
    "admin": [
        (
            "token_version",
            "ALTER TABLE admin ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1",
        ),
    ],
    "schedule_rule": [
        # 规则版本锁定标志：锁定后拒绝一切配置修改/删除
        (
            "locked",
            "ALTER TABLE schedule_rule ADD COLUMN locked INTEGER NOT NULL DEFAULT 0",
        ),
        # 规则版本自己的班次时段列表（JSON）：[{"code","name"}, ...]
        (
            "slots",
            "ALTER TABLE schedule_rule ADD COLUMN slots JSON",
        ),
        # 规则级覆盖计划（日期性质×时段 -> 条线ID | "off"；缺失=未安排）
        (
            "coverage_plan",
            "ALTER TABLE schedule_rule ADD COLUMN coverage_plan JSON",
        ),
    ],
    "track": [
        # 所属规则版本：老库的条线统一挂到初始的 v2 规则版本
        (
            "rule_id",
            "ALTER TABLE track ADD COLUMN rule_id INTEGER",
        ),
        # 该条线负责的日期性质（JSON 数组）；替代旧代码里写死的映射
        (
            "day_types",
            "ALTER TABLE track ADD COLUMN day_types JSON",
        ),
        # 日期性质 × 时段覆盖矩阵（JSON 对象）；旧的 day_types 按全天映射过来
        (
            "coverages",
            "ALTER TABLE track ADD COLUMN coverages JSON",
        ),
    ],
}


def _table_exists(db: Session, table: str) -> bool:
    row = db.execute(
        text("SELECT name FROM sqlite_master WHERE type='table' AND name=:t"),
        {"t": table},
    ).first()
    return row is not None


def _existing_columns(db: Session, table: str) -> set[str]:
    rows = db.execute(text(f"PRAGMA table_info({table})")).fetchall()
    return {r[1] for r in rows}


def _add_missing_columns(db: Session) -> None:
    for table, columns in _ADDED_COLUMNS.items():
        if not _table_exists(db, table):
            continue
        existing = _existing_columns(db, table)
        for col, ddl in columns:
            if col in existing:
                continue
            db.execute(text(ddl))
            logger.info("迁移：表 %s 已补充列 %s", table, col)


def _has_foreign_key(db: Session, table: str) -> bool:
    rows = db.execute(text(f"PRAGMA foreign_key_list({table})")).fetchall()
    return len(rows) > 0


def _rebuild_state_log_without_fk(db: Session) -> None:
    """重建 employee_state_log，去掉外键约束，使其真正成为留档表

    SQLite 不支持直接删除/修改外键约束，标准做法是：
    建新表 → 拷数据 → 删旧表 → 重命名 → 重建索引。

    注意：`PRAGMA foreign_keys` 在事务内部是空操作（SQLite 明确规定），
    而 SQLAlchemy Session 默认处于事务中，所以在 Session 里关外键是无效的。
    这里改用 engine.raw_connection() 走 autocommit 连接执行，确保 PRAGMA 生效。
    """
    table = "employee_state_log"
    if not _table_exists(db, table):
        return
    if not _has_foreign_key(db, table):
        return  # 已经是新结构，跳过

    logger.info("迁移：重建 %s 以移除外键约束（改为留档表）", table)
    conn = engine.raw_connection()
    try:
        cur = conn.cursor()
        cur.execute("PRAGMA foreign_keys=OFF")
        cur.execute(
            """
            CREATE TABLE employee_state_log__new (
                id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                employee_id INTEGER,
                employee_name VARCHAR(255) NOT NULL,
                old_state INTEGER NOT NULL,
                new_state INTEGER NOT NULL,
                changed_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cur.execute(
            """
            INSERT INTO employee_state_log__new
                (id, employee_id, employee_name, old_state, new_state, changed_at)
            SELECT id, employee_id, employee_name, old_state, new_state, changed_at
            FROM employee_state_log
            """
        )
        cur.execute("DROP TABLE employee_state_log")
        cur.execute("ALTER TABLE employee_state_log__new RENAME TO employee_state_log")
        cur.execute(
            "CREATE INDEX ix_employee_state_log_employee_id "
            "ON employee_state_log (employee_id)"
        )
        conn.commit()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()
        logger.info("迁移：%s 重建完成，历史日志已保留", table)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _seed_rules_and_tracks(db: Session) -> None:
    """种子/升级：规则版本（v1 旧单线、v2 条线）与初始条线。全部幂等。

    - 新库：创建 v1、v2 规则和 v2 下的两条默认条线
    - 旧库（上一版）：读取 rule_config.v2_start 作为 v2 生效月，
      给老 track 行补 rule_id/day_types，最后删除旧的 rule_config 表
    """
    from app.models.track import (
        ScheduleRule,
        Track,
        RULE_KIND_LEGACY_SINGLE,
        RULE_KIND_TRACK_BASED,
    )
    from app.models.audit_log import AuditLog
    from app.models.schedule import Schedule
    from app.services.schedule_service import default_slots, normalize_slots

    # 读取上一版 rule_config 里的 v2 切换点（如果存在）
    v2_start = "2027-01"
    if _table_exists(db, "rule_config"):
        row = db.execute(
            text("SELECT value FROM rule_config WHERE key='v2_start'")
        ).first()
        if row and row[0]:
            v2_start = row[0]

    rules = {r.code: r for r in db.query(ScheduleRule).all()}
    if "v1" not in rules:
        earliest = db.execute(
            text("SELECT MIN(year * 100 + month) FROM schedule")
        ).scalar()
        legacy_from = "2024-07"
        if earliest:
            y, m = divmod(int(earliest), 100)
            legacy_from = f"{y:04d}-{m:02d}"
        v1 = ScheduleRule(
            code="v1", name="单线轮转",
            effective_from=legacy_from, kind=RULE_KIND_LEGACY_SINGLE,
            slots=[],
        )
        db.add(v1)
        db.flush()
        rules["v1"] = v1
        logger.info("迁移：已创建 v1 旧单线规则（生效 %s 起）", legacy_from)

    if "v2" not in rules:
        v2 = ScheduleRule(
            code="v2", name="双条线轮转",
            effective_from=v2_start, kind=RULE_KIND_TRACK_BASED,
            slots=default_slots(),
        )
        db.add(v2)
        db.flush()
        rules["v2"] = v2
        logger.info("迁移：已创建 v2 条线规则（生效 %s 起）", v2_start)

    # 补齐规则版本的班次时段：旧单线规则不适用（空列表）；条线规则默认日间/夜间
    for r in rules.values():
        if r.kind == RULE_KIND_LEGACY_SINGLE:
            if r.slots is None:
                r.slots = []
            if r.coverage_plan is None:
                r.coverage_plan = {}
        elif not normalize_slots(r.slots):
            r.slots = default_slots()

    v2 = rules["v2"]
    v2_slot_codes = [s["code"] for s in normalize_slots(v2.slots)]
    defaults = {
        "weekend": ["weekend", "holiday"],
        "workday": ["workday", "vacation"],
    }

    def _full_day_coverages(day_types: list[str]) -> dict[str, list[str]]:
        if not v2_slot_codes:
            return {}
        return {dt: list(v2_slot_codes) for dt in day_types}

    tracks = db.query(Track).order_by(Track.id.asc()).all()
    if not tracks:
        db.add_all([
            Track(code="weekend", name="周末/节假日线", rule_id=v2.id,
                  day_types=list(defaults["weekend"]),
                  coverages=_full_day_coverages(defaults["weekend"])),
            Track(code="workday", name="工作日线", rule_id=v2.id,
                  day_types=list(defaults["workday"]),
                  coverages=_full_day_coverages(defaults["workday"])),
        ])
        db.flush()
        logger.info("迁移：已创建初始条线（周末/节假日线、工作日线）")
    else:
        rules_by_id = {r.id: r for r in rules.values()}
        for t in tracks:
            if t.rule_id is None:
                t.rule_id = v2.id
            if t.day_types is None:
                t.day_types = list(defaults.get(t.code, []))
            if t.coverages is None:
                owner_rule = rules_by_id.get(t.rule_id) or v2
                codes = [s["code"] for s in normalize_slots(owner_rule.slots)]
                t.coverages = (
                    {dt: list(codes) for dt in (t.day_types or [])} if codes else {}
                )

    # 规则级覆盖计划迁移：已有的条线级 coverages/day_types 反向汇总为唯一归属计划
    db.flush()
    all_tracks = db.query(Track).order_by(Track.id.asc()).all()
    rules_by_id = {r.id: r for r in rules.values()}
    for r in rules.values():
        if r.kind != RULE_KIND_TRACK_BASED or r.coverage_plan is not None:
            continue
        rule_slots = normalize_slots(r.slots)
        valid_codes = [s["code"] for s in rule_slots]
        plan: dict[str, dict[str, object]] = {}
        for t in all_tracks:
            if t.rule_id != r.id:
                continue
            raw_cov = t.coverages
            if raw_cov is None:
                raw_cov = {dt: list(valid_codes) for dt in (t.day_types or [])}
            if not isinstance(raw_cov, dict):
                continue
            for dt, codes in raw_cov.items():
                if not isinstance(codes, list):
                    continue
                for code in codes:
                    if code in valid_codes:
                        plan.setdefault(dt, {}).setdefault(code, t.id)
        r.coverage_plan = plan

    # 存量排班记录统一回填 v1（NULL 视为老规则产物）
    db.execute(
        text("UPDATE schedule SET rule_version='v1' WHERE rule_version IS NULL")
    )

    # 解封历史损坏记录：schedule_json 为空说明数据曾因数据库损坏丢失，
    # 需要允许用户用旧规则重新生成该月。仅处理空 JSON 的 v1 记录，幂等。
    damaged = (
        db.query(Schedule)
        .filter(
            Schedule.locked.is_(True),
            Schedule.rule_version == "v1",
            Schedule.schedule_json == [],
        )
        .all()
    )
    for record in damaged:
        record.locked = False
        db.add(AuditLog(
            actor="system",
            action="unseal_damaged",
            target_type="schedule",
            target_id=f"{record.year}-{record.month:02d}",
            detail="数据库损坏导致该月排班数据丢失，自动解封以便用旧规则重新生成",
        ))
        logger.warning(
            "迁移：已解封损坏的排班记录 %d-%02d（schedule_json 为空），"
            "请用旧规则重新生成后重新锁定",
            record.year, record.month,
        )

    # 旧的切换点配置表已并入 schedule_rule，删除旧表避免两套来源并存
    if _table_exists(db, "rule_config"):
        db.execute(text("DROP TABLE rule_config"))
        logger.info("迁移：已移除旧表 rule_config（切换点配置并入 schedule_rule）")


def run_migrations(db: Session) -> None:
    """启动时执行：建新表 + 补列 + 按需重建日志表 + 种子数据。全部幂等。"""
    # 1. 创建新表（audit_log、schedule_rule、track、track_group 等）
    Base.metadata.create_all(bind=engine)

    # 2. 补齐新增列
    _add_missing_columns(db)

    # 3. 日志表去外键
    _rebuild_state_log_without_fk(db)

    # 4. 规则版本/条线种子与升级迁移
    _seed_rules_and_tracks(db)

    db.commit()
