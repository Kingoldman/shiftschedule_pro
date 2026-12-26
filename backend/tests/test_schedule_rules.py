"""排班规则版本化回归测试（TDD）

锁定行为：
1. 旧库升级：rule_config/v2_start 与旧 track 表迁移为 ScheduleRule + Track.rule_id/day_types
2. 日期性质→条线映射来自条线配置（Track.day_types），不再硬编码在代码里
3. 规则版本按生效月份切换：新增规则版本后，其后月份用新规则的条线
4. 同一规则内日期性质归属互斥：设置到本条线时自动从其他条线移除
5. 2026 年月份仍走旧单线规则（legacy_single）
"""
import os
import sys
import tempfile
import unittest
from datetime import date

_TMP_DIR = tempfile.mkdtemp(prefix='shift_rule_test_')
_DB_FILE = os.path.join(_TMP_DIR, 'test.db')
os.environ['DATABASE_URL'] = 'sqlite:///' + _DB_FILE.replace('\\', '/')
os.environ['INIT_ADMIN_PASSWORD'] = 'test123456'

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import text  # noqa: E402
from app.core.database import Base, engine, SessionLocal  # noqa: E402
from app.core.migrations import run_migrations  # noqa: E402
from app.models.day_info import DayInfo  # noqa: E402
from app.models.employee import Employee  # noqa: E402
from app.models.group import ShiftGroup  # noqa: E402
from app.models.schedule import Schedule  # noqa: E402
from app.models.track import ScheduleRule, Track, TrackGroup  # noqa: E402
from app.services.schedule_service import (  # noqa: E402
    generate_schedule_v2,
    compute_track_cursors,
    compute_statistics,
)
from app.api import schedule as schedule_api  # noqa: E402
from app.api import tracks as tracks_api  # noqa: E402
from app.api import stats as stats_api  # noqa: E402
from app.api import me as me_api  # noqa: E402
from app.core.deps import CurrentUser, ROLE_ADMIN, ROLE_EMPLOYEE  # noqa: E402


