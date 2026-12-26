<script setup>
import { ref, computed, reactive } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { ElMessageBox, ElMessage } from 'element-plus'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()

// 侧边栏菜单：从路由 meta 生成，并按当前角色过滤。
// 未登录时按 admin 渲染（此时守卫已弹出登录框，用户看不到这个中间态）。
const currentRole = computed(() => (auth.isLoggedIn ? auth.role : 'admin'))
const menus = computed(() =>
  router.options.routes
    .find((r) => r.path === '/')
    .children.filter((r) => !r.meta.roles || r.meta.roles.includes(currentRole.value))
    .map((r) => ({
      path: `/${r.path}`,
      name: r.name,
      title: r.meta.title,
      icon: r.meta.icon,
    }))
)

const collapsed = ref(false)

// ===== 登录弹窗 =====
// 不再硬编码默认账号密码，避免在浏览器端泄漏默认凭据
const loginForm = reactive({ username: '', password: '' })
const loginLoading = ref(false)

function openLoginDialog() {
  auth.loginDialogVisible = true
}

async function handleLogin() {
  if (!loginForm.username || !loginForm.password) {
    ElMessage.warning('请输入用户名和密码')
    return
  }
  loginLoading.value = true
  try {
    await auth.login(loginForm.username, loginForm.password)
    ElMessage.success('登录成功')
    auth.loginDialogVisible = false
    loginForm.password = ''
    // 登录后优先回登录前想去的页面；没有则员工回「我的值班」、管理员回「排班管理」。
    // 若记下的页面当前角色无权访问（如员工想去「日期设置」），路由守卫会再把他送回 /my。
    const target = auth.afterLoginPath || (auth.isEmployee ? '/my' : '/schedule')
    auth.afterLoginPath = ''
    router.push(target)
  } catch (e) {
    const status = e?.response?.status
    if (status === 401) {
      ElMessage.error('账号或密码错误')
    } else if (status === 403) {
      ElMessage.error('账号已停用，请联系管理员')
    }
  } finally {
    loginLoading.value = false
  }
}

// ===== 修改密码弹窗 =====
const pwdDialogVisible = ref(false)
const pwdForm = ref({ old: '', new: '', confirm: '' })

async function handleChangePassword() {
  if (!pwdForm.value.old || !pwdForm.value.new) {
    ElMessage.warning('请填写完整')
    return
  }
  if (pwdForm.value.new !== pwdForm.value.confirm) {
    ElMessage.warning('两次密码不一致')
    return
  }
  try {
    await auth.changePassword(pwdForm.value.old, pwdForm.value.new)
    ElMessage.success('密码已修改，请重新登录')
    pwdDialogVisible.value = false
    auth.logout()
  } catch (e) {
    // 错误已在拦截器统一提示
  }
}

function handleLogout() {
  ElMessageBox.confirm('确定要退出登录吗？', '提示', {
    type: 'warning',
  }).then(() => {
    auth.logout()
    ElMessage.success('已退出登录')
    // 退出后回到公开可读的排班管理页，避免停留在仅管理员可见的页面
    if (!route.meta?.public) router.push('/schedule')
  }).catch(() => {})
}
</script>

