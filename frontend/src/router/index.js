import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '@/stores/auth'

const routes = [
  {
    path: '/',
    component: () => import('@/layouts/MainLayout.vue'),
    redirect: '/schedule',
    children: [
      {
        path: 'my',
        name: 'my',
        component: () => import('@/views/MyDuty.vue'),
        meta: { title: '我的值班', icon: 'Calendar', roles: ['employee'] },
      },
      {
        path: 'staff',
        name: 'staff',
        component: () => import('@/views/StaffManage.vue'),
        // 员工账号也可只读查看（页面内按 isAdmin 隐藏所有写入口，写接口后端 403）
        meta: { title: '人员管理', icon: 'User', roles: ['admin', 'employee'] },
      },
      {
        path: 'rules',
        name: 'rules',
        component: () => import('@/views/RuleManage.vue'),
        // 员工账号也可只读查看
        meta: { title: '排班规则', icon: 'Operation', roles: ['admin', 'employee'] },
      },
      {
        path: 'days',
        name: 'days',
        component: () => import('@/views/DaySetup.vue'),
        meta: { title: '日期设置', icon: 'Calendar', roles: ['admin'] },
      },
      {
        path: 'schedule',
        name: 'schedule',
        component: () => import('@/views/ScheduleMake.vue'),
        // public: 未登录访客也能只读查看排班（仅展示，页面内所有操作按登录态隐藏/禁用；
        // 写接口由后端 401 兜底，见 backend/tests/test_public_view_permissions.py）
        // 员工账号同样可看（只读）；未登录访客也可只读查看
        meta: { title: '排班管理', icon: 'List', roles: ['admin', 'employee'], public: true },
      },
      {
        path: 'stats',
        name: 'stats',
        component: () => import('@/views/Stats.vue'),
        meta: { title: '统计分析', icon: 'DataAnalysis', roles: ['admin'] },
      },
      {
        path: 'person',
        name: 'person',
        component: () => import('@/views/PersonDuty.vue'),
        meta: { title: '个人查询', icon: 'UserFilled', roles: ['admin'] },
      },
      {
        path: 'audit',
        name: 'audit',
        component: () => import('@/views/AuditLog.vue'),
        meta: { title: '操作日志', icon: 'Tickets', roles: ['admin'] },
      },
    ],
  },
  // 旧 /login 路径重定向到首页（登录已改为弹窗）
  {
    path: '/login',
    redirect: '/schedule',
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

// 导航守卫：登录校验 + 角色校验
//
// 登录采用弹窗形式、没有独立登录页：
// - meta.public 的页面（排班管理）：未登录也放行，页面只读展示，操作入口按登录态隐藏；
// - 其他页面未登录：弹出登录框，记下目标路径并先落到排班管理页（不挂载受保护页面、
//   不会白屏或刷 401）；登录成功后由 MainLayout 回跳到记下的目标；
// - 员工角色：可只读查看排班管理、人员管理、排班规则（页面内按 isAdmin 隐藏写入口）；
//   其余页面仅管理员可见，角色不符时员工跳回「我的值班」。
router.beforeEach((to) => {
  const auth = useAuthStore()

  if (!auth.isLoggedIn) {
    if (to.meta?.public) return true
    // 记下想去的页面，登录成功后回跳；先留在公开可读的排班管理页，不出现白屏
    auth.afterLoginPath = to.fullPath
    if (!auth.loginDialogVisible) auth.loginDialogVisible = true
    return '/schedule'
  }

  const allowed = to.meta.roles
  if (allowed && !allowed.includes(auth.role)) {
    return auth.role === 'employee' ? '/my' : '/schedule'
  }
})

router.afterEach((to) => {
  document.title = to.meta.title ? `${to.meta.title} · 隔壁小王爱值班` : '隔壁小王爱值班'
})

export default router