class RuleVersionTestCase(unittest.TestCase):
    def setUp(self):
        engine.dispose()
        for suffix in ('', '-wal', '-shm'):
            p = _DB_FILE + suffix
            if os.path.exists(p):
                os.remove(p)
        self.db = SessionLocal()
        run_migrations(self.db)

    def tearDown(self):
        self.db.close()

    # ---- 辅助 ----
    def _make_group_with_member(self, name, order):
        g = ShiftGroup(name=name, order_id=order)
        self.db.add(g)
        self.db.flush()
        self.db.add(Employee(name=f'{name}员', group_id=g.id, order_id=1, state=1))
        self.db.flush()
        return g

    def _fill_day_info(self, year, month, special=None):
        """按星期填充 day_info（默认 weekend/workday），special={day: day_type} 覆盖"""
        import calendar
        special = special or {}
        for d in range(1, calendar.monthrange(year, month)[1] + 1):
            dt = special.get(d)
            if dt is None:
                dt = 'weekend' if date(year, month, d).weekday() >= 5 else 'workday'
            self.db.add(DayInfo(date=date(year, month, d), day_type=dt))
        self.db.flush()

    def _get_rule(self, code):
        return self.db.query(ScheduleRule).filter_by(code=code).first()

    def _make_admin(self, password='test123456'):
        from app.models.admin import Admin
        from app.core.security import hash_password
        admin = Admin(
            username='admin',
            hashed_password=hash_password(password),
            token_version=1,
        )
        self.db.add(admin)
        self.db.flush()
        return admin

    # ---- 测试 ----
    def test_fresh_migration_seeds_rule_versions_and_tracks(self):
        """初始化后应有两套规则：v1 旧单线 + v2 条线规则，v2 两条线绑定默认日期性质"""
        rules = schedule_api._all_rules(self.db)
        codes = [r.code for r in rules]
        self.assertIn('v1', codes)
        self.assertIn('v2', codes)

        v1 = self._get_rule('v1')
        v2 = self._get_rule('v2')
        self.assertEqual(v1.kind, 'legacy_single')
        self.assertEqual(v2.kind, 'track_based')
        self.assertEqual(v2.effective_from, '2027-01')

        tracks = self.db.query(Track).filter_by(rule_id=v2.id).all()
        self.assertEqual(len(tracks), 2)
        day_types = {t.code: t.day_types for t in tracks}
        self.assertEqual(set(day_types['weekend']), {'weekend', 'holiday'})
        self.assertEqual(set(day_types['workday']), {'workday', 'vacation'})

    def test_old_db_upgrade_migrates_rule_config_and_tracks(self):
        """旧库（rule_config.v2_start + 无 rule_id/day_types 的 track 表）启动迁移"""
        # 把当前新库退化成旧结构
        self.db.execute(text('DROP TABLE schedule_rule'))
        self.db.execute(text('DROP TABLE track'))
        self.db.execute(text(
            'CREATE TABLE track ('
            ' id INTEGER PRIMARY KEY AUTOINCREMENT,'
            ' code VARCHAR(20) UNIQUE, name VARCHAR(30),'
            ' created_at DATETIME DEFAULT CURRENT_TIMESTAMP)'
        ))
        self.db.execute(text(
            'CREATE TABLE rule_config ('
            ' key VARCHAR(50) PRIMARY KEY, value VARCHAR(50),'
            ' updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)'
        ))
        self.db.execute(text(
            "INSERT INTO track (code, name) VALUES ('weekend', '周末/节假日线')"
        ))
        self.db.execute(text(
            "INSERT INTO track (code, name) VALUES ('workday', '工作日线')"
        ))
        self.db.execute(text(
            "INSERT INTO rule_config (key, value) VALUES ('v2_start', '2027-01')"
        ))
        # 插一条未回填 rule_version 的旧排班（已锁、非空 JSON）
        self.db.execute(text(
            'INSERT INTO schedule '
            '(year, month, schedule_json, locked, version, rule_version) '
            "VALUES (2026, 9, '[{\"date\":\"2026-09-01\"}]', 1, 1, NULL)"
        ))
        # 清掉模型 seed 出来的规则（重建表已清空，防止残留）
        self.db.commit()

        run_migrations(self.db)
        self.db.expire_all()

        rules = schedule_api._all_rules(self.db)
        codes = {r.code for r in rules}
        self.assertEqual(codes, {'v1', 'v2'})
        v2 = self._get_rule('v2')
        self.assertEqual(v2.effective_from, '2027-01')

        tracks = self.db.query(Track).filter_by(rule_id=v2.id).all()
        self.assertEqual(len(tracks), 2)
        for t in tracks:
            self.assertIsNotNone(t.day_types)
            if t.code == 'weekend':
                self.assertEqual(set(t.day_types), {'weekend', 'holiday'})
            if t.code == 'workday':
                self.assertEqual(set(t.day_types), {'workday', 'vacation'})

        rec = self.db.query(Schedule).filter_by(year=2026, month=9).first()
        self.assertEqual(rec.rule_version, 'v1')
        self.assertTrue(rec.locked)  # 数据非空的旧记录不应被解封

        # rule_config 表迁移后应被清理，幂等重跑不报错
        exists = self.db.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='rule_config'"
        )).first()
        self.assertIsNone(exists)
        run_migrations(self.db)  # 再跑一次不报错、规则不重复

    def test_day_type_binding_is_data_driven(self):
        """把『法定节假日』从周末线改绑到工作日线后，生成结果应随配置变化"""
        v2 = self._get_rule('v2')
        tracks = self.db.query(Track).filter_by(rule_id=v2.id).all()
        weekend_t = next(t for t in tracks if t.code == 'weekend')
        workday_t = next(t for t in tracks if t.code == 'workday')
        # 通过 API 修改：法定节假日归工作日线（自动从周末线移除）
        tracks_api.update_track(
            workday_t.id,
            {'day_types': ['workday', 'vacation', 'holiday']},
            None,
            self.db,
        )
        self.db.refresh(weekend_t)
        self.db.refresh(workday_t)
        # 真源是规则级覆盖计划：法定节假日已从周末线移到工作日线（全时段）
        data = tracks_api._serialize_rule(self.db, v2)
        by_id = {t['id']: t for t in data['tracks']}
        self.assertEqual(set(by_id[weekend_t.id]['coverages']), {'weekend'})
        self.assertEqual(set(by_id[workday_t.id]['coverages']), {'workday', 'vacation', 'holiday'})
        self.assertEqual(data['coverage_plan']['holiday']['day'], workday_t.id)
        self.assertEqual(data['coverage_plan']['holiday']['night'], workday_t.id)
        self.assertEqual(data['coverage_plan']['weekend']['day'], weekend_t.id)

        g1 = self._make_group_with_member('甲组', 1)
        g2 = self._make_group_with_member('乙组', 2)
        g3 = self._make_group_with_member('丙组', 3)
        tracks_api.set_track_groups(weekend_t.id, {'group_ids': [g1.id]}, None, self.db)
        tracks_api.set_track_groups(workday_t.id, {'group_ids': [g2.id, g3.id]}, None, self.db)
        self._fill_day_info(2027, 1, {1: 'holiday'})
        self.db.commit()

        days = [date(2027, 1, d) for d in range(1, 32)]
        result = generate_schedule_v2(
            self.db, v2.id, 2027, 1,
            {weekend_t.id: g1.id, workday_t.id: g2.id}, days,
        )
        by_date = {x['date']: x for x in result}
        # 1 月 1 日（元旦）改绑后应走工作日线
        self.assertEqual(by_date['2027-01-01']['track_id'], workday_t.id)
        # 1 月 2 日（周六）仍走周末线
        self.assertEqual(by_date['2027-01-02']['track_id'], weekend_t.id)
        self.assertEqual(by_date['2027-01-02']['group_id'], g1.id)
        # 1 月 4 日（周一）走工作日线
        self.assertEqual(by_date['2027-01-04']['track_id'], workday_t.id)

    def test_new_rule_version_applies_by_effective_month(self):
        """2028-01 起新增三条线规则，生成 2028 月份时使用新规则；之前月份仍旧规则"""
        v2 = self._get_rule('v2')
        self.assertEqual(schedule_api._applicable_rule(self.db, 2027, 12).code, 'v2')
        self.assertEqual(schedule_api._applicable_rule(self.db, 2026, 11).code, 'v1')

        new_rule = tracks_api.create_rule(
            {'name': '三条线规则', 'effective_from': '2028-01'}, None, self.db
        )
        # 返回结构可能含 id；用 code 再查
        r3 = self.db.query(ScheduleRule).filter_by(code=new_rule['code']).first()
        self.assertIsNotNone(r3)
        self.assertEqual(r3.effective_from, '2028-01')
        self.assertEqual(r3.kind, 'track_based')

        t_weekend = self._create_track(r3.id, '周末线', ['weekend'])
        t_holiday = self._create_track(r3.id, '法定节假日线', ['holiday'])
        t_workday = self._create_track(r3.id, '工作日线', ['workday', 'vacation'])

        g1 = self._make_group_with_member('甲组', 1)
        g2 = self._make_group_with_member('乙组', 2)
        g3 = self._make_group_with_member('丙组', 3)
        tracks_api.set_track_groups(t_weekend.id, {'group_ids': [g1.id]}, None, self.db)
        tracks_api.set_track_groups(t_holiday.id, {'group_ids': [g2.id]}, None, self.db)
        tracks_api.set_track_groups(t_workday.id, {'group_ids': [g3.id]}, None, self.db)
        self._fill_day_info(2028, 1, {1: 'holiday'})
        self.db.commit()

        self.assertEqual(schedule_api._applicable_rule(self.db, 2028, 1).code, r3.code)

        days = [date(2028, 1, d) for d in range(1, 32)]
        result = generate_schedule_v2(
            self.db, r3.id, 2028, 1,
            {t_weekend.id: g1.id, t_holiday.id: g2.id, t_workday.id: g3.id},
            days,
        )
        by_date = {x['date']: x for x in result}
        self.assertEqual(by_date['2028-01-01']['track_id'], t_holiday.id)  # 元旦专线
        self.assertEqual(by_date['2028-01-01']['group_id'], g2.id)
        self.assertEqual(by_date['2028-01-02']['track_id'], t_weekend.id)
        self.assertEqual(by_date['2028-01-03']['track_id'], t_workday.id)

    def _create_track(self, rule_id, name, day_types):
        data = tracks_api.create_track(rule_id, {'name': name, 'day_types': day_types}, None, self.db)
        return self.db.query(Track).filter_by(id=data['id']).first()

    # ---- 票01：规则版本显式保存与锁定 ----
    def test_rule_config_atomic_save(self):
        """编辑配置一次性原子保存：名称/生效月/条线增删改名/日期性质/组序列"""
        v2 = self._get_rule('v2')
        tracks = self.db.query(Track).filter_by(rule_id=v2.id).order_by(Track.id.asc()).all()
        weekend_t, workday_t = tracks[0], tracks[1]
        g1 = self._make_group_with_member('甲组', 1)
        g2 = self._make_group_with_member('乙组', 2)
        g3 = self._make_group_with_member('丙组', 3)
        self.db.commit()

        payload = {
            'name': '新版双条线',
            'effective_from': '2027-02',
            'tracks': [
                {
                    'id': weekend_t.id, 'name': '周末线（改）',
                    'day_types': ['weekend', 'holiday'],
                    'group_ids': [g2.id, g1.id],
                },
                {
                    'id': workday_t.id, 'name': '工作日线',
                    'day_types': ['workday', 'vacation'],
                    'group_ids': [g3.id],
                },
                {
                    'id': None, 'name': '备用线',
                    'day_types': [],
                    'group_ids': [g1.id],
                },
            ],
        }
        data = tracks_api.save_rule_config(v2.id, payload, None, self.db)
        self.assertEqual(data['name'], '新版双条线')
        self.assertEqual(data['effective_from'], '2027-02')
        self.assertEqual(len(data['tracks']), 3)

        self.db.expire_all()
        rule = self.db.get(ScheduleRule, v2.id)
        self.assertEqual(rule.name, '新版双条线')
        self.assertEqual(rule.effective_from, '2027-02')
        rows = self.db.query(Track).filter_by(rule_id=rule.id).order_by(Track.id.asc()).all()
        self.assertEqual(len(rows), 3)
        by_id = {t.id: t for t in rows}
        self.assertEqual(by_id[weekend_t.id].name, '周末线（改）')
        backup = next(t for t in rows if t.name == '备用线')
        # 唯一归属源：coverage_plan（备用线未参与任何格）
        self.assertEqual(rule.coverage_plan['weekend']['day'], weekend_t.id)
        self.assertEqual(rule.coverage_plan['holiday']['night'], weekend_t.id)
        self.assertEqual(rule.coverage_plan['workday']['day'], workday_t.id)
        self.assertEqual(rule.coverage_plan['vacation']['night'], workday_t.id)
        for cells in rule.coverage_plan.values():
            self.assertNotIn(backup.id, cells.values())
            self.assertNotIn("off", cells.values())
        by_name = {t['name']: t for t in data['tracks']}
        self.assertEqual(set(by_name['周末线（改）']['coverages']), {'weekend', 'holiday'})
        self.assertEqual(set(by_name['工作日线']['coverages']), {'workday', 'vacation'})
        self.assertEqual(by_name['备用线']['coverages'], {})
        tg = self.db.query(TrackGroup).filter_by(track_id=weekend_t.id).order_by(TrackGroup.order_id.asc()).all()
        self.assertEqual([x.group_id for x in tg], [g2.id, g1.id])
        self.assertEqual([x.order_id for x in tg], [1, 2])
        self.assertIsNotNone(backup.id)

    def test_rule_config_invalid_save_has_no_partial_writes(self):
        """任一校验失败时不得出现部分写入（名称、条线、组序列均保持原样）"""
        v2 = self._get_rule('v2')
        tracks = self.db.query(Track).filter_by(rule_id=v2.id).order_by(Track.id.asc()).all()
        weekend_t, workday_t = tracks[0], tracks[1]
        g1 = self._make_group_with_member('甲组', 1)
        self.db.commit()
        before = tracks_api._serialize_rule(self.db, v2)

        # 1) 未知日期性质（名称等字段已改为不同值，验证不会部分写入）
        bad = {
            'name': '不应生效的名称',
            'effective_from': '2027-03',
            'tracks': [
                {'id': weekend_t.id, 'name': '周末线改名', 'day_types': ['weekend', 'not_a_type'], 'group_ids': [g1.id]},
            ],
        }
        with self.assertRaises(HTTPException):
            tracks_api.save_rule_config(v2.id, bad, None, self.db)
        self.db.rollback()
        self.db.expire_all()
        after = tracks_api._serialize_rule(self.db, self._get_rule('v2'))
        self.assertEqual(before, after)

        # 2) 同一日期性质重复归属两条线
        dup = {
            'name': '不应生效的名称',
            'tracks': [
                {'id': weekend_t.id, 'name': '周末线', 'day_types': ['weekend'], 'group_ids': []},
                {'id': workday_t.id, 'name': '工作日线', 'day_types': ['weekend'], 'group_ids': []},
            ],
        }
        with self.assertRaises(HTTPException) as ctx:
            tracks_api.save_rule_config(v2.id, dup, None, self.db)
        self.assertIn('周末', str(ctx.exception.detail))
        self.db.rollback()
        self.assertEqual(tracks_api._serialize_rule(self.db, self._get_rule('v2')), before)

        # 3) 组不存在
        bad_group = {
            'name': '不应生效的名称',
            'tracks': [
                {'id': weekend_t.id, 'name': '周末线', 'day_types': ['weekend'], 'group_ids': [999999]},
            ],
        }
        with self.assertRaises(HTTPException):
            tracks_api.save_rule_config(v2.id, bad_group, None, self.db)
        self.db.rollback()
        self.assertEqual(tracks_api._serialize_rule(self.db, self._get_rule('v2')), before)

        # 4) 生效月冲突（v1 的 2024-09）
        dup_month = {
            'name': '不应生效的名称',
            'effective_from': self._get_rule('v1').effective_from,
            'tracks': [],
        }
        with self.assertRaises(HTTPException):
            tracks_api.save_rule_config(v2.id, dup_month, None, self.db)
        self.db.rollback()
        self.assertEqual(tracks_api._serialize_rule(self.db, self._get_rule('v2')), before)

    def test_create_rule_with_tracks_is_atomic(self):
        """新增规则版本可携带完整条线配置原子创建；失败时不残留空规则"""
        g1 = self._make_group_with_member('甲组', 1)
        self.db.commit()
        before_count = self.db.query(ScheduleRule).count()

        with self.assertRaises(HTTPException):
            tracks_api.create_rule({
                'name': '坏规则', 'effective_from': '2028-05',
                'tracks': [{'name': '线A', 'day_types': ['unknown'], 'group_ids': []}],
            }, None, self.db)
        self.db.rollback()
        self.assertEqual(self.db.query(ScheduleRule).count(), before_count)
        self.assertIsNone(self.db.query(ScheduleRule).filter_by(effective_from='2028-05').first())

        created = tracks_api.create_rule({
            'name': '完整规则', 'effective_from': '2028-05',
            'tracks': [
                {'name': '线A', 'day_types': ['weekend', 'holiday'], 'group_ids': [g1.id]},
                {'name': '线B', 'day_types': ['workday', 'vacation'], 'group_ids': []},
            ],
        }, None, self.db)
        self.assertEqual(created['name'], '完整规则')
        self.assertEqual(len(created['tracks']), 2)
        self.assertEqual(created['tracks'][0]['groups'][0]['group_id'], g1.id)

    def test_rule_lock_guards_all_mutations_and_unlock_restores_editing(self):
        """锁定后一切修改/删除入口被后端拒绝且数据不变；解锁后可重新编辑"""
        v2 = self._get_rule('v2')
        track = self.db.query(Track).filter_by(rule_id=v2.id).first()
        g1 = self._make_group_with_member('甲组', 1)
        self.db.commit()

        locked = tracks_api.lock_rule(v2.id, None, self.db)
        self.assertTrue(locked['locked'])
        self.assertTrue(self._get_rule('v2').locked)
        before = tracks_api._serialize_rule(self.db, self._get_rule('v2'))

        attempts = [
            lambda: tracks_api.update_rule(v2.id, {'name': '改名'}, None, self.db),
            lambda: tracks_api.save_rule_config(v2.id, {'name': '改名', 'tracks': []}, None, self.db),
            lambda: tracks_api.create_track(v2.id, {'name': '新线', 'day_types': []}, None, self.db),
            lambda: tracks_api.update_track(track.id, {'name': '改名', 'day_types': ['workday']}, None, self.db),
            lambda: tracks_api.delete_track(track.id, None, self.db),
            lambda: tracks_api.set_track_groups(track.id, {'group_ids': [g1.id]}, None, self.db),
            lambda: tracks_api.delete_rule(v2.id, None, self.db),
        ]
        for fn in attempts:
            with self.assertRaises(HTTPException):
                fn()
            self.db.rollback()
        self.db.expire_all()
        self.assertEqual(tracks_api._serialize_rule(self.db, self._get_rule('v2')), before)

        # 解锁后可重新编辑
        unlocked = tracks_api.unlock_rule(v2.id, None, self.db)
        self.assertFalse(unlocked['locked'])
        updated = tracks_api.update_rule(v2.id, {'name': '解锁后改名'}, None, self.db)
        self.assertEqual(updated['name'], '解锁后改名')

    def test_legacy_rule_is_read_only_and_cannot_lock(self):
        """旧单线规则保持历史存档只读：不可锁定/解锁/修改/删除"""
        v1 = self._get_rule('v1')
        with self.assertRaises(HTTPException):
            tracks_api.lock_rule(v1.id, None, self.db)
        with self.assertRaises(HTTPException):
            tracks_api.unlock_rule(v1.id, None, self.db)
        with self.assertRaises(HTTPException):
            tracks_api.update_rule(v1.id, {'name': 'x'}, None, self.db)
        with self.assertRaises(HTTPException):
            tracks_api.save_rule_config(v1.id, {'name': 'x', 'tracks': []}, None, self.db)
        with self.assertRaises(HTTPException):
            tracks_api.delete_rule(v1.id, None, self.db)
        with self.assertRaises(HTTPException):
            tracks_api.create_track(v1.id, {'name': 'x', 'day_types': []}, None, self.db)
        self.db.rollback()
        self.assertEqual(self._get_rule('v1').name, '单线轮转')
        self.assertFalse(bool(self._get_rule('v1').locked))

    def test_referenced_rule_cannot_be_deleted_even_unlocked(self):
        """已有排班记录引用的规则版本不可删除；锁定状态下同样不可删"""
        r = self.db.query(ScheduleRule).filter_by(code='v2').first()
        self.db.add(Schedule(year=2027, month=1, schedule_json=[], rule_version=r.code, version=1))
        self.db.commit()
        with self.assertRaises(HTTPException):
            tracks_api.delete_rule(r.id, None, self.db)
        self.db.rollback()
        self.assertIsNotNone(self.db.get(ScheduleRule, r.id))

        r2 = self.db.query(ScheduleRule).filter_by(code='v2').first()
        r2.locked = True
        self.db.commit()
        with self.assertRaises(HTTPException):
            tracks_api.delete_rule(r2.id, None, self.db)
        self.db.rollback()
        self.assertIsNotNone(self.db.get(ScheduleRule, r2.id))

    def test_sealed_schedule_requires_step_up_and_stays_sealed(self):
        """已封印排班：无二次验证拒绝；密码+确认短句后可临时改一次，仍保持封印"""
        from app.models.audit_log import AuditLog
        from app.models.step_up import StepUpToken
        from app.schemas.schedule import ScheduleSave, ScheduleItemIn
        from app.api import auth as auth_api

        admin = self._make_admin()
        sealed = Schedule(
            year=2024, month=9,
            schedule_json=[{
                'date': '2024-09-01', 'day_type': 'weekend', 'group_id': 1,
                'group_name': '甲组', 'employees': [{'id': 1, 'name': '张三'}],
            }],
            locked=True, rule_version='v1', version=3,
        )
        self.db.add(sealed)
        self.db.commit()

        def _payload(version, group_id=1, group_name='甲组', token=None):
            return ScheduleSave(
                year=2024, month=9, expected_version=version, step_up_token=token,
                schedule=[ScheduleItemIn(
                    date=date(2024, 9, 1), day_type='weekend', group_id=group_id,
                    group_name=group_name,
                    employees=[{'id': group_id, 'name': '张三' if group_id == 1 else '李四'}],
                )],
            )

        # 1) 未完成二次验证：拒绝修改
        with self.assertRaises(HTTPException) as ctx:
            schedule_api.save_schedule(_payload(3), admin, self.db)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn('二次验证', str(ctx.exception.detail))

        # 2) 只有已封印月份/旧规则可申请二次验证挑战
        with self.assertRaises(HTTPException) as ctx2:
            auth_api.step_up_challenge({'scope': 'schedule:2024-08'}, admin, self.db)
        self.assertEqual(ctx2.exception.status_code, 404)
        v2 = self._get_rule('v2')
        with self.assertRaises(HTTPException) as ctx3:
            auth_api.step_up_challenge({'scope': f'rule:{v2.id}'}, admin, self.db)
        self.assertEqual(ctx3.exception.status_code, 400)

        challenge = auth_api.step_up_challenge(
            {'scope': 'schedule:2024-09'}, admin, self.db
        )
        self.assertEqual(challenge['phrase'], '确认修改 2024年09月 已封印排班')

        # 3) 密码错误或短句不一致：拒绝签发
        with self.assertRaises(HTTPException):
            auth_api.step_up_verify({
                'scope': 'schedule:2024-09', 'password': 'wrong-password',
                'phrase': challenge['phrase'],
            }, admin, self.db)
        self.db.rollback()
        with self.assertRaises(HTTPException):
            auth_api.step_up_verify({
                'scope': 'schedule:2024-09', 'password': 'test123456',
                'phrase': '确认修改 2024年09月',
            }, admin, self.db)
        self.db.rollback()

        issued = auth_api.step_up_verify({
            'scope': 'schedule:2024-09', 'password': 'test123456',
            'phrase': challenge['phrase'], 'reason': '补录 9 月值班人员',
        }, admin, self.db)
        token = issued['token']
        self.assertEqual(issued['scope'], 'schedule:2024-09')
        self.assertEqual(issued['expires_in'], 300)

        # 4) 凭证绑定范围：用于其他封印月份被拒绝，且不被误消耗
        other = Schedule(year=2024, month=8, locked=True, rule_version='v1',
                         schedule_json=[], version=1)
        self.db.add(other)
        self.db.commit()
        with self.assertRaises(HTTPException) as ctx4:
            schedule_api.save_schedule(
                ScheduleSave(year=2024, month=8, expected_version=1, step_up_token=token,
                             schedule=[]),
                admin, self.db,
            )
        self.assertIn('无效', str(ctx4.exception.detail))
        self.db.rollback()

        # 5) 有效凭证：修改成功，版本递增，记录仍为锁定/封印
        out = schedule_api.save_schedule(
            _payload(3, group_id=2, group_name='乙组', token=token), admin, self.db
        )
        self.assertEqual(out.version, 4)
        self.assertTrue(out.locked)
        self.assertEqual(out.schedule_json[0]['group_name'], '乙组')
        self.db.expire_all()
        rec = self.db.query(Schedule).filter_by(year=2024, month=9).first()
        self.assertTrue(rec.locked)
        self.assertTrue(schedule_api._is_sealed(self.db, rec))
        tok_row = self.db.query(StepUpToken).first()
        self.assertIsNotNone(tok_row.used_at)

        # 6) 一次性：同一凭证再次使用被拒绝，数据不变
        with self.assertRaises(HTTPException) as ctx5:
            schedule_api.save_schedule(
                _payload(4, group_id=1, group_name='甲组', token=token), admin, self.db
            )
        self.assertIn('已使用', str(ctx5.exception.detail))
        self.db.rollback()
        rec = self.db.query(Schedule).filter_by(year=2024, month=9).first()
        self.assertEqual(rec.schedule_json[0]['group_name'], '乙组')

        # 7) 审计记录包含二次验证与原因
        audit = (
            self.db.query(AuditLog)
            .filter(AuditLog.target_id == '2024-09', AuditLog.action == 'update')
            .order_by(AuditLog.id.desc())
            .first()
        )
        self.assertIn('二次验证', audit.detail)
        self.assertIn('补录 9 月值班人员', audit.detail)

    def test_legacy_rule_update_requires_step_up_once(self):
        """旧单线规则默认只读；二次验证后仅可临时改一次，改后仍只读且凭证失效"""
        from app.models.audit_log import AuditLog
        from app.api import auth as auth_api

        admin = self._make_admin()
        v1 = self._get_rule('v1')
        v2 = self._get_rule('v2')

        with self.assertRaises(HTTPException) as ctx:
            tracks_api.update_rule(v1.id, {'name': '旧线改名'}, admin, self.db)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn('二次验证', str(ctx.exception.detail))

        challenge = auth_api.step_up_challenge({'scope': f'rule:{v1.id}'}, admin, self.db)
        self.assertEqual(challenge['phrase'], '确认修改旧规则 单线轮转')
        issued = auth_api.step_up_verify({
            'scope': f'rule:{v1.id}', 'password': 'test123456',
            'phrase': challenge['phrase'], 'reason': '历史名称勘误',
        }, admin, self.db)
        token = issued['token']

        # 范围不匹配：旧规则凭证不能用于新规则
        from app.services.step_up import verify_step_up_token, rule_scope
        with self.assertRaises(HTTPException) as scope_ctx:
            verify_step_up_token(self.db, token, admin.id, rule_scope(v2.id))
        self.assertEqual(scope_ctx.exception.status_code, 403)

        updated = tracks_api.update_rule(
            v1.id, {'name': '单线轮转（修订）', 'step_up_token': token}, admin, self.db
        )
        self.assertEqual(updated['name'], '单线轮转（修订）')
        self.assertEqual(updated['kind'], 'legacy_single')
        self.assertFalse(updated['locked'])

        # 修改后仍保持只读：锁定/解锁/删配置/删除均拒绝
        attempts = [
            lambda: tracks_api.lock_rule(v1.id, admin, self.db),
            lambda: tracks_api.unlock_rule(v1.id, admin, self.db),
            lambda: tracks_api.save_rule_config(v1.id, {'name': 'x', 'tracks': []}, admin, self.db),
            lambda: tracks_api.delete_rule(v1.id, admin, self.db),
        ]
        for fn in attempts:
            with self.assertRaises(HTTPException):
                fn()
            self.db.rollback()

        # 二次验证凭证只能使用一次
        with self.assertRaises(HTTPException) as ctx2:
            tracks_api.update_rule(
                v1.id, {'name': '再次改名', 'step_up_token': token}, admin, self.db
            )
        self.assertIn('已使用', str(ctx2.exception.detail))
        self.db.rollback()
        self.db.expire_all()
        self.assertEqual(self._get_rule('v1').name, '单线轮转（修订）')

        audit = (
            self.db.query(AuditLog)
            .filter(AuditLog.target_id == v1.code, AuditLog.action == 'update')
            .order_by(AuditLog.id.desc())
            .first()
        )
        self.assertIn('二次验证', audit.detail)
        self.assertIn('历史名称勘误', audit.detail)

    # ---- 票04：无数据月份边界 ----
    def test_month_bounds_from_schedule_and_fallback(self):
        """最早月份：优先已保存排班，无排班回退最早日期配置，随数据增减自动变化"""
        from app.services.schedule_service import get_earliest_data_month

        self.assertIsNone(get_earliest_data_month(self.db))
        self.assertEqual(schedule_api.month_bounds(self.db), {'earliest_month': None})

        self.db.add_all([
            DayInfo(date=date(2024, 7, 1), day_type='workday'),
            DayInfo(date=date(2024, 8, 1), day_type='workday'),
        ])
        self.db.commit()
        self.assertEqual(get_earliest_data_month(self.db), '2024-07')
        self.assertEqual(
            schedule_api.month_bounds(self.db), {'earliest_month': '2024-07'}
        )

        self.db.add(Schedule(year=2024, month=9, schedule_json=[], rule_version='v1', version=1))
        self.db.commit()
        self.assertEqual(get_earliest_data_month(self.db), '2024-09')

        # 新增更早的已保存排班月份 → 边界自动前移
        self.db.add(Schedule(year=2024, month=8, schedule_json=[], rule_version='v1', version=1))
        self.db.commit()
        self.assertEqual(get_earliest_data_month(self.db), '2024-08')

        # 删除最早月份 → 边界自动后移到新的最早已保存月份
        self.db.query(Schedule).filter_by(year=2024, month=8).delete()
        self.db.commit()
        self.assertEqual(get_earliest_data_month(self.db), '2024-09')

        # 无任何已保存排班 → 回退到最早日期配置月份
        self.db.query(Schedule).delete()
        self.db.commit()
        self.assertEqual(get_earliest_data_month(self.db), '2024-07')

    def test_rule_display_effective_from_matches_data_boundary(self):
        """规则页展示的生效初始时间不早于真实数据边界，旧规则随边界变化"""
        v1 = self._get_rule('v1')
        self.db.add(Schedule(year=2024, month=9, schedule_json=[], rule_version='v1', version=1))
        self.db.commit()
        s_v1 = tracks_api._serialize_rule(self.db, v1)
        self.assertEqual(s_v1['effective_from'], '2024-07')
        self.assertEqual(s_v1['display_effective_from'], '2024-09')

        # 新增更早月份后，旧规则展示跟着边界前移
        self.db.add(Schedule(year=2024, month=8, schedule_json=[], rule_version='v1', version=1))
        self.db.commit()
        self.assertEqual(
            tracks_api._serialize_rule(self.db, self._get_rule('v1'))['display_effective_from'],
            '2024-08',
        )

        # 生效月早于边界的条线规则：展示也不得早于边界，但原配置保留
        created = tracks_api.create_rule(
            {'name': '早期规则', 'effective_from': '2024-05'}, None, self.db
        )
        self.assertEqual(created['effective_from'], '2024-05')
        self.assertEqual(created['display_effective_from'], '2024-08')

    def test_schedule_endpoints_reject_month_before_boundary(self):
        """早于最早数据边界的月份无法通过接口进入查看或生成"""
        from app.schemas.schedule import ScheduleGenerate

        self.db.add(Schedule(year=2024, month=9, schedule_json=[], rule_version='v1', version=1))
        self.db.add_all([
            DayInfo(date=date(2024, 8, d), day_type='workday')
            for d in range(1, 32)
        ])
        self.db.commit()
        self.assertEqual(schedule_api.month_bounds(self.db)['earliest_month'], '2024-09')

        with self.assertRaises(HTTPException) as ctx:
            schedule_api.auto_preview(2024, 8, self.db)
        self.assertIn('2024-09', str(ctx.exception.detail))
        with self.assertRaises(HTTPException):
            schedule_api.get_schedule(2024, 8, self.db)
        with self.assertRaises(HTTPException):
            schedule_api.generate(
                ScheduleGenerate(
                    year=2024, month=8, start_group_id=1,
                    start_date=date(2024, 8, 1), days=[date(2024, 8, 1)],
                ),
                self.db,
            )
        # 边界月份本身可正常读取
        rec = schedule_api.get_schedule(2024, 9, self.db)
        self.assertEqual((rec.year, rec.month), (2024, 9))

    # ---- 票02：日间/夜间班次时段主链路 ----
    def test_default_slots_and_slot_config_roundtrip(self):
        """新建条线规则默认日间/夜间两个时段；可改名/增删且保存后再次打开一致"""
        v2 = self._get_rule('v2')
        self.assertEqual(
            tracks_api._serialize_rule(self.db, v2)['slots'],
            [{'code': 'day', 'name': '日间'}, {'code': 'night', 'name': '夜间'}],
        )
        created = tracks_api.create_rule(
            {'name': '时段测试规则', 'effective_from': '2028-01'}, None, self.db
        )
        self.assertEqual(
            created['slots'],
            [{'code': 'day', 'name': '日间'}, {'code': 'night', 'name': '夜间'}],
        )
        r = self.db.query(ScheduleRule).filter_by(code=created['code']).first()
        new_slots = [
            {'code': 'day', 'name': '白班'},
            {'code': 'night', 'name': '夜班'},
            {'code': 'mid', 'name': '中班'},
        ]
        all_codes = ['day', 'night', 'mid']
        data = tracks_api.save_rule_config(r.id, {
            'name': '时段测试规则',
            'effective_from': '2028-01',
            'slots': new_slots,
            'tracks': [
                {'id': None, 'name': '周末线',
                 'coverages': {'weekend': all_codes, 'holiday': all_codes},
                 'group_ids': []},
                {'id': None, 'name': '工作日线',
                 'coverages': {'workday': all_codes, 'vacation': all_codes},
                 'group_ids': []},
            ],
        }, None, self.db)
        self.assertEqual(data['slots'], new_slots)
        re_read = tracks_api._serialize_rule(
            self.db, self.db.query(ScheduleRule).filter_by(id=r.id).first()
        )
        self.assertEqual(re_read['slots'], new_slots)
        self.assertEqual(set(re_read['tracks'][0]['coverages']['weekend']), set(all_codes))

        # 至少保留一个时段
        with self.assertRaises(HTTPException) as ctx:
            tracks_api.save_rule_config(r.id, {
                'name': '时段测试规则', 'effective_from': '2028-01',
                'slots': [], 'tracks': [],
            }, None, self.db)
        self.db.rollback()
        self.assertIn('时段', str(ctx.exception.detail))

        # 删除时段后，覆盖矩阵只能引用剩余时段
        data2 = tracks_api.save_rule_config(r.id, {
            'name': '时段测试规则', 'effective_from': '2028-01',
            'slots': [{'code': 'day', 'name': '白班'}],
            'tracks': [
                {'id': None, 'name': '周末线',
                 'coverages': {'weekend': ['day'], 'holiday': ['day']},
                 'group_ids': []},
                {'id': None, 'name': '工作日线',
                 'coverages': {'workday': ['day'], 'vacation': ['day']},
                 'group_ids': []},
            ],
        }, None, self.db)
        self.assertEqual(data2['slots'], [{'code': 'day', 'name': '白班'}])

    def test_partial_coverage_and_off_are_allowed_with_warnings(self):
        """覆盖网格可留空、可标记无需值班：未安排只提醒不阻止；重复归属仍拒绝"""
        created = tracks_api.create_rule(
            {'name': '覆盖计划规则', 'effective_from': '2028-02'}, None, self.db
        )
        r = self.db.query(ScheduleRule).filter_by(code=created['code']).first()
        data = tracks_api.save_rule_config(r.id, {
            'name': '覆盖计划规则', 'effective_from': '2028-02',
            'tracks': [
                {'id': None, 'client_key': 'wk', 'name': '周末线', 'group_ids': []},
                {'id': None, 'client_key': 'rest', 'name': '备用线', 'group_ids': []},
            ],
            'coverage_plan': {
                # 周末日间归周末线，周末夜间显式「无需值班」
                'weekend': {'day': 'new:wk', 'night': 'off'},
                # 工作日日间留空
                'workday': {'day': ''},
            },
        }, None, self.db)
        wk = next(t for t in data['tracks'] if t['name'] == '周末线')
        rest = next(t for t in data['tracks'] if t['name'] == '备用线')
        # 落库计划：真实条线 ID + "off"，未安排键不写入
        self.assertEqual(
            data['coverage_plan'], {'weekend': {'day': wk['id'], 'night': 'off'}}
        )
        self.assertEqual(wk['coverages'], {'weekend': ['day']})
        self.assertEqual(rest['coverages'], {})
        # 提醒只针对未安排：off 不提醒；工作日日/夜与调休补班日/夜共 4 条
        warn_pairs = {(w['day_type'], w['slot_code']) for w in data['coverage_warnings']}
        self.assertEqual(warn_pairs, {
            ('workday', 'day'), ('workday', 'night'),
            ('holiday', 'day'), ('holiday', 'night'),
            ('vacation', 'day'), ('vacation', 'night'),
        })
        self.assertEqual(len(data['coverage_warnings']), 6)
        self.assertTrue(all(w['message'] for w in data['coverage_warnings']))
        self.assertNotIn(('weekend', 'night'), warn_pairs)
        self.db.expire_all()
        rule = self.db.get(ScheduleRule, r.id)
        self.assertEqual(
            rule.coverage_plan, {'weekend': {'day': wk['id'], 'night': 'off'}}
        )

        # 旧格式重复归属仍硬拒绝，且失败后不产生部分写入
        before = tracks_api._serialize_rule(self.db, rule)
        dup = [
            {'id': wk['id'], 'name': '周末线',
             'coverages': {'weekend': ['day', 'night']}, 'group_ids': []},
            {'id': rest['id'], 'name': '备用线',
             'coverages': {'weekend': ['day']}, 'group_ids': []},
        ]
        with self.assertRaises(HTTPException) as ctx:
            tracks_api.save_rule_config(r.id, {
                'name': '不应生效', 'effective_from': '2028-02', 'tracks': dup,
            }, None, self.db)
        self.db.rollback()
        detail = str(ctx.exception.detail)
        self.assertIn('周末', detail)
        self.assertIn('日间', detail)
        self.db.expire_all()
        self.assertEqual(
            before, tracks_api._serialize_rule(self.db, self.db.get(ScheduleRule, r.id))
        )

        # 非法归属（不存在的草稿条线/条线 ID、非法值、未知时段/日期性质）硬拒绝
        bad_plans = [
            {'weekend': {'day': 'new:missing'}},
            {'weekend': {'day': 'track:999999'}},
            {'weekend': {'day': 'boss'}},
            {'weekend': {'mid': 'off'}},
            {'noday': {'day': 'off'}},
        ]
        for bad_plan in bad_plans:
            with self.assertRaises(HTTPException):
                tracks_api.save_rule_config(r.id, {
                    'name': '覆盖计划规则', 'effective_from': '2028-02',
                    'tracks': [{'id': wk['id'], 'name': '周末线', 'group_ids': []}],
                    'coverage_plan': bad_plan,
                }, None, self.db)
            self.db.rollback()
        self.db.expire_all()
        self.assertEqual(
            before, tracks_api._serialize_rule(self.db, self.db.get(ScheduleRule, r.id))
        )

    def test_partial_plan_generation_skips_off_and_unset(self):
        """生成跳过 off/未安排时段；单时段值班项非全天；整月无安排也合法"""
        created = tracks_api.create_rule(
            {'name': '部分覆盖生成', 'effective_from': '2028-03'}, None, self.db
        )
        r = self.db.query(ScheduleRule).filter_by(code=created['code']).first()
        g1 = self._make_group_with_member('周末甲', 1)
        g2 = self._make_group_with_member('周末乙', 2)
        g3 = self._make_group_with_member('工作甲', 3)
        g4 = self._make_group_with_member('工作乙', 4)
        self.db.commit()
        data = tracks_api.save_rule_config(r.id, {
            'name': '部分覆盖生成', 'effective_from': '2028-03',
            'tracks': [
                {'id': None, 'client_key': 'wk', 'name': '周末日间线',
                 'group_ids': [g1.id, g2.id]},
                {'id': None, 'client_key': 'work', 'name': '工作日夜班线',
                 'group_ids': [g3.id, g4.id]},
            ],
            'coverage_plan': {
                # 周末/节假日只排日间，夜间无需值班
                'weekend': {'day': 'new:wk', 'night': 'off'},
                'holiday': {'day': 'new:wk', 'night': 'off'},
                # 普通工作日日间无需值班，夜间归夜班线；调休补班全部未安排
                'workday': {'day': 'off', 'night': 'new:work'},
            },
        }, None, self.db)
        wk_id = next(t['id'] for t in data['tracks'] if t['name'] == '周末日间线')
        work_id = next(t['id'] for t in data['tracks'] if t['name'] == '工作日夜班线')
        warn_pairs = {(w['day_type'], w['slot_code']) for w in data['coverage_warnings']}
        self.assertEqual(warn_pairs, {('vacation', 'day'), ('vacation', 'night')})

        self._fill_day_info(2028, 3, {1: 'holiday'})
        self.db.commit()
        days = [date(2028, 3, d) for d in range(1, 32)]
        result = generate_schedule_v2(
            self.db, r.id, 2028, 3,
            {wk_id: g1.id, work_id: g3.id}, days,
        )
        by_date = {x['date']: x for x in result}
        # 3/1 节假日：只排日间 -> 一条日间项，不属于全天
        self.assertEqual(by_date['2028-03-01']['slot_codes'], ['day'])
        self.assertFalse(by_date['2028-03-01']['all_day'])
        self.assertEqual(by_date['2028-03-01']['track_id'], wk_id)
        self.assertEqual(by_date['2028-03-01']['group_id'], g1.id)
        # 3/2 工作日：日间 off 被跳过，只生成夜间项
        self.assertEqual(len([x for x in result if x['date'] == '2028-03-02']), 1)
        self.assertEqual(by_date['2028-03-02']['slot_codes'], ['night'])
        self.assertEqual(by_date['2028-03-02']['track_id'], work_id)
        self.assertEqual(by_date['2028-03-02']['group_id'], g3.id)
        self.assertFalse(by_date['2028-03-02']['all_day'])
        # 夜班线只在工作日推进：3/2 g3、3/3 g4、3/6 g3（3/4、3/5 周末不推进）
        self.assertEqual(by_date['2028-03-03']['group_id'], g4.id)
        self.assertEqual(by_date['2028-03-06']['group_id'], g3.id)
        # 周末日间线只在周末（含节假日）推进：3/4 g2、3/5 g1
        self.assertEqual(by_date['2028-03-04']['slot_codes'], ['day'])
        self.assertEqual(by_date['2028-03-04']['group_id'], g2.id)
        self.assertEqual(by_date['2028-03-05']['group_id'], g1.id)
        # 每个日期恰好一个值班项（off/未安排不留空项）
        self.assertEqual(len(result), 31)
        self.assertTrue(all(len([x for x in result if x['date'] == f'2028-03-{d:02d}']) == 1 for d in range(1, 32)))

        # 游标只按实际值班日推进：周末线 9 个值班日（g1 结尾），夜班线 22 个（g4 结尾）
        cursors = compute_track_cursors(self.db, r.id, result)
        self.assertEqual(cursors[str(wk_id)], g1.id)
        self.assertEqual(cursors[str(work_id)], g4.id)

        # 所有格都未安排/off 的规则：合法空排班，自动预览不报错且返回提醒
        empty_rule = tracks_api.create_rule(
            {'name': '全不安排', 'effective_from': '2028-05'}, None, self.db
        )
        er = self.db.query(ScheduleRule).filter_by(code=empty_rule['code']).first()
        preview = schedule_api.auto_preview(2028, 5, self.db)
        self.assertEqual(preview['schedule'], [])
        self.assertFalse(preview['needs_manual'])
        self.assertEqual(len(preview['warnings']), 8)
        self.assertEqual(generate_schedule_v2(self.db, er.id, 2028, 5, {}, days), [])

    def test_single_track_multi_slot_one_item_and_cursor_once(self):
        """一条线同时负责日间+夜间：当天一条值班项、全天、游标只推进一次"""
        v2 = self._get_rule('v2')
        tracks = self.db.query(Track).filter_by(rule_id=v2.id).order_by(Track.id.asc()).all()
        weekend_t = next(t for t in tracks if t.code == 'weekend')
        workday_t = next(t for t in tracks if t.code == 'workday')
        g1 = self._make_group_with_member('周末甲', 1)
        g2 = self._make_group_with_member('周末乙', 2)
        g3 = self._make_group_with_member('工作甲', 3)
        g4 = self._make_group_with_member('工作乙', 4)
        tracks_api.set_track_groups(weekend_t.id, {'group_ids': [g1.id, g2.id]}, None, self.db)
        tracks_api.set_track_groups(workday_t.id, {'group_ids': [g3.id, g4.id]}, None, self.db)
        self._fill_day_info(2027, 1, {1: 'holiday'})
        self.db.commit()

        days = [date(2027, 1, d) for d in range(1, 32)]
        result = generate_schedule_v2(
            self.db, v2.id, 2027, 1,
            {weekend_t.id: g1.id, workday_t.id: g3.id}, days,
        )
        self.assertEqual(len(result), 31)
        for item in result:
            self.assertEqual(item['slot_codes'], ['day', 'night'])
            self.assertEqual(item['slot_names'], ['日间', '夜间'])
            self.assertTrue(item['all_day'])
        by_date = {x['date']: x for x in result}
        # 1/1 节假日、1/2 周末、1/3 周末：周末线连续三个值班日依次 g1,g2,g1
        self.assertEqual(by_date['2027-01-01']['group_id'], g1.id)
        self.assertEqual(by_date['2027-01-02']['group_id'], g2.id)
        self.assertEqual(by_date['2027-01-03']['group_id'], g1.id)
        # 工作日线不受周末线影响：1/4 从 g3 开始
        self.assertEqual(by_date['2027-01-04']['group_id'], g3.id)
        self.assertEqual(by_date['2027-01-05']['group_id'], g4.id)

    def test_day_night_tracks_generate_two_items_and_continue_next_month(self):
        """周末日间线/夜间线各生成一条并独立推进；跨月续接位置正确"""
        created = tracks_api.create_rule(
            {'name': '日夜分班规则', 'effective_from': '2028-01'}, None, self.db
        )
        r = self.db.query(ScheduleRule).filter_by(code=created['code']).first()
        g1 = self._make_group_with_member('日甲', 1)
        g2 = self._make_group_with_member('日乙', 2)
        g3 = self._make_group_with_member('夜甲', 3)
        g4 = self._make_group_with_member('夜乙', 4)
        g5 = self._make_group_with_member('工甲', 5)
        g6 = self._make_group_with_member('工乙', 6)
        self.db.commit()

        data = tracks_api.save_rule_config(r.id, {
            'name': '日夜分班规则', 'effective_from': '2028-01',
            'tracks': [
                {'id': None, 'name': '周末日间线',
                 'coverages': {'weekend': ['day'], 'holiday': ['day']},
                 'group_ids': [g1.id, g2.id]},
                {'id': None, 'name': '周末夜间线',
                 'coverages': {'weekend': ['night'], 'holiday': ['night']},
                 'group_ids': [g3.id, g4.id]},
                {'id': None, 'name': '工作日线',
                 'coverages': {'workday': ['day', 'night'], 'vacation': ['day', 'night']},
                 'group_ids': [g5.id, g6.id]},
            ],
        }, None, self.db)
        by_name = {t['name']: t['id'] for t in data['tracks']}
        day_tid, night_tid, work_tid = (
            by_name['周末日间线'], by_name['周末夜间线'], by_name['工作日线']
        )
        self._fill_day_info(2028, 1, {1: 'holiday'})
        self.db.commit()

        days = [date(2028, 1, d) for d in range(1, 32)]
        result = generate_schedule_v2(
            self.db, r.id, 2028, 1,
            {day_tid: g1.id, night_tid: g3.id, work_tid: g5.id}, days,
        )
        jan1 = [x for x in result if x['date'] == '2028-01-01']
        self.assertEqual(len(jan1), 2)
        self.assertEqual(jan1[0]['track_id'], day_tid)
        self.assertEqual(jan1[0]['slot_codes'], ['day'])
        self.assertFalse(jan1[0]['all_day'])
        self.assertEqual(jan1[0]['group_id'], g1.id)
        self.assertEqual(jan1[1]['track_id'], night_tid)
        self.assertEqual(jan1[1]['slot_codes'], ['night'])
        self.assertEqual(jan1[1]['group_id'], g3.id)

        jan2 = [x for x in result if x['date'] == '2028-01-02']
        self.assertEqual([x['group_id'] for x in jan2], [g2.id, g4.id])
        jan3 = [x for x in result if x['date'] == '2028-01-03']
        self.assertEqual(len(jan3), 1)
        self.assertEqual(jan3[0]['track_id'], work_tid)
        self.assertTrue(jan3[0]['all_day'])
        self.assertEqual(jan3[0]['group_id'], g5.id)
        jan4 = [x for x in result if x['date'] == '2028-01-04']
        self.assertEqual(jan4[0]['group_id'], g6.id)
        # 周末线继续各自推进：1/8 日间 g1、夜间 g3
        jan8 = [x for x in result if x['date'] == '2028-01-08']
        self.assertEqual([x['group_id'] for x in jan8], [g1.id, g3.id])

        # 各条线当月值班天数：同线多时段一天只算一次
        counts = schedule_api._track_day_counts(
            self.db, [
                {'id': day_tid, 'coverages': {'weekend': ['day'], 'holiday': ['day']}},
                {'id': night_tid, 'coverages': {'weekend': ['night'], 'holiday': ['night']}},
                {'id': work_tid, 'coverages': {'workday': ['day', 'night'], 'vacation': ['day', 'night']}},
            ],
            [{'code': 'day', 'name': '日间'}, {'code': 'night', 'name': '夜间'}],
            2028, 1,
        )
        self.assertEqual(counts[day_tid], 10)    # 1/1 + 9 个周末日
        self.assertEqual(counts[night_tid], 10)
        self.assertEqual(counts[work_tid], 21)

        # 保存游标：以最终排班数据反推
        cursors = compute_track_cursors(self.db, r.id, result)
        self.assertEqual(cursors[str(day_tid)], g2.id)    # 1/30 最后一个周末日
        self.assertEqual(cursors[str(night_tid)], g4.id)
        self.assertEqual(cursors[str(work_tid)], g5.id)   # 1/31 最后一个工作日
        self.db.add(Schedule(
            year=2028, month=1, schedule_json=result, locked=True,
            rule_version=r.code, track_cursors=cursors, version=1,
        ))
        self._fill_day_info(2028, 2)
        self.db.commit()

        preview = schedule_api.auto_preview(2028, 2, self.db)
        self.assertFalse(preview['needs_manual'])
        starts = preview['track_starts']
        self.assertEqual(starts[day_tid], g1.id)
        self.assertEqual(starts[night_tid], g3.id)
        self.assertEqual(starts[work_tid], g6.id)
        feb = preview['schedule']
        feb1 = [x for x in feb if x['date'] == '2028-02-01']
        self.assertEqual(len(feb1), 1)
        self.assertEqual(feb1[0]['group_id'], g6.id)  # 续接 1/31 之后的 g6
        feb5 = [x for x in feb if x['date'] == '2028-02-05']
        self.assertEqual([x['group_id'] for x in feb5], [g1.id, g3.id])

    def test_single_weekend_track_start_group_and_next_month_continuation(self):
        """单条周末+节假日线（7 组）：首月从指定起始组开始，次月从上次用完的下一组续接"""
        from app.schemas.schedule import ScheduleSave

        created = tracks_api.create_rule(
            {'name': '周末节假日线', 'effective_from': '2028-06'}, None, self.db
        )
        r = self.db.query(ScheduleRule).filter_by(code=created['code']).first()
        groups = [self._make_group_with_member(f'第{i}组', i) for i in range(1, 8)]
        gids = [g.id for g in groups]
        self.db.commit()
        data = tracks_api.save_rule_config(r.id, {
            'name': '周末节假日线', 'effective_from': '2028-06',
            'tracks': [{
                'id': None, 'client_key': 'wk', 'name': '周末节假日线',
                'group_ids': gids,
            }],
            'coverage_plan': {
                'weekend': {'day': 'new:wk', 'night': 'new:wk'},
                'holiday': {'day': 'new:wk', 'night': 'new:wk'},
            },
        }, None, self.db)
        tid = data['tracks'][0]['id']
        self.assertEqual(data['tracks'][0]['groups'][0]['group_id'], gids[0])
        self._fill_day_info(2028, 6)
        self._fill_day_info(2028, 7)
        self.db.commit()

        # 首月无历史：自动预览从条线配置的第一个组开始；次月无保存记录也应按 6 月 8 天推演到第 2 组
        p_jun = schedule_api.auto_preview(2028, 6, self.db)
        self.assertFalse(p_jun['needs_manual'])
        self.assertEqual(p_jun['track_starts'][tid], gids[0])
        self.assertEqual(p_jun['schedule'][0]['group_id'], gids[0])
        self.assertEqual([x['group_id'] for x in p_jun['schedule'][:8]], gids + [gids[0]])  # 1-7 再 1
        p_jul_unsaved = schedule_api.auto_preview(2028, 7, self.db)
        self.assertFalse(p_jul_unsaved['needs_manual'])
        self.assertEqual(p_jul_unsaved['track_starts'][tid], gids[1])
        self.assertEqual(p_jul_unsaved['schedule'][0]['group_id'], gids[1])

        jun_days = [date(2028, 6, d) for d in range(1, 31)]
        # 用户选择第 3 组（gids[2]）作为起始组，而不是第 1 组
        jun = generate_schedule_v2(self.db, r.id, 2028, 6, {tid: gids[2]}, jun_days)
        self.assertEqual(len(jun), 8)
        expected_jun = [gids[(2 + i) % 7] for i in range(8)]
        self.assertEqual([x['group_id'] for x in jun], expected_jun)
        self.assertEqual(jun[0]['group_id'], gids[2])
        self.assertEqual(jun[-1]['group_id'], gids[2])  # 7 组轮完回到本组

        # 走真实保存接口（而非手工插入 track_cursors）
        schedule_api.save_schedule(
            ScheduleSave(year=2028, month=6, schedule=jun), None, self.db
        )
        schedule_api.lock_schedule(2028, 6, None, self.db)
        self.db.expire_all()
        saved = self.db.query(Schedule).filter_by(year=2028, month=6).first()
        self.assertEqual(saved.track_cursors[str(tid)], expected_jun[-1])

        # 7 月自动预览应从 6 月末组的下一组开始：最后为 gids[2] → 下一组 gids[3]
        preview = schedule_api.auto_preview(2028, 7, self.db)
        self.assertFalse(preview['needs_manual'])
        self.assertEqual(preview['track_starts'][tid], gids[3])
        jul = preview['schedule']
        self.assertEqual(jul[0]['date'], '2028-07-01')  # 7 月首个周末日
        self.assertEqual(jul[0]['group_id'], gids[3])
        self.assertEqual(jul[1]['group_id'], gids[4])

    def test_auto_preview_multitrack_unsaved_and_partial_cursor(self):
        """多条线各自续接：未保存月份推演、空组跳过、某条线在某月无游标时回溯更早游标"""
        from app.schemas.schedule import ScheduleSave

        created = tracks_api.create_rule(
            {'name': '多线续接', 'effective_from': '2028-08'}, None, self.db
        )
        r = self.db.query(ScheduleRule).filter_by(code=created['code']).first()
        empty_g = ShiftGroup(name='空组', order_id=0)
        self.db.add(empty_g)
        self.db.flush()
        wa = [self._make_group_with_member(f'周末{i}', i) for i in range(1, 4)]
        wb = [self._make_group_with_member(f'工作{i}', 10 + i) for i in range(1, 6)]
        self.db.commit()
        data = tracks_api.save_rule_config(r.id, {
            'name': '多线续接', 'effective_from': '2028-08',
            'tracks': [
                {'id': None, 'client_key': 'wk', 'name': '周末线',
                 'group_ids': [empty_g.id, wa[0].id, wa[1].id, wa[2].id]},
                {'id': None, 'client_key': 'work', 'name': '工作日线',
                 'group_ids': [g.id for g in wb]},
            ],
            'coverage_plan': {
                'weekend': {'day': 'new:wk', 'night': 'new:wk'},
                'holiday': {'day': 'new:wk', 'night': 'new:wk'},
                'workday': {'day': 'new:work', 'night': 'new:work'},
                'vacation': {'day': 'new:work', 'night': 'new:work'},
            },
        }, None, self.db)
        tid_wk = next(t['id'] for t in data['tracks'] if t['name'] == '周末线')
        tid_work = next(t['id'] for t in data['tracks'] if t['name'] == '工作日线')
        self._fill_day_info(2028, 8)
        self._fill_day_info(2028, 9)
        self._fill_day_info(2028, 10)
        self.db.commit()

        # 8 月无历史：空组被跳过，周末线从「周末1」开始，工作日线从「工作1」开始
        p_aug = schedule_api.auto_preview(2028, 8, self.db)
        self.assertFalse(p_aug['needs_manual'])
        self.assertEqual(p_aug['track_starts'][tid_wk], wa[0].id)
        self.assertEqual(p_aug['track_starts'][tid_work], wb[0].id)
        # 8 月未保存，直接看 9 月：周末 8 天 / 3 组 → 周末3；工作日 23 天 / 5 组 → 工作4
        p_sep = schedule_api.auto_preview(2028, 9, self.db)
        self.assertFalse(p_sep['needs_manual'])
        self.assertEqual(p_sep['track_starts'][tid_wk], wa[2].id)
        self.assertEqual(p_sep['track_starts'][tid_work], wb[3].id)

        # 手动指定 8 月起始组（周末2、工作2）并保存：两条线都应从各自末组续接
        aug_days = [date(2028, 8, d) for d in range(1, 32)]
        aug = generate_schedule_v2(
            self.db, r.id, 2028, 8,
            {tid_wk: wa[1].id, tid_work: wb[1].id}, aug_days,
        )
        schedule_api.save_schedule(
            ScheduleSave(year=2028, month=8, schedule=aug), None, self.db
        )
        schedule_api.lock_schedule(2028, 8, None, self.db)
        self.db.expire_all()
        # 周末8天从周末2：2,3,1,2,3,1,2,3 → 末3 → 9月周末1
        # 工作23天从工作2：末工作4 → 9月工作5
        p_sep_saved = schedule_api.auto_preview(2028, 9, self.db)
        self.assertEqual(p_sep_saved['track_starts'][tid_wk], wa[0].id)
        self.assertEqual(p_sep_saved['track_starts'][tid_work], wb[4].id)

        # 9 月已保存但只有周末线游标（工作日线该月无值班项）：
        # 10 月工作日线应回溯 8 月游标并跳过 9 月，仍从工作5开始，而不是 needs_manual
        sep_wk_item = next(x for x in p_sep_saved['schedule'] if x['track_id'] == tid_wk)
        self.db.add(Schedule(
            year=2028, month=9, rule_version=r.code, locked=True,
            schedule_json=[sep_wk_item],
            track_cursors={str(tid_wk): sep_wk_item['group_id']},
        ))
        self.db.commit()
        p_oct = schedule_api.auto_preview(2028, 10, self.db)
        self.assertFalse(p_oct['needs_manual'])
        self.assertEqual(p_oct['track_starts'][tid_work], wb[4].id)
        self.assertIn(tid_wk, p_oct['track_starts'])

    def test_legacy_rule_and_old_records_slot_compat(self):
        """旧单线规则无时段；旧条线记录缺失时段字段按全天兼容游标反推"""
        v1 = self._get_rule('v1')
        self.assertEqual(tracks_api._serialize_rule(self.db, v1)['slots'], [])

        v2 = self._get_rule('v2')
        tracks = self.db.query(Track).filter_by(rule_id=v2.id).all()
        weekend_t = next(t for t in tracks if t.code == 'weekend')
        g1 = self._make_group_with_member('甲组', 1)
        self.db.commit()
        old_items = [
            {
                'date': '2026-12-05', 'day_type': 'weekend',
                'track_id': weekend_t.id, 'group_id': g1.id,
                # 缺失 slot_codes/slot_names/all_day：旧记录
            },
        ]
        cursors = compute_track_cursors(self.db, v2.id, old_items)
        self.assertEqual(cursors[str(weekend_t.id)], g1.id)
        # 迁移后的默认条线覆盖日间+夜间（全天），归属来自规则级覆盖计划
        data = tracks_api._serialize_rule(self.db, v2)
        by_id = {t['id']: t for t in data['tracks']}
        self.assertEqual(set(by_id[weekend_t.id]['coverages']['weekend']), {'day', 'night'})
        self.assertEqual(data['coverage_plan']['weekend']['day'], weekend_t.id)
        self.assertEqual(data['coverage_plan']['weekend']['night'], weekend_t.id)
        self.assertEqual(data['coverage_warnings'], [])

    # ---- 票03：多班次统计与下游适配 ----
    def _multi_shift_month(self):
        return [
            {
                'date': '2028-03-01', 'day_type': 'workday', 'group_id': 1,
                'group_name': '日间组', 'slot_codes': ['day'], 'slot_names': ['日间'],
                'all_day': False,
                'employees': [{'id': 1, 'name': '张三'}, {'id': 2, 'name': '李四'}],
            },
            {
                'date': '2028-03-01', 'day_type': 'workday', 'group_id': 2,
                'group_name': '夜间组', 'slot_codes': ['night'], 'slot_names': ['夜间'],
                'all_day': False,
                'employees': [{'id': 1, 'name': '张三'}, {'id': 3, 'name': '王五'}],
            },
            {
                'date': '2028-03-02', 'day_type': 'workday', 'group_id': 1,
                'group_name': '日间组', 'slot_codes': ['day'], 'slot_names': ['日间'],
                'all_day': False,
                'employees': [{'id': 2, 'name': '李四'}],
            },
            {
                'date': '2028-03-03', 'day_type': 'weekend', 'group_id': 3,
                'group_name': '周末组', 'slot_codes': ['day', 'night'],
                'slot_names': ['日间', '夜间'], 'all_day': True,
                'employees': [{'id': 1, 'name': '张三'}],
            },
        ]

    def test_statistics_person_day_dedupe(self):
        """当天多时段同一员工只计 1 人日；按日期性质按唯一日期计数；不同员工各计 1 天"""
        items = self._multi_shift_month()
        res = compute_statistics(items)
        self.assertEqual(res['by_day_type'], {'workday': 2, 'weekend': 1, 'holiday': 0})
        self.assertEqual(res['assignment_count'], 4)
        by_id = {e['id']: e for e in res['by_employee']}
        # 张三：3/1 日间+夜间只计 1 天，加 3/3 周末 = 2 天
        self.assertEqual(by_id[1], {'id': 1, 'name': '张三', 'workday': 1, 'weekend': 1, 'holiday': 0, 'total': 2})
        # 李四：3/1 日间 + 3/2 日间 = 2 天
        self.assertEqual(by_id[2], {'id': 2, 'name': '李四', 'workday': 2, 'weekend': 0, 'holiday': 0, 'total': 2})
        # 王五：3/1 夜间 = 1 天
        self.assertEqual(by_id[3], {'id': 3, 'name': '王五', 'workday': 1, 'weekend': 0, 'holiday': 0, 'total': 1})

        # 不同员工分别值日间/夜间：各自计 1 天
        diff_emp = [
            {'date': '2028-03-05', 'day_type': 'workday', 'slot_codes': ['day'],
             'slot_names': ['日间'], 'all_day': False,
             'employees': [{'id': 10, 'name': '甲'}]},
            {'date': '2028-03-05', 'day_type': 'workday', 'slot_codes': ['night'],
             'slot_names': ['夜间'], 'all_day': False,
             'employees': [{'id': 11, 'name': '乙'}]},
        ]
        res2 = compute_statistics(diff_emp)
        self.assertEqual(res2['by_day_type'], {'workday': 1, 'weekend': 0, 'holiday': 0})
        self.assertEqual({e['id']: e['total'] for e in res2['by_employee']}, {10: 1, 11: 1})

        # 月度统计接口：total_days 为唯一天数，assignment_count 为值班项数
        stats_api.clear_stats_cache()
        self.db.add(Schedule(
            year=2028, month=3, schedule_json=items, rule_version='v2', version=1,
        ))
        self.db.commit()
        monthly = stats_api.get_monthly_stats(2028, 3, self.db)
        self.assertEqual(monthly['total_days'], 3)          # 3/1、3/2、3/3
        self.assertEqual(monthly['assignment_count'], 4)    # 4 条值班项
        self.assertEqual(monthly['by_day_type'], {'workday': 2, 'weekend': 1, 'holiday': 0})
        m_by_id = {e['id']: e for e in monthly['by_employee']}
        self.assertEqual(m_by_id[1]['total'], 2)
        stats_api.clear_stats_cache()

    def test_old_single_item_stats_unchanged(self):
        """旧历史（一天一条、无时段字段）统计结果与改造前逐项一致"""
        old_items = [
            {'date': '2028-04-01', 'day_type': 'workday', 'group_id': 1,
             'group_name': '一组', 'employees': [{'id': 1, 'name': '张三'}]},
            {'date': '2028-04-02', 'day_type': 'workday', 'group_id': 2,
             'group_name': '二组', 'employees': [{'id': 2, 'name': '李四'}]},
            {'date': '2028-04-03', 'day_type': 'weekend', 'group_id': 1,
             'group_name': '一组', 'employees': [{'id': 1, 'name': '张三'}, {'id': 2, 'name': '李四'}]},
            {'date': '2028-04-04', 'day_type': 'holiday', 'group_id': 2,
             'group_name': '二组', 'employees': [{'id': 3, 'name': '王五'}]},
        ]
        expected = {
            'by_employee': [
                {'id': 1, 'name': '张三', 'workday': 1, 'weekend': 1, 'holiday': 0, 'total': 2},
                {'id': 2, 'name': '李四', 'workday': 1, 'weekend': 1, 'holiday': 0, 'total': 2},
                {'id': 3, 'name': '王五', 'workday': 0, 'weekend': 0, 'holiday': 1, 'total': 1},
            ],
            'by_day_type': {'workday': 2, 'weekend': 1, 'holiday': 1},
            'assignment_count': 4,
        }
        self.assertEqual(compute_statistics(old_items), expected)

        stats_api.clear_stats_cache()
        self.db.add(Schedule(
            year=2028, month=4, schedule_json=old_items, rule_version='v1', version=1,
        ))
        self.db.commit()
        monthly = stats_api.get_monthly_stats(2028, 4, self.db)
        self.assertEqual(monthly['total_days'], 4)
        self.assertEqual(monthly['assignment_count'], 4)
        self.assertEqual(monthly['by_day_type'], expected['by_day_type'])
        for emp in expected['by_employee']:
            got = next(e for e in monthly['by_employee'] if e['id'] == emp['id'])
            for k in ('name', 'workday', 'weekend', 'holiday', 'total'):
                self.assertEqual(got[k], emp[k])
        stats_api.clear_stats_cache()

    def test_my_duty_and_employee_stats_dedupe_and_slot_labels(self):
        """个人查询/我的值班：合计按人日去重，明细保留每条时段并可同日多条"""
        items = [
            {'date': '2028-05-01', 'day_type': 'workday', 'group_id': 1,
             'group_name': '日间组', 'slot_codes': ['day'], 'slot_names': ['日间'],
             'all_day': False,
             'employees': [{'id': 1, 'name': '张三'}, {'id': 2, 'name': '李四'}]},
            {'date': '2028-05-01', 'day_type': 'workday', 'group_id': 2,
             'group_name': '夜间组', 'slot_codes': ['night'], 'slot_names': ['夜间'],
             'all_day': False,
             'employees': [{'id': 1, 'name': '张三'}, {'id': 3, 'name': '王五'}]},
            {'date': '2028-05-02', 'day_type': 'workday', 'group_id': 1,
             'group_name': '日间组', 'slot_codes': ['day'], 'slot_names': ['日间'],
             'all_day': False,
             'employees': [{'id': 1, 'name': '张三'}]},
            {'date': '2028-05-03', 'day_type': 'weekend', 'group_id': 3,
             'group_name': '周末组', 'slot_codes': ['day', 'night'],
             'slot_names': ['日间', '夜间'], 'all_day': True,
             'employees': [{'id': 2, 'name': '李四'}]},
        ]
        self.db.add(Schedule(
            year=2028, month=5, schedule_json=items, rule_version='v2', version=1,
        ))
        self.db.commit()

        emp_current = CurrentUser(
            role=ROLE_EMPLOYEE, user_id=10, username='zhangsan',
            employee_id=1, employee_name='张三',
        )
        my = me_api.get_my_schedule(2028, 5, emp_current, self.db)
        self.assertEqual(my['summary'], {'workday': 2, 'weekend': 0, 'holiday': 0, 'total': 2})
        self.assertEqual(len(my['days']), 3)  # 5/1 日间、5/1 夜间、5/2 日间
        self.assertEqual([d['slot_label'] for d in my['days']], ['日间', '夜间', '日间'])
        self.assertEqual([d['date'] for d in my['days']], ['2028-05-01', '2028-05-01', '2028-05-02'])

        admin_current = CurrentUser(role=ROLE_ADMIN, user_id=1, username='admin')
        emp1 = stats_api.get_employee_stats(
            1, current=admin_current, mode='monthly', year=2028, month=5,
            duty_page=None, duty_page_size=None, db=self.db,
        )
        self.assertEqual(emp1['overview']['total_duty_days'], 2)
        self.assertEqual(emp1['overview']['workday'], 2)
        self.assertEqual(emp1['overview']['weekend'], 0)
        self.assertEqual(len(emp1['all_duties']), 3)
        labels = [d['slot_label'] for d in emp1['all_duties']]
        self.assertEqual(labels.count('日间'), 2)
        self.assertEqual(labels.count('夜间'), 1)
        self.assertEqual(emp1['duty_days'], ['2028-05-01', '2028-05-02'])
        self.assertEqual(emp1['monthly_trend'][0]['total'], 2)

        # 不同员工各自计 1 天：李四 5/1 日间 + 5/3 周末 = 2 天；王五 5/1 夜间 = 1 天
        emp2 = stats_api.get_employee_stats(
            2, current=admin_current, mode='monthly', year=2028, month=5,
            duty_page=None, duty_page_size=None, db=self.db,
        )
        self.assertEqual(emp2['overview']['total_duty_days'], 2)
        self.assertEqual(emp2['overview']['workday'], 1)
        self.assertEqual(emp2['overview']['weekend'], 1)
        emp3 = stats_api.get_employee_stats(
            3, current=admin_current, mode='monthly', year=2028, month=5,
            duty_page=None, duty_page_size=None, db=self.db,
        )
        self.assertEqual(emp3['overview']['total_duty_days'], 1)
        self.assertEqual(emp3['all_duties'][0]['slot_label'], '夜间')

    def test_history_snapshot_and_person_scope_isolated_from_later_changes(self):
        """历史排班/统计只读保存时快照；个人统计按员工 ID 跨组汇总，不依赖当前组"""
        import json
        from app.schemas.schedule import ScheduleSave

        admin = self._make_admin()
        admin_ctx = CurrentUser(role=ROLE_ADMIN, user_id=admin.id, username='admin')
        v2 = self._get_rule('v2')
        v2_id = v2.id
        tracks = self.db.query(Track).filter_by(rule_id=v2_id).order_by(Track.id.asc()).all()
        weekend_id, workday_id = tracks[0].id, tracks[1].id
        g1 = self._make_group_with_member('甲组', 1)
        g2 = self._make_group_with_member('乙组', 2)
        g3 = self._make_group_with_member('丙组', 3)
        g1_id, g2_id, g3_id = g1.id, g2.id, g3.id
        e1 = self.db.query(Employee).filter_by(group_id=g1_id).first()
        e2 = self.db.query(Employee).filter_by(group_id=g2_id).first()
        e3 = self.db.query(Employee).filter_by(group_id=g3_id).first()
        e1_id, e2_id, e3_id = e1.id, e2.id, e3.id
        emp_ref = lambda e: {'id': e.id, 'name': e.name}
        ref1, ref2, ref3 = emp_ref(e1), emp_ref(e2), emp_ref(e3)
        self.db.commit()

        def _item(date_str, day_type, group_id, group_name, employees, slots, slot_names, all_day):
            return {
                'date': date_str, 'day_type': day_type,
                'track_id': workday_id, 'track_name': '工作日线',
                'slot_codes': slots, 'slot_names': slot_names, 'all_day': all_day,
                'group_id': group_id, 'group_name': group_name, 'employees': employees,
            }

        # 2027-06 手工排班（v2 生效期）：
        # - 6/1 工作日：甲组（日间，e1+e3）与丙组（夜间，e3）同人跨组同日
        # - 6/2 工作日：乙组（全天，e2）
        # - 6/5 周末：甲组（日间，e1+e2）
        items = [
            _item('2027-06-01', 'workday', g1_id, '甲组', [ref1, ref3], ['day'], ['日间'], False),
            _item('2027-06-01', 'workday', g3_id, '丙组', [ref3], ['night'], ['夜间'], False),
            _item('2027-06-02', 'workday', g2_id, '乙组', [ref2], ['day', 'night'], ['日间', '夜间'], True),
            _item('2027-06-05', 'weekend', g1_id, '甲组', [ref1, ref2], ['day'], ['日间'], False),
        ]
        schedule_api.save_schedule(
            ScheduleSave(year=2027, month=6, schedule=items), admin, self.db
        )
        schedule_api.lock_schedule(2027, 6, admin, self.db)
        self.db.expire_all()
        rec = self.db.query(Schedule).filter_by(year=2027, month=6).first()
        frozen_json = json.loads(json.dumps(rec.schedule_json))
        frozen_snapshot = json.loads(json.dumps(rec.group_snapshot))
        self.assertEqual(len(frozen_json), 4)
        self.assertEqual(
            [g['name'] for g in frozen_snapshot['groups']], ['甲组', '乙组', '丙组']
        )

        stats_api.clear_stats_cache()
        base_month = stats_api.get_monthly_stats(2027, 6, self.db)
        self.assertEqual(base_month['total_days'], 3)
        self.assertEqual(base_month['assignment_count'], 4)
        base_by_id = {e['id']: e for e in base_month['by_employee']}
        self.assertEqual(base_by_id[e1_id]['total'], 2)
        self.assertEqual(base_by_id[e2_id]['total'], 2)
        self.assertEqual(base_by_id[e3_id]['total'], 1)  # 同日跨组两条只计 1 人日

        def _emp_stats(emp_id):
            stats_api.clear_stats_cache()
            return stats_api.get_employee_stats(
                emp_id, current=admin_ctx, mode='monthly', year=2027, month=6,
                duty_page=None, duty_page_size=None, db=self.db,
            )

        base_e3 = _emp_stats(e3_id)
        self.assertEqual(base_e3['overview']['total_duty_days'], 1)
        self.assertEqual(len(base_e3['all_duties']), 2)
        self.assertEqual([d['group_name'] for d in base_e3['all_duties']], ['甲组', '丙组'])
        self.assertEqual([d['slot_label'] for d in base_e3['all_duties']], ['日间', '夜间'])
        self.assertEqual(base_e3['duty_days'], ['2027-06-01'])

        # 后续变更：改组顺序/组名/员工归属/员工状态/姓名；
        # 并修改规则版本 v2 的名称、条线名称、组序列与覆盖计划
        self.db.get(ShiftGroup, g1_id).name = '甲组（已改名）'
        self.db.get(ShiftGroup, g1_id).order_id = 9
        self.db.get(ShiftGroup, g2_id).order_id = 1
        emp1_row = self.db.get(Employee, e1_id)
        emp1_row.name = '张三改名'
        emp1_row.group_id = g2_id
        emp2_row = self.db.get(Employee, e2_id)
        emp2_row.state = 0
        emp2_row.group_id = g3_id
        self.db.commit()
        tracks_api.set_track_groups(weekend_id, {'group_ids': [g3_id]}, admin, self.db)
        tracks_api.save_rule_config(v2_id, {
            'name': 'v2 已改版', 'effective_from': '2027-01',
            'tracks': [
                {'id': weekend_id, 'name': '周末线改名', 'group_ids': [g3_id]},
                {'id': workday_id, 'name': '工作日线改名', 'group_ids': [g2_id, g1_id]},
            ],
            'coverage_plan': {
                'weekend': {'day': f'track:{workday_id}', 'night': 'off'},
                'holiday': {'day': f'track:{workday_id}', 'night': 'off'},
                'workday': {'day': 'off', 'night': f'track:{weekend_id}'},
                'vacation': {'day': f'track:{weekend_id}', 'night': f'track:{workday_id}'},
            },
        }, admin, self.db)

        # 1) 历史排班与快照不被改写
        out = schedule_api.get_schedule(2027, 6, self.db)
        self.assertEqual(json.loads(json.dumps(out.schedule_json)), frozen_json)
        self.assertEqual(json.loads(json.dumps(out.group_snapshot)), frozen_snapshot)
        self.assertTrue(out.locked)

        # 2) 月度统计逐项不变（按保存时 JSON 计算）
        stats_api.clear_stats_cache()
        after_month = stats_api.get_monthly_stats(2027, 6, self.db)
        self.assertEqual(after_month, base_month)

        # 3) 个人统计不依赖当前组：e3 跨组明细保持历史组名与同一人日
        after_e3 = _emp_stats(e3_id)
        self.assertEqual(after_e3['overview']['total_duty_days'], 1)
        self.assertEqual(
            [d['group_name'] for d in after_e3['all_duties']], ['甲组', '丙组']
        )
        self.assertEqual(after_e3['duty_days'], ['2027-06-01'])

        # 4) 员工调组/改名后：历史明细仍是当时组名，个人累计仍汇总全部历史（跨组不拆）
        after_e1 = _emp_stats(e1_id)
        self.assertEqual(after_e1['overview']['total_duty_days'], 2)
        self.assertEqual(
            sorted({d['group_name'] for d in after_e1['all_duties']}), ['甲组']
        )
        self.assertEqual(
            all(d['group_name'] == '甲组' for d in after_e1['all_duties']), True
        )
        # 人员选择器的当前组只作展示辅助，不影响统计口径
        history_people = {
            p['id']: p for p in stats_api.get_employees_with_history(self.db)
        }
        self.assertEqual(history_people[e1_id]['group_id'], g2_id)
        self.assertEqual(history_people[e1_id]['name'], '张三改名')

    def test_same_name_history_merged_into_one_person(self):
        """同名旧记录（历史快照里物理删除的旧 id）与当前账号整合成一个人

        背景：早期物理删除人员后再建同名账号会拿到新 id，个人查询里同一人
        被拆成「在册」「已删除」两条同名记录。现在同名多 id 只可能是同一个人
        的旧记录 + 新记录，所以个人统计按姓名整合，下拉列表也只留一条主记录。
        """
        admin = self._make_admin()
        admin_ctx = CurrentUser(role=ROLE_ADMIN, user_id=admin.id, username='admin')
        g = ShiftGroup(name='张忠兵王会兵', order_id=1)
        self.db.add(g)
        self.db.flush()
        cur = Employee(name='王会兵', group_id=g.id, order_id=1, state=1)
        self.db.add(cur)
        self.db.flush()
        cur_id = cur.id

        # 旧月份：旧 id=10 已被物理删除，员工表里查不到
        self.db.add(Schedule(
            year=2024, month=9, rule_version='v1', version=1,
            schedule_json=[{
                'date': '2024-09-05', 'day_type': 'workday',
                'group_name': '旧组', 'slot_label': '全天',
                'employees': [{'id': 10, 'name': '王会兵'}, {'id': 11, 'name': '李四'}],
            }],
        ))
        # 新月份：当前在册 id
        self.db.add(Schedule(
            year=2024, month=12, rule_version='v1', version=1,
            schedule_json=[{
                'date': '2024-12-10', 'day_type': 'workday',
                'group_name': '张忠兵王会兵', 'slot_label': '全天',
                'employees': [{'id': cur_id, 'name': '王会兵'}],
            }],
        ))
        self.db.commit()

        def _stats(emp_id):
            return stats_api.get_employee_stats(
                emp_id, current=admin_ctx, mode='cumulative', year=None, month=None,
                duty_page=None, duty_page_size=None, db=self.db,
            )

        out = _stats(cur_id)
        self.assertEqual(out['overview']['total_duty_days'], 2)
        self.assertEqual(
            sorted(d['date'] for d in out['all_duties']),
            ['2024-09-05', '2024-12-10'],
        )
        self.assertEqual(out['employee']['merged_count'], 1)
        self.assertEqual(out['employee']['merged_ids'], [10])
        # 同名旧 id 不会被当成同班人员
        self.assertNotIn('王会兵', out['all_duties'][0]['coworkers'])

        # 直接用旧 id 查询，也能看到合并后的两段历史
        out_old = _stats(10)
        self.assertEqual(out_old['overview']['total_duty_days'], 2)

        # 下拉列表：同名多 id 只留一条主记录（优先在册），并标注整合数量
        people = stats_api.get_employees_with_history(self.db)
        wang = [p for p in people if p['name'] == '王会兵']
        self.assertEqual(len(wang), 1)
        self.assertEqual(wang[0]['id'], cur_id)
        self.assertFalse(wang[0]['deleted'])
        self.assertEqual(wang[0]['merged_count'], 1)
        self.assertEqual(wang[0]['merged_ids'], [10])
        # 不同名的人仍然保留
        self.assertEqual([p['name'] for p in people if p['name'] == '李四'], ['李四'])

    def test_legacy_month_still_single_line(self):
        """2026-11（v1 生效期内）仍应识别为 legacy_single 单线规则"""
        r = schedule_api._applicable_rule(self.db, 2026, 11)
        self.assertIsNotNone(r)
        self.assertEqual(r.kind, 'legacy_single')
        r2 = schedule_api._applicable_rule(self.db, 2027, 1)
        self.assertEqual(r2.kind, 'track_based')


if __name__ == '__main__':
    unittest.main()
