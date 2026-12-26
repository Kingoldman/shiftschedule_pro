<script setup>
// 操作日志（操作审计）
//
// 数据来自后端 AuditLog：组/员工的增删改与排序、排班的生成与保存、日期设置、
// 登录登出等关键写操作都会留一条，带操作人。
// 此前这些记录只写不读，人员变动日志被塞进每月排班快照里代劳，
// 既语义错位又随月份越堆越多；现在统一在这里按时间线查看。
import { ref, onMounted } from 'vue'
import dayjs from 'dayjs'
import { auditApi } from '@/api/audit'

const loading = ref(false)
const items = ref([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(50)

const facets = ref({ actions: [], target_types: [], actors: [] })

// 默认看最近 30 天：操作日志是「查近期发生了什么」，不是「翻全量历史」
const dateRange = ref([dayjs().subtract(29, 'day').format('YYYY-MM-DD'), dayjs().format('YYYY-MM-DD')])
const action = ref('')
const targetType = ref('')
const actor = ref('')
const keyword = ref('')

// 动作与对象的展示名必须齐全：库里实际出现过的 action/target_type 都在下面，
// 之前漏了 *_track、account_创建/修改、unseal_damaged、track、employee_account，
// 下拉和表格里就直接漏出英文原值（用户反馈「动作、对象里那几个英文要中文」）。
const ACTION_META = {
  create: { label: '新增', cls: 'pill-success' },
  update: { label: '修改', cls: 'pill-primary' },
  delete: { label: '删除', cls: 'pill-danger' },
  import: { label: '导入', cls: 'pill-info' },
  import_overwrite: { label: '覆盖导入', cls: 'pill-info' },
  sort: { label: '排序', cls: 'pill-neutral' },
  lock: { label: '锁定', cls: 'pill-warning' },
  unlock: { label: '解锁', cls: 'pill-warning' },
  login: { label: '登录', cls: 'pill-neutral' },
  logout: { label: '登出', cls: 'pill-neutral' },
  change_password: { label: '修改密码', cls: 'pill-primary' },
  step_up_issued: { label: '二次验证', cls: 'pill-warning' },
  create_track: { label: '新增条线', cls: 'pill-success' },
  update_track: { label: '修改条线', cls: 'pill-primary' },
  delete_track: { label: '删除条线', cls: 'pill-danger' },
  set_groups: { label: '调整条线组', cls: 'pill-primary' },
  unseal_damaged: { label: '解除封印', cls: 'pill-warning' },
  restore: { label: '恢复', cls: 'pill-info' },
  purge: { label: '彻底删除', cls: 'pill-danger' },
  // 员工自助账号（历史数据里后缀是中文，兼容英文写法）
  'account_创建': { label: '开通账号', cls: 'pill-success' },
  'account_修改': { label: '修改账号', cls: 'pill-primary' },
  account_create: { label: '开通账号', cls: 'pill-success' },
  account_update: { label: '修改账号', cls: 'pill-primary' },
  account_delete: { label: '注销账号', cls: 'pill-danger' },
  'account_删除': { label: '注销账号', cls: 'pill-danger' },
}

const TARGET_META = {
  group: '值班组',
  employee: '员工',
  employee_account: '员工账号',
  account: '员工账号',
  schedule: '排班',
  day_info: '日期设置',
  auth: '管理员账号',
  rule: '排班规则',
  track: '条线',
  step_up: '二次验证',
}

// 兜底：已知前缀/后缀做拼装，避免以后新增动作又漏出英文
function actionMeta(a) {
  if (ACTION_META[a]) return ACTION_META[a]
  if (a && a.startsWith('account_')) {
    const verb = a.slice('account_'.length)
    const map = {
      '创建': '开通账号', create: '开通账号',
      '修改': '修改账号', update: '修改账号',
      '删除': '注销账号', delete: '注销账号',
    }
    return { label: map[verb] || '账号操作', cls: 'pill-primary' }
  }
  if (a && a.startsWith('create_')) return { label: '新增', cls: 'pill-success' }
  if (a && a.startsWith('update_')) return { label: '修改', cls: 'pill-primary' }
  if (a && a.startsWith('delete_')) return { label: '删除', cls: 'pill-danger' }
  return { label: '其他操作', cls: 'pill-neutral' }
}

// 对象名按动作/描述校正：
// 旧数据的规则版本操作曾记在 target_type='track' 下，需要结合动作与描述区分「排班规则」和「条线」。
function targetLabel(t, action, detail) {
  if (t === 'track' && ['create', 'update', 'delete', 'lock', 'unlock'].includes(action)) {
    if (action === 'update') return detail && detail.includes('序列变更') ? '条线' : '排班规则'
    return '排班规则'
  }
  if (TARGET_META[t]) return TARGET_META[t]
  if (t && t.startsWith('employee_account')) return '员工账号'
  if (t && t.startsWith('track')) return '条线'
  return '其他对象'
}

// 后端时间戳来自 SQLite 的 CURRENT_TIMESTAMP，是 UTC 且不带时区后缀。
// 直接丢给 dayjs 会被当成本地时间，显示比实际早 8 小时，所以这里补上 Z 再转本地。
function fmtTime(iso) {
  if (!iso) return '-'
  const hasTz = iso.endsWith('Z') || /[+-]\d{2}:?\d{2}$/.test(iso)
  return dayjs(hasTz ? iso : `${iso}Z`).format('YYYY-MM-DD HH:mm:ss')
}

async function loadFacets() {
  try {
    facets.value = await auditApi.facets()
  } catch (e) {
    console.error('筛选项加载失败:', e)
  }
}

async function load() {
  loading.value = true
  try {
    const params = { page: page.value, page_size: pageSize.value }
    if (dateRange.value?.length === 2) {
      params.start_date = dateRange.value[0]
      params.end_date = dateRange.value[1]
    }
    if (action.value) params.action = action.value
    if (targetType.value) params.target_type = targetType.value
    if (actor.value) params.actor = actor.value
    if (keyword.value.trim()) params.keyword = keyword.value.trim()
    const res = await auditApi.list(params)
    items.value = res.items || []
    total.value = res.total || 0
  } catch (e) {
    console.error('操作日志加载失败:', e)
    items.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

function resetFilters() {
  dateRange.value = [dayjs().subtract(29, 'day').format('YYYY-MM-DD'), dayjs().format('YYYY-MM-DD')]
  action.value = ''
  targetType.value = ''
  actor.value = ''
  keyword.value = ''
  page.value = 1
  load()
}

function onFilterChange() {
  page.value = 1
  load()
}

function onPageChange(p) {
  page.value = p
  load()
}

onMounted(() => {
  loadFacets()
  load()
})
</script>

<template>
  <div class="page">
    <div class="page-head">
      <div>
        <h1 class="page-title">操作日志</h1>
        <p class="page-desc">管理员的全部关键操作留档：谁、在什么时候、做了什么（含登录、增删改、排序、锁定/解锁等）</p>
      </div>
      <button class="btn-ghost" @click="load">
        <el-icon><Refresh /></el-icon>刷新
      </button>
    </div>

    <!-- 筛选 -->
    <div class="toolbar">
      <span class="toolbar-label">时间</span>
      <el-date-picker
        v-model="dateRange"
        type="daterange"
        value-format="YYYY-MM-DD"
        range-separator="至"
        start-placeholder="起始日期"
        end-placeholder="结束日期"
        :clearable="false"
        style="width: 240px"
        @change="onFilterChange"
      />

      <span class="toolbar-label ml-2">动作</span>
      <el-select v-model="action" placeholder="全部" clearable style="width: 110px" @change="onFilterChange">
        <el-option v-for="a in facets.actions" :key="a" :label="actionMeta(a).label" :value="a" />
      </el-select>

      <span class="toolbar-label ml-2">对象</span>
      <el-select v-model="targetType" placeholder="全部" clearable style="width: 120px" @change="onFilterChange">
        <el-option v-for="t in facets.target_types" :key="t" :label="targetLabel(t)" :value="t" />
      </el-select>

      <span class="toolbar-label ml-2">操作人</span>
      <!-- 账号多，下拉难选：改为输入关键词模糊筛选（后端 actor LIKE），回车或清空即生效 -->
      <el-input
        v-model="actor"
        placeholder="输入操作人筛选"
        clearable
        style="width: 140px"
        @keyup.enter="onFilterChange"
        @clear="onFilterChange"
      />

      <el-input
        v-model="keyword"
        placeholder="搜索描述 / 对象标识"
        clearable
        style="width: 200px"
        @keyup.enter="onFilterChange"
        @clear="onFilterChange"
      />

      <button class="btn-ghost ml-auto" @click="resetFilters">重置</button>
    </div>

    <div class="card">
      <div
        class="flex items-center justify-between gap-3 px-3.5 py-2.5"
        style="border-bottom: 1px solid var(--color-border)"
      >
        <div class="section-title">
          记录
          <span class="num text-xs font-normal ml-1" style="color: var(--color-faint)">{{ total }}</span>
        </div>
        <span class="text-xs" style="color: var(--color-faint)">按时间倒序</span>
      </div>

      <el-table :data="items" v-loading="loading" style="width: 100%" max-height="600" :border="false">
        <el-table-column label="时间" width="180">
          <template #default="{ row }">
            <span class="num text-[13px] whitespace-nowrap" style="color: var(--color-text-secondary)">{{ fmtTime(row.created_at) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="操作人" width="110">
          <template #default="{ row }">
            <span class="text-[13px]">{{ row.actor || '-' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="动作" width="90" align="center">
          <template #default="{ row }">
            <span class="pill" :class="actionMeta(row.action).cls">{{ actionMeta(row.action).label }}</span>
          </template>
        </el-table-column>
        <el-table-column label="对象" width="130">
          <template #default="{ row }">
            <span class="text-[13px]" style="color: var(--color-text-secondary)">{{ targetLabel(row.target_type, row.action, row.detail) }}</span>
            <span v-if="row.target_id" class="num text-xs ml-1" style="color: var(--color-faint)">{{ row.target_id }}</span>
          </template>
        </el-table-column>
        <el-table-column label="描述" min-width="260">
          <template #default="{ row }">
            <span class="text-[13px]" style="color: var(--color-text)">{{ row.detail || '-' }}</span>
          </template>
        </el-table-column>
      </el-table>

      <div
        v-if="!loading && items.length === 0"
        class="py-14 text-center text-[13px]"
        style="color: var(--color-faint)"
      >
        该条件下没有操作日志
      </div>

      <div
        v-if="total > pageSize"
        class="flex justify-end px-3.5 py-2.5"
        style="border-top: 1px solid var(--color-border)"
      >
        <el-pagination
          :current-page="page"
          :page-size="pageSize"
          :total="total"
          layout="prev, pager, next, total"
          @current-change="onPageChange"
        />
      </div>
    </div>
  </div>
</template>
