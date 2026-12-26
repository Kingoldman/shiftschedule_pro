"""未登录访客只读浏览排班管理（TDD / 权限回归）

业务约定（用户明确要求）：
- 「排班管理」页面未登录也能看（只读），因此该页面加载所需的只读 GET 必须允许匿名访问；
- 除此之外的写操作（生成 / 保存 / 锁定 / 取消 / 导入覆盖、日期修改、组 / 员工 / 规则 / 账号 /
  统计 / 变更记录）必须仍然要求管理员登录，未登录返回 401；
- 前端只隐藏按钮不算数，后端接口层必须拦住。

运行：在 backend 目录执行 python tests/test_public_view_permissions.py
"""
import os
import sys
import tempfile
import unittest

_TMP_DIR = tempfile.mkdtemp(prefix='shift_perm_test_')
os.environ['DATABASE_URL'] = 'sqlite:///' + (_TMP_DIR + '/test.db').replace('\\', '/')
os.environ['INIT_ADMIN_PASSWORD'] = 'perm_test_pwd123'

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

# 排班管理页（未登录只读）加载时实际会请求的接口
PUBLIC_VIEW_ENDPOINTS = [
    ('/api/schedule/month-bounds', {}),
    ('/api/schedule/auto-preview/2026/12', {}),
    ('/api/schedule/2026/12', {}),
    ('/api/days', {'year': 2026, 'month': 12}),
    ('/api/groups', {}),
    ('/api/employees', {}),
    ('/api/tracks/rules', {}),
]

# 必须继续要求登录的操作（含只读的敏感管理数据）
PROTECTED_ENDPOINTS = [
    ('POST', '/api/schedule/generate', {}),
    ('POST', '/api/schedule/save', {}),
    ('POST', '/api/schedule/2026/12/lock', {}),
    ('POST', '/api/schedule/2026/12/unlock', {}),
    ('DELETE', '/api/schedule/2026/12', {}),
    ('PUT', '/api/days/batch', {}),
    ('GET', '/api/days/modified', {}),
    ('POST', '/api/groups', {}),
    ('PUT', '/api/groups/batch/sort', {}),
    ('DELETE', '/api/groups/1', {}),
    ('POST', '/api/employees', {}),
    ('PUT', '/api/employees/1', {}),
    ('DELETE', '/api/employees/1', {}),
    ('GET', '/api/employees/accounts', {}),
    ('GET', '/api/employees/check-name', {'name': '张三'}),
    ('POST', '/api/tracks/rules', {}),
    ('PUT', '/api/tracks/1/groups', {}),
    ('DELETE', '/api/tracks/1', {}),
    ('GET', '/api/stats/cumulative', {}),
    ('GET', '/api/stats/employees-with-history', {}),
    ('GET', '/api/audit', {}),
]


class PublicViewPermissionTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cm = TestClient(app)
        cls.client = cls._cm.__enter__()  # 触发 lifespan：建表 + 初始化默认数据

    @classmethod
    def tearDownClass(cls):
        cls._cm.__exit__(None, None, None)

    def test_schedule_view_readonly_endpoints_are_public(self):
        """未登录访客能拿到排班管理页的全部展示数据（不得 401/403/5xx）"""
        for path, params in PUBLIC_VIEW_ENDPOINTS:
            with self.subTest(path=path):
                resp = self.client.get(path, params=params)
                self.assertLess(
                    resp.status_code, 400,
                    f'{path} 未登录应可只读访问，实际 {resp.status_code}: {resp.text[:200]}',
                )

    def test_all_write_and_sensitive_endpoints_require_login(self):
        """除只读展示外的所有接口，未登录仍必须 401（前端藏按钮不等于权限）"""
        for method, path, params in PROTECTED_ENDPOINTS:
            with self.subTest(method=method, path=path):
                resp = self.client.request(method, path, params=params or None, json={})
                self.assertEqual(
                    resp.status_code, 401,
                    f'{method} {path} 未登录应返回 401，实际 {resp.status_code}',
                )


class EmployeeReadOnlyViewTestCase(unittest.TestCase):
    """员工（非管理员）账号：可只读查看人员 / 排班规则 / 排班情况，任何写操作 403。

    业务约定（用户明确要求）：
    - 非管理员登录账号可查看「人员管理」「排班规则」「排班管理」三个视图；
    - 只能查看：所有写接口、以及管理员专属数据（自助账号列表、变更记录、统计、日期修改清单等）
      对员工必须 403；前端隐藏按钮只是体验，后端必须兜底。
    """

    admin_headers: dict = {}
    employee_headers: dict = {}

    @classmethod
    def setUpClass(cls):
        cls._cm = TestClient(app)
        cls.client = cls._cm.__enter__()

        # 用环境变量里的初始管理员密码登录（lifespan 建库时写入）
        login = cls.client.post(
            '/api/auth/login',
            json={'username': 'admin', 'password': 'perm_test_pwd123'},
        )
        assert login.status_code == 200, login.text
        cls.admin_headers = {'Authorization': 'Bearer ' + login.json()['access_token']}

        # 造一个员工账号：先建员工，再开通自助账号
        emp = cls.client.post(
            '/api/employees',
            headers=cls.admin_headers,
            json={'name': '只读测试员', 'order_id': 1, 'state': 1},
        )
        assert emp.status_code in (200, 201), emp.text
        emp_id = emp.json()['id']
        acc = cls.client.put(
            f'/api/employees/{emp_id}/account',
            headers=cls.admin_headers,
            json={'username': 'readonly_emp', 'password': 'emp123456', 'is_active': True},
        )
        assert acc.status_code == 200, acc.text

        # 员工登录（独立 headers，避免覆盖管理员 Cookie）
        emp_login = cls.client.post(
            '/api/auth/login',
            json={'username': 'readonly_emp', 'password': 'emp123456'},
        )
        assert emp_login.status_code == 200, emp_login.text
        assert emp_login.json()['role'] == 'employee'
        cls.employee_headers = {'Authorization': 'Bearer ' + emp_login.json()['access_token']}

    @classmethod
    def tearDownClass(cls):
        cls._cm.__exit__(None, None, None)

    def test_employee_can_read_staff_rules_and_schedule_views(self):
        """员工账号能拿到人员管理 / 排班规则 / 排班管理三个只读视图所需的全部数据"""
        endpoints = list(PUBLIC_VIEW_ENDPOINTS) + [
            ('/api/employees', {'include_deleted': 'true'}),
            ('/api/groups', {}),
            ('/api/tracks/rules', {}),
            ('/api/tracks/rule-defaults', {}),
        ]
        for path, params in endpoints:
            with self.subTest(path=path):
                resp = self.client.get(path, params=params or None, headers=self.employee_headers)
                self.assertLess(
                    resp.status_code, 400,
                    f'{path} 员工账号应可只读访问，实际 {resp.status_code}: {resp.text[:200]}',
                )

    def test_employee_cannot_write_nor_read_admin_only_data(self):
        """员工账号执行写操作或访问管理员专属数据，一律 403（不能只靠前端隐藏按钮）"""
        for method, path, params in PROTECTED_ENDPOINTS:
            with self.subTest(method=method, path=path):
                resp = self.client.request(
                    method, path, params=params or None, json={}, headers=self.employee_headers,
                )
                self.assertEqual(
                    resp.status_code, 403,
                    f'{method} {path} 员工账号应返回 403，实际 {resp.status_code}: {resp.text[:200]}',
                )


if __name__ == '__main__':
    unittest.main()