<template>
  <div class="flex h-screen overflow-hidden bg-[#f7f8fa]">
    <!-- 侧边栏：浅色 + 右侧细线，选中项用靛蓝左边条 + 极淡底色 -->
    <aside
      class="flex flex-col bg-white transition-[width] duration-200 shrink-0"
      :class="collapsed ? 'w-14' : 'w-52'"
      style="border-right: 1px solid var(--color-border)"
    >
      <!-- Logo 区 -->
      <div class="h-12 flex items-center gap-2.5 px-3.5 shrink-0" style="border-bottom: 1px solid var(--color-border)">
        <div class="w-7 h-7 rounded-md flex items-center justify-center flex-shrink-0" style="background: var(--color-primary); color: #fff">
          <svg viewBox="0 0 24 24" class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2.2">
            <circle cx="12" cy="12" r="9" />
            <line x1="12" y1="12" x2="12" y2="7" stroke-linecap="round" />
            <line x1="12" y1="12" x2="16" y2="12" stroke-linecap="round" />
          </svg>
        </div>
        <div class="overflow-hidden whitespace-nowrap" :class="collapsed ? 'hidden' : ''">
          <div class="text-[13px] font-semibold leading-tight" style="color: var(--color-text)">值班排班</div>
          <div class="text-[10px] tracking-wider uppercase" style="color: var(--color-faint)">Shift Schedule</div>
        </div>
      </div>

      <!-- 菜单 -->
      <nav class="flex-1 py-2.5 space-y-0.5 overflow-y-auto overflow-x-hidden">
        <el-tooltip
          v-for="m in menus"
          :key="m.path"
          :content="m.title"
          placement="right"
          :disabled="!collapsed"
          :show-after="200"
        >
          <router-link
            :to="m.path"
            class="flex items-center gap-2.5 px-3.5 py-2 mx-2 rounded-md text-[13px] transition-colors duration-150 relative"
            :class="route.path === m.path ? 'font-semibold' : 'hover:bg-[#f7f8fa]'"
            :style="route.path === m.path
              ? 'background: var(--color-primary-soft); color: var(--color-primary)'
              : 'color: var(--color-text-secondary)'"
          >
            <el-icon class="text-[15px] flex-shrink-0">
              <component :is="m.icon" />
            </el-icon>
            <span class="whitespace-nowrap" :class="collapsed ? 'hidden' : ''">{{ m.title }}</span>
          </router-link>
        </el-tooltip>
      </nav>

      <!-- 用户区 -->
      <div class="p-2 shrink-0" style="border-top: 1px solid var(--color-border)">
        <!-- 已登录 -->
        <template v-if="auth.isLoggedIn">
          <el-tooltip :content="`${auth.user?.username || ''}（点击修改密码）`" placement="right" :disabled="!collapsed" :show-after="200">
            <div
              class="flex items-center gap-2 px-2 py-1.5 rounded-md cursor-pointer transition-colors hover:bg-[#f7f8fa]"
              @click="pwdDialogVisible = true"
            >
              <div
                class="w-6 h-6 rounded-full flex items-center justify-center text-[11px] font-semibold flex-shrink-0"
                style="background: var(--color-primary-soft); color: var(--color-primary)"
              >
                {{ auth.user?.username?.[0]?.toUpperCase() || 'A' }}
              </div>
              <div class="flex-1 overflow-hidden whitespace-nowrap" :class="collapsed ? 'hidden' : ''">
                <div class="flex items-center gap-1.5">
                  <span class="text-[13px] truncate" style="color: var(--color-text)">{{ auth.user?.username || '-' }}</span>
                  <span class="pill" :class="auth.isAdmin ? 'pill-primary' : 'pill-neutral'">
                    {{ auth.isAdmin ? '管理员' : '员工' }}
                  </span>
                </div>
              </div>
            </div>
          </el-tooltip>
          <el-tooltip content="退出登录" placement="right" :disabled="!collapsed" :show-after="200">
            <button
              class="w-full mt-0.5 px-2 py-1.5 text-[13px] rounded-md transition-colors flex items-center gap-2 hover:bg-[#fdf2f2]"
              style="color: var(--color-muted)"
              @click="handleLogout"
            >
              <el-icon class="flex-shrink-0 text-[15px]"><SwitchButton /></el-icon>
              <span class="whitespace-nowrap" :class="collapsed ? 'hidden' : ''">退出登录</span>
            </button>
          </el-tooltip>
        </template>
        <!-- 未登录：打开登录弹窗 -->
        <template v-else>
          <el-tooltip content="登录" placement="right" :disabled="!collapsed" :show-after="200">
            <button
              class="w-full flex items-center gap-2 px-2 py-1.5 rounded-md text-[13px] transition-colors hover:bg-[#f7f8fa]"
              style="color: var(--color-text-secondary)"
              @click="openLoginDialog"
            >
              <el-icon class="flex-shrink-0 text-[15px]"><User /></el-icon>
              <span class="whitespace-nowrap" :class="collapsed ? 'hidden' : ''">登录</span>
            </button>
          </el-tooltip>
        </template>
      </div>
    </aside>

    <!-- 主内容区 -->
    <div class="flex-1 flex flex-col overflow-hidden min-w-0">
      <!-- 顶部栏：当前页面标题 + 日期 -->
      <header
        class="h-12 flex items-center justify-between px-6 flex-shrink-0 bg-white"
        style="border-bottom: 1px solid var(--color-border)"
      >
        <div class="flex items-center gap-2.5 min-w-0">
          <button
            class="p-1 -ml-1 rounded hover:bg-[#f7f8fa] transition-colors"
            style="color: var(--color-muted)"
            @click="collapsed = !collapsed"
          >
            <el-icon size="16">
              <Fold v-if="!collapsed" />
              <Expand v-else />
            </el-icon>
          </button>
          <span class="text-[13px] font-semibold truncate" style="color: var(--color-text)">
            {{ route.meta?.title || '' }}
          </span>
        </div>
        <div class="flex items-center gap-3 text-xs" style="color: var(--color-faint)">
          <template v-if="!auth.isLoggedIn">
            <span>未登录 · 当前仅可查看排班</span>
            <button
              class="px-2 py-0.5 rounded-md text-xs transition-colors hover:bg-[#f7f8fa]"
              style="color: var(--color-primary); border: 1px solid var(--color-border-strong)"
              @click="openLoginDialog"
            >登录</button>
          </template>
          <span class="num">{{ new Date().toLocaleDateString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric', weekday: 'long' }) }}</span>
        </div>
      </header>

      <!-- 路由出口 -->
      <main class="flex-1 overflow-auto" style="scrollbar-gutter: stable">
        <router-view v-slot="{ Component }">
          <transition name="fade-slide" mode="out-in">
            <component :is="Component" />
          </transition>
        </router-view>
      </main>
    </div>

    <!-- 登录弹窗 -->
    <el-dialog v-model="auth.loginDialogVisible" title="登录" width="380px">
      <form @submit.prevent="handleLogin" class="space-y-3.5">
        <div>
          <label class="block text-xs font-medium mb-1.5" style="color: var(--color-text-secondary)">用户名</label>
          <el-input v-model="loginForm.username" placeholder="请输入用户名" />
        </div>
        <div>
          <label class="block text-xs font-medium mb-1.5" style="color: var(--color-text-secondary)">密码</label>
          <el-input
            v-model="loginForm.password"
            type="password"
            placeholder="请输入密码"
            show-password
            @keyup.enter="handleLogin"
          />
        </div>
        <button
          type="submit"
          class="w-full btn-primary py-2"
          :disabled="loginLoading"
        >
          <span v-if="loginLoading" class="inline-block w-3.5 h-3.5 border-2 border-white/30 border-t-white rounded-full animate-spin"></span>
          {{ loginLoading ? '登录中...' : '登录' }}
        </button>
      </form>
      <div class="mt-3 text-xs text-center" style="color: var(--color-faint)">
        管理员账号可编辑排班与配置；员工账号可只读查看排班、人员与规则，以及本人值班
      </div>
    </el-dialog>

    <!-- 修改密码弹窗 -->
    <el-dialog v-model="pwdDialogVisible" title="修改密码" width="380px">
      <el-form label-position="top">
        <el-form-item label="旧密码">
          <el-input v-model="pwdForm.old" type="password" show-password />
        </el-form-item>
        <el-form-item label="新密码">
          <el-input v-model="pwdForm.new" type="password" show-password />
        </el-form-item>
        <el-form-item label="确认密码">
          <el-input v-model="pwdForm.confirm" type="password" show-password />
        </el-form-item>
      </el-form>
      <template #footer>
        <button class="btn-ghost" @click="pwdDialogVisible = false">取消</button>
        <button class="btn-primary ml-2" @click="handleChangePassword">确认</button>
      </template>
    </el-dialog>
  </div>
</template>
