<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import dayjs from 'dayjs'
import * as XLSX from 'xlsx'
import { dayApi } from '@/api/day'
import { scheduleApi } from '@/api/schedule'
import { trackApi } from '@/api/staff'
import { useAuthStore } from '@/stores/auth'
import { useStaffStore } from '@/stores/staff'
import { parseDateStr } from '@/utils/format'
import { DAY_TYPE_META, dayTypeLabel } from '@/utils/dayTypes'
import { trackColor } from '@/utils/trackPalette'
import StepUpDialog from '@/components/StepUpDialog.vue'

const authStore = useAuthStore()
const staffStore = useStaffStore()
const router = useRouter()
// 仅管理员可编辑：未登录访客、已登录的员工账号都只能查看（写接口后端会返回 401/403）
// 注意 authStore.role 在未登录时默认返回 'admin'，所以必须同时判断 isLoggedIn
const canEdit = computed(() => authStore.canEdit)

const currentMonth = ref(dayjs())
// 最早有数据的月份（YYYY-MM），由后端按已保存排班/最早日期配置动态计算，不在前端写死
const earliestMonth = ref('')
const monthPickerValue = computed({
  get: () => currentMonth.value.toDate(),
  set: (d) => {
    if (!d) return
    const picked = dayjs(d)
    if (earliestMonth.value && picked.format('YYYY-MM') < earliestMonth.value) {
      ElMessage.warning(`最早只能查看 ${earliestMonth.value} 及之后的月份`)
      return
    }
    currentMonth.value = picked
  }
})
const isAtEarliestMonth = computed(
  () => !!earliestMonth.value && currentMonth.value.format('YYYY-MM') <= earliestMonth.value
)
function isDisabledMonth(d) {
  if (!earliestMonth.value) return false
  return dayjs(d).format('YYYY-MM') < earliestMonth.value
}
async function loadMonthBounds() {
  try {
    const res = await scheduleApi.monthBounds()
    earliestMonth.value = res?.earliest_month || ''
    if (earliestMonth.value && currentMonth.value.format('YYYY-MM') < earliestMonth.value) {
      currentMonth.value = dayjs(earliestMonth.value + '-01')
    }
  } catch {
    earliestMonth.value = ''
  }
}
const groups = ref([])
const groupMembers = ref({})
const days = ref([])
const schedule = ref([])
const savedSchedule = ref(null) // 后端保存的排班记录（null=未保存）
const loading = ref(false)
const activeSelectDate = ref(null)
const isLocked = ref(false)
const snapshotVisible = ref(false)
const snapshotData = ref(null)

// 三态标记：saved / preview / dirty
// saved: 已保存到数据库  preview: 自动预览(未保存)  dirty: 有未保存改动
const scheduleState = computed(() => {
  if (hasChange.value) return 'dirty'
  if (savedSchedule.value) return 'saved'
  return 'preview'
})
const hasChange = ref(false)

const CACHE_KEY = 'shift_schedule_cache'
const SCHEDULE_CACHE_TTL = 3 * 60 * 1000 // 3 分钟有效期
function getCacheMap() {
  try {
    return new Map(JSON.parse(localStorage.getItem(CACHE_KEY) || '[]'))
  } catch { return new Map() }
}
function saveCacheMap(map) {
  try {
    const entries = [...map.entries()]
    if (entries.length > 6) entries.splice(0, entries.length - 6)
    localStorage.setItem(CACHE_KEY, JSON.stringify(entries))
  } catch {}
}

const startGroupId = ref(null)

// ===== 规则版本（按生效月动态读取，前端不硬编码规则信息） =====
// rules：全部规则版本（含条线、负责日期性质）；trackStarts：条线规则每条线选定的起始组
const rules = ref([])
const trackStarts = ref({})
// 当前预览实际使用的起始组快照：用于判断用户是否改了起始组但还没重新生成预览
const previewStarts = ref({})
const needsManualTrack = ref(false)
// 起始组变更后必须重新生成预览，避免直接保存旧预览导致顺序与所选起始组不一致
const startSelectionChanged = computed(() => {
  if (!isTrackRule.value) return false
  const tracks = requiredTracks.value || []
  return tracks.some((t) => (trackStarts.value[t.id] ?? null) !== (previewStarts.value[t.id] ?? null))
})

function normalizeRulePlan(r) {
  const plan = {}
  if (r?.coverage_plan && typeof r.coverage_plan === 'object') {
    for (const dt of DAY_TYPE_META) {
      plan[dt.value] = {}
      const cells = r.coverage_plan[dt.value]
      if (!cells || typeof cells !== 'object') continue
      for (const [code, val] of Object.entries(cells)) {
        if (val === 'off' || Number.isInteger(val)) plan[dt.value][code] = val
      }
    }
    return plan
  }
  // 兼容旧响应：从条线 coverages 派生计划（与后端迁移同口径）
  for (const dt of DAY_TYPE_META) plan[dt.value] = {}
  if (r?.kind === 'track_based') {
    for (const t of r.tracks || []) {
      for (const [dt, codes] of Object.entries(t.coverages || {})) {
        if (!plan[dt]) plan[dt] = {}
        for (const code of codes || []) {
          if (!(code in plan[dt])) plan[dt][code] = t.id
        }
      }
    }
  }
  return plan
}

async function loadRules() {
  try {
    const list = await trackApi.listRules()
    rules.value = (list || []).map((r) => {
      const tracks = (r.tracks || []).map((t) => ({
        ...t,
        coverages: t.coverages || {},
        groups: t.groups || [],
      }))
      const normalized = { ...r, tracks }
      return {
        ...normalized,
        slots: (r.slots || []).map((s) => ({ code: s.code, name: s.name })),
        coverage_plan: normalizeRulePlan(normalized),
        coverage_warnings: Array.isArray(r.coverage_warnings) ? r.coverage_warnings : [],
      }
    })
  } catch {
    rules.value = []
  }
}

// 当前月份适用的规则版本：生效月不晚于当前月的最近版本（与后端一致）
const applicableRule = computed(() => {
  if (!rules.value.length) return null
  const y = currentMonth.value.year()
  const m = currentMonth.value.month() + 1
  const key = `${y}-${String(m).padStart(2, '0')}`
  const sorted = [...rules.value].sort((a, b) => {
    if (a.effective_from !== b.effective_from) return a.effective_from < b.effective_from ? -1 : 1
    return a.id - b.id
  })
  let found = sorted[0]
  for (const r of sorted) {
    if (r.effective_from <= key) found = r
  }
  return found
})

const isTrackRule = computed(() => applicableRule.value?.kind === 'track_based')


function trackHasCoverage(t) {
  return Object.values(t?.coverages || {}).some((codes) => Array.isArray(codes) && codes.length > 0)
}

// 当前规则版本中真正参与值班的条线（覆盖矩阵至少有一个时段）
const requiredTracks = computed(() =>
  (applicableRule.value?.tracks || []).filter(trackHasCoverage)
)

// 条线负责范围提示：按日期性质展示「全天」或各时段名称
function trackCoverageHint(t) {
  const rule = applicableRule.value
  const slots = rule?.slots || []
  const allCodes = slots.map((s) => s.code)
  const slotNames = Object.fromEntries(slots.map((s) => [s.code, s.name]))
  const cov = t.coverages || {}
  const parts = []
  for (const dt of DAY_TYPE_META) {
    const codes = cov[dt.value] || []
    if (!codes.length) continue
    const ordered = allCodes.filter((c) => codes.includes(c))
    const full = allCodes.length > 0 && ordered.length === allCodes.length
    const label = full ? '全天' : ordered.map((c) => slotNames[c] || c).join('+')
    parts.push(`${dt.label}·${label}`)
  }
  return parts.length ? `（${parts.join('，')}）` : '（未分配负责范围）'
}

// 读取覆盖计划某格归属条线：条线ID / "off"（无需值班）/ null（未安排或引用失效）
function planValue(rule, dayType, slotCode) {
  return rule?.coverage_plan?.[dayType]?.[slotCode]
}

function rulePlanOwner(rule, dayType, slotCode) {
  const val = planValue(rule, dayType, slotCode)
  if (!Number.isInteger(val)) return null
  return (rule?.tracks || []).find((t) => t.id === val) || null
}

// 某日期性质下真正需要值班的时段（已归属有效条线；off/未安排被跳过）
function plannedSlotsForDayType(dayType, rule = applicableRule.value) {
  if (!rule || rule.kind !== 'track_based') return []
  const result = []
  for (const slot of rule.slots || []) {
    const owner = rulePlanOwner(rule, dayType, slot.code)
    if (owner) result.push({ slot, track: owner })
  }
  return result
}

// 未安排只做提醒，不阻止保存与生成
const ruleCoverageWarnings = computed(() => {
  const rule = applicableRule.value
  if (!rule || rule.kind !== 'track_based') return []
  if (Array.isArray(rule.coverage_warnings) && rule.coverage_warnings.length) {
    return rule.coverage_warnings
  }
  const warnings = []
  for (const dt of DAY_TYPE_META) {
    for (const slot of rule.slots || []) {
      const val = planValue(rule, dt.value, slot.code)
      if (val === 'off') continue
      if (rulePlanOwner(rule, dt.value, slot.code)) continue
      warnings.push({
        day_type: dt.value,
        day_type_label: dt.label,
        slot_code: slot.code,
        slot_name: slot.name,
        message: `${dt.label} · ${slot.name} 未安排（生成时留空）`,
      })
    }
  }
  return warnings
})

function groupMemberCount(gid) {
  return staffStore.employees.filter((e) => e.group_id === gid && e.state === 1).length
}

// 旧单线规则已锁定的记录永久封印（损坏解封的除外：未锁定即可重排）
const isSealed = computed(() => {
  const s = savedSchedule.value
  if (!s) return false
  const rule = rules.value.find((r) => r.code === s.rule_version)
  if (rule) return rule.kind !== 'track_based' && !!s.locked
  return !isTrackRule.value && !!s.locked
})

// ===== 快照（冻结）组信息 =====
// 排班保存时会把当时的组名、排序、组内人员一并存进 group_snapshot。
// 已保存月份必须按快照显示：事后人员调组、离职、组被删除或改序，
// 都不该改写历史月份的画面——否则「第 1 组当年是 A/B/C，现在是 A/B」
// 就会把历史排班显示成现在的人员，统计与回溯全部失真。
const snapshotGroups = computed(() => {
  const snap = savedSchedule.value?.group_snapshot
  if (!snap?.groups?.length) return []
  return snap.groups.map((g) => ({
    id: g.id,
    name: g.name,
    order_id: g.order_id,
    employees: (g.employees || [])
      .filter((e) => e.state === 1)
      .map((e) => ({ id: e.id, name: e.name })),
    fromSnapshot: true,
  }))
})

const snapshotGroupMap = computed(() =>
  Object.fromEntries(snapshotGroups.value.map((g) => [g.id, g]))
)

// 当前组（统一成与快照相同的结构，方便复用同一套渲染逻辑）
const currentGroups = computed(() =>
  groups.value.map((g) => ({
    id: g.id,
    name: g.name,
    order_id: g.order_id,
    employees: staffStore.employees
      .filter((e) => e.group_id === g.id && e.state === 1)
      .sort((a, b) => a.order_id - b.order_id)
      .map((e) => ({ id: e.id, name: e.name })),
    fromSnapshot: false,
  }))
)

// 展示/选择用的组列表：已保存月份以快照为准，未保存月份用当前组
const displayGroups = computed(() => {
  if (snapshotGroups.value.length === 0) return currentGroups.value
  const snapIds = new Set(snapshotGroups.value.map((g) => g.id))
  return [
    ...snapshotGroups.value,
    ...currentGroups.value.filter((g) => !snapIds.has(g.id)),
  ].sort((a, b) => a.order_id - b.order_id)
})

// 组是否已从人员管理中删除（快照里有、当前没有）
function isGroupAlive(g) {
  return groups.value.some((x) => x.id === g.id)
}

// 还原已保存月份的起始组
// 以前起始组只留在内存里：保存后切走再回来，startGroupId 被重置为 null，
// 而这时又不会走 auto_preview（已有保存记录），于是回退到 groups[0]，
// 所有已保存月份都显示成「第 1 组」。现在起始组随排班一起落库，
// 老记录没有该字段时按第一个值班日所在的组反推。
// 校验基准用 displayGroups：已保存月份里即便组后来被删除，
// 快照中仍能查到，不会掉回「第 1 组」。
function restoreStartGroup() {
  const valid = (id) => id != null && displayGroups.value.some(g => g.id === id)
  if (valid(startGroupId.value)) return
  const saved = savedSchedule.value
  let gid = saved?.start_group_id ?? null
  if (!valid(gid)) gid = saved?.schedule_json?.[0]?.group_id ?? null
  if (!valid(gid)) {
    gid = displayGroups.value[0]?.id ?? groups.value[0]?.id ?? null
  }
  startGroupId.value = gid
}

// 条线规则已保存月份：用当月每条线第一个值班项的组还原起始组，
// 让起始组下拉在锁定/解锁后都能准确回显（而不是显示占位符）
function restoreTrackStartsFromSaved() {
  if (!isTrackRule.value || !savedSchedule.value) return
  const items = savedSchedule.value.schedule_json || []
  const next = {}
  for (const t of requiredTracks.value) {
    const first = items.find((x) => x.track_id === t.id)
    next[t.id] = first?.group_id ?? null
  }
  trackStarts.value = next
  previewStarts.value = { ...next }
}

const dayTypeOptions = DAY_TYPE_META

// 已封印历史月份：默认只读；管理员完成二次验证后仅本次可临时修改（导入/手动调整 + 保存）
const sealedStepUpVisible = ref(false)
const sealedEditAllowed = ref(false)
const sealedEditToken = ref('')

function openSealedStepUp() {
  if (!canEdit.value || !isSealed.value) return
  sealedStepUpVisible.value = true
}

function onSealedStepUpVerified(payload) {
  sealedEditToken.value = payload.token
  sealedEditAllowed.value = true
  ElMessage.success('二次验证通过：本次可临时修改并保存一次，保存后自动恢复封印')
}

function resetSealedEdit() {
  sealedEditAllowed.value = false
  sealedEditToken.value = ''
}

async function exitSealedEdit() {
  if (hasChange.value) {
    try {
      await ElMessageBox.confirm('放弃本次临时修改的未保存改动？', '退出临时修改', { type: 'warning' })
    } catch {
      return
    }
  }
  resetSealedEdit()
  await loadData(true)
}

const canModify = computed(() => canEdit.value && (!isLocked.value || (isSealed.value && sealedEditAllowed.value)))

async function loadData(forceRefresh = false) {
  loading.value = true
  hasChange.value = false
  previewStarts.value = {}
  if (!forceRefresh) trackStarts.value = {}
  try {
    const y = currentMonth.value.year()
    const m = currentMonth.value.month() + 1
    const cacheKey = `${y}-${m}`

    // 每次切换月份时重置起始组，让 auto_preview 接口推断正确的起始组
    if (!forceRefresh) {
      startGroupId.value = null
      const cacheMap = getCacheMap()
      if (cacheMap.has(cacheKey)) {
        const cached = cacheMap.get(cacheKey)
        // TTL 检查：超过有效期则丢弃缓存，重新请求
        if (cached.ts && Date.now() - cached.ts < SCHEDULE_CACHE_TTL) {
          await staffStore.loadAll()
          groups.value = staffStore.groups
          groupMembers.value = staffStore.groupMembersMap
          days.value = cached.days
          savedSchedule.value = cached.savedSchedule
          isLocked.value = cached.savedSchedule?.locked || false
          if (cached.savedSchedule) {
            schedule.value = JSON.parse(JSON.stringify(cached.savedSchedule.schedule_json))
          } else {
            await autoPreviewSchedule(y, m)
          }
          restoreStartGroup()
          restoreTrackStartsFromSaved()
          return
        }
        // 缓存过期，清除旧条目
        cacheMap.delete(cacheKey)
        saveCacheMap(cacheMap)
      }
    }

    await staffStore.loadAll()
    groups.value = staffStore.groups
    groupMembers.value = staffStore.groupMembersMap

    const [d, s] = await Promise.all([
      dayApi.listByMonth(y, m),
      scheduleApi.get(y, m),
    ])
    days.value = d
    savedSchedule.value = s
    isLocked.value = s?.locked || false
    if (s) {
      schedule.value = JSON.parse(JSON.stringify(s.schedule_json))
    } else {
      await autoPreviewSchedule(y, m)
    }
    restoreStartGroup()
    restoreTrackStartsFromSaved()

    const cacheMap = getCacheMap()
    cacheMap.set(cacheKey, { days: d, savedSchedule: s, ts: Date.now() })
    saveCacheMap(cacheMap)
  } finally {
    loading.value = false
  }
}

async function autoPreviewSchedule(year, month) {
  if (groups.value.length === 0) {
    schedule.value = []
    previewStarts.value = {}
    needsManualTrack.value = false
    return
  }
  try {
    const result = await scheduleApi.autoPreview(year, month)
    if ('needs_manual' in result) {
      // 条线规则预览：needs_manual=true 表示游标无法续接/线未配置，
      // 需要用户为每条线手动选起始组后点「生成排班」
      trackStarts.value = {}
      for (const t of requiredTracks.value) {
        trackStarts.value[t.id] = result.track_starts?.[t.id] ?? null
      }
      previewStarts.value = { ...trackStarts.value }
      needsManualTrack.value = result.needs_manual
      schedule.value = result.needs_manual ? [] : (result.schedule || [])
    } else {
      needsManualTrack.value = false
      schedule.value = result.schedule || []
      if (result.start_group_id) {
        startGroupId.value = result.start_group_id
      }
    }
    hasChange.value = false
  } catch {
    schedule.value = []
  }
}

onMounted(async () => {
  await loadRules()
  await loadMonthBounds()
  await loadData()
})
// 注意：不能直接 watch(currentMonth, loadData)，因为 watch 回调签名是 (newVal, oldVal)，
// loadData 的 forceRefresh 参数会被误传为 dayjs 对象（truthy），导致缓存逻辑被跳过
watch(currentMonth, () => {
  // 切换月份即放弃未使用的二次验证授权，凭证不跨月使用
  resetSealedEdit()
  loadData()
})

// 对比当前组/人员与快照的差异
function detectSnapshotDiff() {
  if (!savedSchedule.value?.group_snapshot) return null
  const snap = savedSchedule.value.group_snapshot
  const snapGroups = snap.groups || []
  const curGroups = groups.value

  const diffs = []
  const snapGroupMap = Object.fromEntries(snapGroups.map(g => [g.id, g]))
  const curGroupMap = Object.fromEntries(curGroups.map(g => [g.id, g]))

  // 检查组变化
  for (const g of curGroups) {
    if (!snapGroupMap[g.id]) {
      diffs.push(`新增组「${g.name}」`)
    } else {
      const snapG = snapGroupMap[g.id]
      // 组名变更
      if (snapG.name !== g.name) {
        diffs.push(`「${snapG.name}」更名为「${g.name}」`)
      }
      // 组排序变更
      if (snapG.order_id !== g.order_id) {
        diffs.push(`「${g.name}」排序从 ${snapG.order_id} 变为 ${g.order_id}`)
      }
      // 人员变化
      const snapEmps = (snapG.employees || []).map(e => e.name).join(',')
      const curEmps = staffStore.employees
        .filter(e => e.group_id === g.id && e.state === 1)
        .map(e => e.name).join(',')
      if (snapEmps !== curEmps) {
        diffs.push(`「${g.name}」人员有变化`)
      }
    }
  }
  for (const g of snapGroups) {
    if (!curGroupMap[g.id]) {
      diffs.push(`删除组「${g.name}」`)
    }
  }

  // 检查不在任何组中的值班员工变化
  const snapUnassigned = (snapGroups.flatMap(g => g.employees || [])).filter(e => e.state === 1 && !e.group_id)
  const curUnassigned = staffStore.employees.filter(e => e.state === 1 && !e.group_id)
  if (snapUnassigned.length !== curUnassigned.length) {
    diffs.push(`未分组值班人员有变化`)
  }

  return diffs.length > 0 ? diffs : null
}

async function generateSchedule() {
  if (!canEdit.value) {
    ElMessage.warning('请先登录')
    return
  }
  if (isLocked.value) {
    ElMessage.warning('排班已锁定，请先解锁')
    return
  }
  if (isSealed.value) {
    ElMessage.warning('旧规则排班已永久锁定，不能重新生成')
    return
  }
  if (groups.value.length === 0) {
    ElMessage.warning('请先到「人员管理」创建值班组')
    return
  }
  if (isTrackRule.value) {
    // 覆盖计划允许部分安排/无需值班：未安排只提醒，不阻止生成
    const rule = applicableRule.value
    if (!rule?.slots?.length) {
      ElMessage.warning('规则版本未配置班次时段，请到「排班规则」页面配置')
      return
    }
    const lines = requiredTracks.value
    if (lines.length === 0) {
      ElMessage.info('当前规则的覆盖网格中没有归属条线的时段（均为无需值班或未安排），本月无需生成排班')
      return
    }
    const noGroups = lines.filter((t) => !t.groups?.length)
    if (noGroups.length > 0) {
      ElMessage.warning(`以下条线尚未选择组：${noGroups.map((t) => t.name).join('、')}`)
      return
    }
    const missing = lines.filter((t) => !trackStarts.value[t.id])
    if (missing.length > 0) {
      ElMessage.warning(`请为以下条线选择起始组：${missing.map((t) => t.name).join('、')}`)
      return
    }
  } else if (!startGroupId.value) {
    ElMessage.warning('请选择起始组')
    return
  }

  // 第一步：强制确认人员/组调整已完成
  try {
    await ElMessageBox.confirm(
      '请确认本月人员与组调整已完成，确认后开始生成排班。',
      '人员调整确认',
      { type: 'info', confirmButtonText: '已确认，生成排班', cancelButtonText: '取消' }
    )
  } catch {
    return
  }

  // 第二步：检查空组并提示（空组会自动跳过，但仍需告知用户）
  // 条线规则下空组由后端在各条线序列内自动跳过，同样提示
  const nonEmptyGroups = groups.value.filter(g => {
    const members = groupMembers.value[g.id] || []
    return members.length > 0
  })
  const emptyGroups = groups.value.filter(g => {
    const members = groupMembers.value[g.id] || []
    return members.length === 0
  })

  if (emptyGroups.length > 0) {
    const names = emptyGroups.map(g => `第${g.order_id}组「${g.name}」`).join('、')
    try {
      await ElMessageBox.confirm(
        `以下组没有值班人员，将自动跳过：\n${names}\n\n仅对有人员的组进行排班。`,
        '空组提示',
        { type: 'warning', confirmButtonText: '继续生成', cancelButtonText: '取消' }
      )
    } catch {
      return
    }
    // 如果起始组是空组，自动切换到第一个非空组（仅旧单线规则）
    if (!isTrackRule.value && emptyGroups.some(g => g.id === startGroupId.value)) {
      if (nonEmptyGroups.length > 0) {
        startGroupId.value = nonEmptyGroups[0].id
      } else {
        ElMessage.warning('没有有人员的组，无法排班')
        return
      }
    }
  }

  if (nonEmptyGroups.length === 0) {
    ElMessage.warning('没有有人员的组，无法排班')
    return
  }

  // 始终按整月全部日期生成（不再按日期性质筛选部分日期）
  const toArrange = days.value.map((d) => dayjs(d.date).format('YYYY-MM-DD'))
  if (toArrange.length === 0) {
    ElMessage.warning('当前月份没有可排班的日期')
    return
  }
  try {
    const y = currentMonth.value.year()
    const m = currentMonth.value.month() + 1
    const payload = {
      year: y, month: m,
      start_date: toArrange[0],
      days: toArrange,
    }
    if (isTrackRule.value) {
      payload.track_starts = { ...trackStarts.value }
    } else {
      payload.start_group_id = startGroupId.value
    }
    const result = await scheduleApi.generate(payload)
    schedule.value = [...result.schedule].sort((a, b) =>
      a.date < b.date ? -1 : a.date > b.date ? 1 : 0
    )
    // 记录生成预览时实际采用的起始组，之后若再改起始组需重新生成
    previewStarts.value = { ...trackStarts.value }
    needsManualTrack.value = false
    hasChange.value = true
    ElMessage.success(`已生成 ${result.schedule.length} 天排班预览`)
  } catch (e) { console.error('操作失败:', e) }
}

async function saveSchedule() {
  if (!canEdit.value) {
    ElMessage.warning('请先登录')
    return
  }
  const wasSealedEdit = isSealed.value && sealedEditAllowed.value
  if (isLocked.value && !wasSealedEdit) {
    ElMessage.warning(isSealed.value ? '旧规则排班已封印，请先点击「临时修改」完成管理员二次验证' : '排班已锁定，请先解锁')
    return
  }
  if (wasSealedEdit && !sealedEditToken.value) {
    ElMessage.warning('二次验证凭证已失效，请退出后重新验证')
    return
  }
  if (schedule.value.length === 0 && !(isTrackRule.value && hasChange.value)) {
    ElMessage.warning('暂无排班数据可保存')
    return
  }
  if (isTrackRule.value && startSelectionChanged.value) {
    ElMessage.warning('起始组已修改，请先点击「生成排班」重新生成预览后再保存')
    return
  }
  try {
    await ElMessageBox.confirm(
      wasSealedEdit
        ? '已通过管理员二次验证：保存后该月仍保持封印并写入审计，确认保存本次临时修改？'
        : '保存排班后将自动锁定，如需修改请先解锁。确认保存？',
      '保存确认',
      { type: 'warning' }
    )
    const y = currentMonth.value.year()
    const m = currentMonth.value.month() + 1
    // 带上读取时拿到的版本号：若期间被其他会话改过，后端返回 409，
    // 避免两个窗口互相静默覆盖
    await scheduleApi.save({
      year: y,
      month: m,
      schedule: schedule.value,
      // 旧单线规则起始组一起保存，否则再次进入界面时无法还原（条线规则游标由后端按数据计算）
      start_group_id: isTrackRule.value ? null : startGroupId.value,
      expected_version: savedSchedule.value?.version ?? null,
      // 已封印历史月份：携带一次性二次验证凭证，后端消耗后仍保持封印
      step_up_token: wasSealedEdit ? sealedEditToken.value : null,
    })
    if (wasSealedEdit) {
      resetSealedEdit()
      hasChange.value = false
      ElMessage.success('已临时修改已封印排班（保持封印并写入审计）')
    } else {
      // 保存后自动锁定
      await scheduleApi.lock(y, m)
      hasChange.value = false
      isLocked.value = true
      ElMessage.success('排班已保存并锁定')
    }
    const cacheKey = `${y}-${m}`
    const cacheMap = getCacheMap()
    cacheMap.delete(cacheKey)
    saveCacheMap(cacheMap)
    await loadData(true)
  } catch (e) {
    const status = e?.response?.status
    if (status === 409) {
      ElMessage.error('排班已被其他会话修改，已刷新为最新数据，请重新调整后再保存')
      await loadData(true)
    } else {
      console.error('操作失败:', e)
    }
  }
}

// 取消当月值班：删除数据库中的保存记录，恢复为自动预览
async function cancelSchedule() {
  if (!canEdit.value) return
  if (!savedSchedule.value) {
    ElMessage.info('当前月份未保存排班，无需取消')
    return
  }
  if (isLocked.value) {
    ElMessage.warning('排班已锁定，请先解锁后再取消')
    return
  }
  try {
    await ElMessageBox.confirm(
      '取消后将删除本月已保存的排班记录，恢复为按上月自动预览。确定取消？',
      '取消排班',
      { type: 'warning' }
    )
    const y = currentMonth.value.year()
    const m = currentMonth.value.month() + 1
    await scheduleApi.delete(y, m)
    ElMessage.success('已取消当月排班，恢复为自动预览')
    const cacheKey = `${y}-${m}`
    const cacheMap = getCacheMap()
    cacheMap.delete(cacheKey)
    saveCacheMap(cacheMap)
    await loadData(true)
  } catch {}
}

async function toggleLock() {
  if (!canEdit.value) return
  const y = currentMonth.value.year()
  const m = currentMonth.value.month() + 1
  try {
    if (isLocked.value) {
      await ElMessageBox.confirm('确定要解锁排班吗？解锁后可以修改。', '解锁确认', { type: 'warning' })
      await scheduleApi.unlock(y, m)
      isLocked.value = false
      ElMessage.success('排班已解锁')
    } else {
      await ElMessageBox.confirm('锁定后不可修改排班，确定要锁定吗？', '锁定确认', { type: 'warning' })
      await scheduleApi.lock(y, m)
      isLocked.value = true
      ElMessage.success('排班已锁定')
    }
    const cacheKey = `${y}-${m}`
    const cacheMap = getCacheMap()
    cacheMap.delete(cacheKey)
    saveCacheMap(cacheMap)
  } catch {}
}

function changeGroupForDay(item, groupId) {
  if (!canModify.value) return
  // 用展示列表（已保存月份=快照）取人员，保证"选到的组"和"写入的人员"一致，
  // 不会出现下拉显示 A/B/C、实际保存成 A/B 的情况
  const g = displayGroups.value.find((x) => x.id === groupId)
  if (!g) return
  item.group_id = groupId
  item.group_name = g.name
  item.employees = (g.employees || []).map(e => ({ id: e.id, name: e.name }))
  hasChange.value = true
}

function removeItem(item) {
  if (!canModify.value) return
  const idx = schedule.value.indexOf(item)
  if (idx >= 0) {
    schedule.value.splice(idx, 1)
    hasChange.value = true
  }
}

// 时段标签：无时段字段的旧数据 / 覆盖全部时段 → 全天
function slotLabel(item) {
  if (!item?.slot_codes || !item.slot_codes.length) return '全天'
  if (item.all_day) return '全天'
  if (item.slot_names && item.slot_names.length) return item.slot_names.join('+')
  const slots = applicableRule.value?.slots || []
  return item.slot_codes
    .map((code) => slots.find((s) => s.code === code)?.name || code)
    .join('+')
}
function slotTitle(item) {
  if (!item?.slot_codes || !item.slot_codes.length) return '旧数据无时段字段，按全天展示'
  if (item.all_day && item.slot_names?.length) return `全天：${item.slot_names.join('、')}`
  return `时段：${slotLabel(item)}`
}

function dayTypeClass(t) {
  return DAY_TYPE_META.find((o) => o.value === t)?.color || ''
}
function groupLabel(g) {
  const members = groupMembers.value[g.id] || []
  const names = members.length > 0 ? members.join('') : '空组'
  return `${g.order_id}. ${names}`
}

// 下拉选项标签：已保存月份用快照人员，未保存月份用当前人员
function groupOptionLabel(g) {
  const names = (g.employees || []).map((e) => e.name).join('、')
  const dead = g.fromSnapshot && !isGroupAlive(g) ? '（已撤销）' : ''
  return `第${g.order_id}组 ${names || '空组'}${dead}`
}

// 日格值班项所属条线在当前规则中的下标（无条线归属时为 -1）
function trackIndexOf(item) {
  if (!item?.track_id) return -1
  return (applicableRule.value?.tracks || []).findIndex((t) => t.id === item.track_id)
}

// 日格下拉选项：条线规则的值班项只能在本条线的组轮转序列里选
// （各线内部顺序独立，同一批人可分属多条线、序也不同）；
// 旧单线规则、或无条线归属的旧数据回退到全局组列表，兼容性最强。
// 统一返回 {g, seq} 包装结构（seq=null 表示无线内序号），模板按 o.g 取值。
function dayGroupOptions(item) {
  const wrap = (arr) => arr.map((g) => ({ g, seq: null }))
  if (!isTrackRule.value || !item?.track_id) return wrap(displayGroups.value)
  const track = (applicableRule.value?.tracks || []).find((t) => t.id === item.track_id)
  if (!track || !track.groups?.length) return wrap(displayGroups.value)
  const byId = new Map(displayGroups.value.map((g) => [g.id, g]))
  const opts = []
  // 选项按条线轮转顺序排列，并标注线内序号（全局组序在条线规则下不再代表轮转次序）
  track.groups.forEach((tg, i) => {
    const g = byId.get(tg.group_id)
    if (g) opts.push({ g, seq: i + 1 })
  })
  // 当前组已不在该条线序列中（规则后来改过/组已撤销）时兜底补上，避免下拉空白
  if (item.group_id && !opts.some((o) => o.g.id === item.group_id)) {
    const cur = byId.get(item.group_id)
    if (cur) opts.push({ g: cur, seq: null })
  }
  return opts.length ? opts : wrap(displayGroups.value)
}

function dayOptionLabel(o) {
  const base = groupOptionLabel(o.g)
  return o.seq ? `线内第${o.seq}位 · ${base}` : base
}

// 日历格里的组标签：只显示「第x组」（组名即成员拼接，与下面人员重复，不显示）
function cellGroupLabel(item) {
  const sg = snapshotGroupMap.value[item.group_id]
  if (sg) return `第${sg.order_id}组`
  const g = groups.value.find((x) => x.id === item.group_id)
  if (g) return `第${g.order_id}组`
  return item.group_name || '—'
}

// 日历格里的值班人员：取保存时冻结的人员；缺失时回退到快照成员
function cellEmployeeNames(item) {
  const names = (item.employees || []).map((e) => e.name).filter(Boolean)
  if (names.length > 0) return names.join('、')
  const sg = snapshotGroupMap.value[item.group_id]
  if (sg?.employees?.length) return sg.employees.map((e) => e.name).join('、')
  return '无成员'
}
function groupOrderIdLabel(groupId) {
  const g = groups.value.find(x => x.id === groupId)
  return g ? `第${g.order_id}组` : null
}

function viewSnapshot() {
  if (savedSchedule.value?.group_snapshot) {
    snapshotData.value = savedSchedule.value.group_snapshot
    snapshotVisible.value = true
  } else {
    ElMessage.info('该月暂无快照记录')
  }
}

function exportSnapshot() {
  if (!canEdit.value) {
    ElMessage.warning('请先登录后再导出')
    return
  }
  if (!snapshotData.value) return
  const snap = snapshotData.value
  const y = currentMonth.value.year()
  const m = currentMonth.value.month() + 1
  const title = `${y}年${m}月排班人员快照`

  // Sheet1: 人员配置
  const empRows = []
  for (const g of snap.groups || []) {
    for (const emp of g.employees || []) {
      empRows.push({
        '组序号': g.order_id,
        '组名': g.name,
        '姓名': emp.name,
        '值班状态': emp.state === 1 ? '值班' : '不值班',
        '组内排序': emp.order_id,
      })
    }
    if ((g.employees || []).length === 0) {
      empRows.push({
        '组序号': g.order_id,
        '组名': g.name,
        '姓名': '（空组）',
        '值班状态': '-',
        '组内排序': '-',
      })
    }
  }
  const ws1 = XLSX.utils.json_to_sheet(empRows)
  // 插入标题行
  XLSX.utils.sheet_add_aoa(ws1, [[title]], { origin: 'A1' })
  XLSX.utils.sheet_add_aoa(ws1, [Object.keys(empRows[0])], { origin: 'A2' })
  XLSX.utils.sheet_add_json(ws1, empRows, { origin: 'A3', skipHeader: true })
  ws1['!cols'] = [{ wch: 8 }, { wch: 12 }, { wch: 10 }, { wch: 10 }, { wch: 10 }]
  ws1['!merges'] = [{ s: { r: 0, c: 0 }, e: { r: 0, c: 4 } }]

  const wb = XLSX.utils.book_new()
  XLSX.utils.book_append_sheet(wb, ws1, '人员配置')

  // 操作日志已从快照移出：人员变动是全局时间线，由「操作日志」页统一查看，
  // 不再随某月快照重复携带（早期版本的快照里可能仍有 state_logs，这里不再读取）。

  const ts = dayjs().format('YYYYMMDDHHmmss')
  XLSX.writeFile(wb, `排班快照_${y}年${m}月_${ts}.xlsx`)
  ElMessage.info('正在导出，请在下载对话框中确认保存')
}

function prevMonth() {
  if (isAtEarliestMonth.value) {
    ElMessage.info(`已到最早有排班数据的月份（${earliestMonth.value}），不能继续往前`)
    return
  }
  if (hasChange.value) {
    ElMessageBox.confirm('当前有未保存的改动，切换月份将丢失。继续？', '提示', { type: 'warning' })
      .then(() => (currentMonth.value = currentMonth.value.subtract(1, 'month')))
      .catch(() => {})
  } else {
    currentMonth.value = currentMonth.value.subtract(1, 'month')
  }
}
function nextMonth() {
  if (hasChange.value) {
    ElMessageBox.confirm('当前有未保存的改动，切换月份将丢失。继续？', '提示', { type: 'warning' })
      .then(() => (currentMonth.value = currentMonth.value.add(1, 'month')))
      .catch(() => {})
  } else {
    currentMonth.value = currentMonth.value.add(1, 'month')
  }
}
function goToday() {
  if (hasChange.value) {
    ElMessageBox.confirm('当前有未保存的改动，切换月份将丢失。继续？', '提示', { type: 'warning' })
      .then(() => (currentMonth.value = dayjs()))
      .catch(() => {})
  } else {
    currentMonth.value = dayjs()
  }
}

// 日期性质 / 节假日名称：以「日期设置」为准，即使当天无需值班也能标出节假日
const dayInfoByDate = computed(() => {
  const m = new Map()
  for (const d of days.value) m.set(d.date, d)
  return m
})

const calendarCells = computed(() => {
  const start = currentMonth.value.startOf('month')
  const startDay = start.day()
  const leadingDays = startDay === 0 ? 6 : startDay - 1
  const daysInMonth = currentMonth.value.daysInMonth()
  const cells = []
  for (let i = 0; i < leadingDays; i++) {
    cells.push({ date: start.subtract(leadingDays - i, 'day'), inMonth: false, items: [] })
  }
  for (let i = 1; i <= daysInMonth; i++) {
    const d = currentMonth.value.date(i)
    const dateStr = d.format('YYYY-MM-DD')
    const items = schedule.value.filter((x) => x.date === dateStr)
    const info = dayInfoByDate.value.get(dateStr)
    cells.push({
      date: d,
      inMonth: true,
      items,
      dayType: info?.day_type || items[0]?.day_type || (d.day() === 0 || d.day() === 6 ? 'weekend' : 'workday'),
      holidayName: info?.remark || items[0]?.holiday_name || '',
    })
  }
  const remaining = 42 - cells.length
  for (let i = 1; i <= remaining; i++) {
    cells.push({ date: start.add(daysInMonth + i - 1, 'day'), inMonth: false, items: [] })
  }
  return cells
})

// ===== 日历格子视觉层级 =====
// 重点让「格子本身」好扫读：
// 1) 法定节假日 / 调休补班 / 周末 用整格极浅底色 + 日期颜色区分，一眼看到特殊日子；
// 2) 工作日不再挂「工作日」徽标，只有节假日名（红）与调休补班（琥珀）才显示徽标；
// 3) 条线不再用整块彩色标签，只留值班项左侧 2px 细色条 + 悬停提示，避免满屏蓝色标签。
function cellDayType(cell) {
  return cell.dayType || 'workday'
}
function cellTintClass(cell) {
  if (!cell.inMonth) return ''
  const t = cellDayType(cell)
  if (t === 'holiday') return 'cal-cell-holiday'
  if (t === 'vacation') return 'cal-cell-vacation'
  if (t === 'weekend') return 'cal-cell-weekend'
  return ''
}
function cellDateColor(cell) {
  if (!cell.inMonth) return '#cfd4dd'
  const t = cellDayType(cell)
  if (t === 'holiday') return '#b6333a'
  if (t === 'vacation') return '#ad6c1a'
  if (t === 'weekend') return '#335c96'
  return '#3f4652'
}
// 格子右上角徽标：只有特殊日子才显示，平常工作日不占位
function cellBadgeText(cell) {
  if (!cell.inMonth) return ''
  const t = cellDayType(cell)
  if (t === 'holiday') return cell.holidayName || '节假日'
  if (t === 'vacation') return '调休补班'
  return ''
}
function trackNameOf(item) {
  const idx = trackIndexOf(item)
  return idx >= 0 ? (applicableRule.value?.tracks?.[idx]?.name || '') : ''
}
// 值班项左侧细色条：用条线色标出归属，替代原来的整块彩色标签
function itemTrackStyle(item) {
  if (!isTrackRule.value) return {}
  const idx = trackIndexOf(item)
  if (idx < 0) return {}
  return { borderLeft: `2px solid ${trackColor(idx)}` }
}
function itemTrackTitle(item) {
  const parts = []
  if (isTrackRule.value && trackNameOf(item)) parts.push(trackNameOf(item))
  parts.push(slotLabel(item))
  return parts.join(' · ')
}
// 条线图例（取规则全部条线，色号与 trackColor(idx) 对得上）
const trackLegend = computed(() => {
  if (!isTrackRule.value) return []
  return (applicableRule.value?.tracks || []).map((t, idx) => ({
    id: t.id,
    name: t.name,
    color: trackColor(idx),
  }))
})

const weekDays = ['一', '二', '三', '四', '五', '六', '日']

// 本月排班概览：各组分计唯一值班天数（同组同一天多条也只计 1 天）
const stats = computed(() => {
  const groupDays = {}
  schedule.value.forEach((item) => {
    if (!item.group_id) return
    if (!groupDays[item.group_name]) groupDays[item.group_name] = new Set()
    groupDays[item.group_name].add(item.date)
  })
  const byGroup = {}
  for (const [name, dates] of Object.entries(groupDays)) {
    byGroup[name] = dates.size
  }
  return byGroup
})
// 排班天数按唯一日期统计；值班项数（班次数）单独区分
const scheduleDayCount = computed(() => new Set(schedule.value.map((x) => x.date)).size)
const scheduleItemCount = computed(() => schedule.value.length)

function exportSchedule() {
  if (!canEdit.value) {
    ElMessage.warning('请先登录后再导出')
    return
  }
  if (!schedule.value.length) {
    ElMessage.warning('暂无排班数据可导出')
    return
  }
  const y = currentMonth.value.year()
  const m = currentMonth.value.month() + 1
  const title = `${y}年${m}月值班排班表`

  const headers = ['日期', '时段', '性质', '值班组', '值班人员']
  const rows = schedule.value.map(item => {
    let dayLabel = dayTypeLabel(item.day_type)
    if (item.day_type === 'holiday' && item.holiday_name) dayLabel = item.holiday_name
    return {
      '日期': item.date,
      '时段': slotLabel(item),
      '性质': dayLabel,
      '值班组': item.group_name || '-',
      '值班人员': (item.employees || []).map(e => e.name).join('、') || '-',
    }
  })

  // 使用显式行数组，保证标题/表头/数据行干净且可被导入解析复用
  const aoa = [
    [title],
    headers,
    ...rows.map(r => headers.map(h => r[h] ?? '')),
  ]
  const ws = XLSX.utils.aoa_to_sheet(aoa)
  ws['!cols'] = [{ wch: 12 }, { wch: 10 }, { wch: 10 }, { wch: 14 }, { wch: 36 }]
  // 合并标题行
  ws['!merges'] = [{ s: { r: 0, c: 0 }, e: { r: 0, c: 4 } }]

  const wb = XLSX.utils.book_new()
  XLSX.utils.book_append_sheet(wb, ws, '排班表')

  const ts = dayjs().format('YYYYMMDDHHmmss')
  XLSX.writeFile(wb, `值班排班_${y}年${m}月_${ts}.xlsx`)
  ElMessage.info('正在导出，请在下载对话框中确认保存')
}

// ===== 导入排班 Excel =====
const importScheduleVisible = ref(false)
const importSchedulePreview = ref([])
const importScheduleLoading = ref(false)
const importScheduleErrors = ref([])
const importScheduleWarnings = ref([])
const importScheduleParsing = ref(false)

function openScheduleImportDialog() {
  if (!canEdit.value) return
  if (isLocked.value && !(isSealed.value && sealedEditAllowed.value)) {
    ElMessage.warning(
      isSealed.value
        ? '旧规则排班已封印，请先点击「临时修改」完成管理员二次验证后再导入'
        : '排班已锁定，请先解锁后再导入'
    )
    return
  }
  if (isSealed.value && sealedEditAllowed.value && !sealedEditToken.value) {
    ElMessage.warning('二次验证凭证已失效，请退出临时修改后重新验证')
    return
  }
  importScheduleErrors.value = []
  importScheduleWarnings.value = []
  importSchedulePreview.value = []
  importScheduleVisible.value = true
}

function downloadScheduleTemplate() {
  const y = currentMonth.value.year()
  const m = currentMonth.value.month() + 1
  const title = `${y}年${m}月值班排班导入模板`
  const daysInMonth = currentMonth.value.daysInMonth()
  const rule = applicableRule.value
  const slots = isTrackRule.value ? (rule?.slots || []) : []
  const allSlotCodes = slots.map((s) => s.code)
  const dayTypeByDate = Object.fromEntries(
    (days.value || []).map((d) => [dayjs(d.date).format('YYYY-MM-DD'), d.day_type])
  )
  // 取真实组名和人员名作为示例
  const g1 = groups.value[0]
  const g2 = groups.value[1]
  const g1Name = g1?.name || '甲组'
  const g2Name = g2?.name || '乙组'
  const g1Emps = g1 ? staffStore.employees.filter(e => e.group_id === g1.id && e.state === 1).map(e => e.name).join('、') : '张三、李四'
  const g2Emps = g2 ? staffStore.employees.filter(e => e.group_id === g2.id && e.state === 1).map(e => e.name).join('、') : '王五、赵六'
  const headers = ['日期', '时段', '值班组', '值班人员']
  // 按覆盖计划生成模板行：只列出已归属条线的时段；同线多时段合并为一行（全天或 日间+夜间）
  // 未安排/无需值班的时段不生成行；旧单线规则仍按每天一行「全天」
  const rows = []
  for (let day = 1; day <= daysInMonth; day++) {
    const dateStr = `${y}-${String(m).padStart(2, '0')}-${String(day).padStart(2, '0')}`
    if (!isTrackRule.value) {
      rows.push([dateStr, '全天', '', ''])
      continue
    }
    const dt = dayTypeByDate[dateStr] || (dayjs(dateStr).day() === 0 || dayjs(dateStr).day() === 6 ? 'weekend' : 'workday')
    const planned = plannedSlotsForDayType(dt, rule)
    const byTrack = new Map()
    for (const { slot, track } of planned) {
      if (!byTrack.has(track.id)) byTrack.set(track.id, [])
      byTrack.get(track.id).push(slot)
    }
    for (const [, trackSlots] of byTrack) {
      const codes = trackSlots.map((s) => s.code)
      const label = allSlotCodes.length > 0 && codes.length === allSlotCodes.length
        ? '全天'
        : trackSlots.map((s) => s.name).join('+')
      rows.push([dateStr, label, '', ''])
    }
  }
  // 前两行填入示例数据，便于理解填写格式
  if (rows.length > 0) {
    rows[0][2] = g1Name
    rows[0][3] = g1Emps || '张三、李四'
  }
  if (rows.length > 1) {
    rows[1][2] = g2Name
    rows[1][3] = g2Emps || '王五、赵六'
  }
  const aoa = [
    [title],
    headers,
    ...rows,
  ]
  const ws = XLSX.utils.aoa_to_sheet(aoa)
  ws['!cols'] = [{ wch: 14 }, { wch: 12 }, { wch: 14 }, { wch: 36 }]
  ws['!merges'] = [{ s: { r: 0, c: 0 }, e: { r: 0, c: 3 } }]
  const wb = XLSX.utils.book_new()
  XLSX.utils.book_append_sheet(wb, ws, '排班表')
  XLSX.writeFile(wb, `排班导入模板_${y}年${m}月.xlsx`)
}

// 按表头识别列位置：新模板含「时段」，旧模板/旧导出文件也能兼容解析
function resolveImportColumns(rows) {
  let headerIdx = -1
  for (let i = 0; i < Math.min(rows.length, 4); i++) {
    const r = rows[i] || []
    if (r.some((c) => String(c ?? '').trim() === '日期')) {
      headerIdx = i
      break
    }
  }
  if (headerIdx >= 0) {
    const h = (rows[headerIdx] || []).map((c) => String(c ?? '').trim())
    const colDate = h.indexOf('日期')
    const colSlot = h.indexOf('时段')
    const colGroup = h.indexOf('值班组')
    const colEmps = h.indexOf('值班人员')
    return {
      headerIdx,
      colDate: colDate >= 0 ? colDate : 0,
      colSlot,
      colGroup: colGroup >= 0 ? colGroup : 1,
      colEmps: colEmps >= 0 ? colEmps : 2,
    }
  }
  // 旧模板无表头：日期、值班组、值班人员
  return { headerIdx: -1, colDate: 0, colSlot: -1, colGroup: 1, colEmps: 2 }
}

// 解析导入行里的时段文本，并按规则覆盖计划确定归属条线：
// - 留空 / 全天 / 日间+夜间：只取该日期性质下「已安排条线」的时段（off/未安排自动跳过）
// - 显式填写了无需值班/未安排的时段：报错（这些时段不应有值班项）
// - 选中的时段跨多条条线：提示按单条条线分别填写
function parseImportSlot(rawText, dayType) {
  const rule = applicableRule.value
  const slots = rule?.slots || []
  const text = String(rawText ?? '').trim()
  if (!isTrackRule.value || !slots.length) {
    return {
      ok: true,
      slot_codes: [],
      slot_names: [],
      all_day: true,
      slot_label: '全天',
      track: null,
    }
  }
  const dtLabel = DAY_TYPE_META.find((d) => d.value === dayType)?.label || dayType
  const planned = plannedSlotsForDayType(dayType, rule)
  const plannedCodes = planned.map((p) => p.slot.code)
  if (!plannedCodes.length) {
    return {
      ok: false,
      error: `日期性质「${dtLabel}」的所有时段均为「无需值班/未安排」，无需也不能填写值班项`,
    }
  }
  let selected = []
  if (!text || text === '全天') {
    selected = slots.filter((s) => plannedCodes.includes(s.code))
  } else {
    const parts = text.split(/[+＋、,，\/]/).map((x) => x.trim()).filter(Boolean)
    if (!parts.length) {
      return { ok: false, error: `时段"${text}"无法识别，可选时段：${planned.map((p) => p.slot.name).join('、')}、全天` }
    }
    for (const p of parts) {
      const found = slots.find((s) => s.name === p || s.code === p)
      if (!found) {
        return { ok: false, error: `时段"${text}"无法识别，可选时段：${planned.map((p) => p.slot.name).join('、')}、全天` }
      }
      if (!selected.some((s) => s.code === found.code)) selected.push(found)
    }
    selected = slots.filter((s) => selected.some((x) => x.code === s.code))
    const disallowed = selected.filter((s) => !plannedCodes.includes(s.code))
    if (disallowed.length) {
      const details = disallowed.map((s) => {
        const val = planValue(rule, dayType, s.code)
        return `「${s.name}」${val === 'off' ? '为无需值班' : '未安排条线'}`
      }).join('、')
      return {
        ok: false,
        error: `日期性质「${dtLabel}」的时段${details}，不能填写值班项；请留空或只填已安排条线的时段（${planned.map((p) => p.slot.name).join('、')}）`,
      }
    }
  }
  const owners = []
  for (const s of selected) {
    const line = rulePlanOwner(rule, dayType, s.code)
    if (!line) {
      return {
        ok: false,
        error: `日期性质「${dtLabel}」的时段「${s.name}」未归属任何条线，请先在规则配置中补全`,
      }
    }
    if (!owners.some((t) => t.id === line.id)) owners.push(line)
  }
  if (owners.length > 1) {
    return {
      ok: false,
      error: `时段"${text || '全天'}"同时涉及多条条线（${owners.map((t) => t.name).join('、')}），请按单条条线分别填写时段`,
    }
  }
  const codes = selected.map((s) => s.code)
  const names = selected.map((s) => s.name)
  const allCodes = slots.map((s) => s.code)
  return {
    ok: true,
    slot_codes: codes,
    slot_names: names,
    all_day: codes.length === allCodes.length,
    slot_label: codes.length === allCodes.length ? '全天' : names.join('+'),
    track: owners[0],
  }
}

function handleScheduleImport(e) {
  if (!canEdit.value) {
    ElMessage.warning('请先登录')
    return
  }
  if (isLocked.value && !(isSealed.value && sealedEditAllowed.value)) {
    ElMessage.warning(
      isSealed.value
        ? '旧规则排班已封印，请先完成管理员二次验证后再导入'
        : '排班已锁定，请先解锁后再导入'
    )
    e.target.value = ''
    return
  }
  const file = e.target.files?.[0]
  if (!file) return
  const reader = new FileReader()
  reader.onload = async (evt) => {
    importScheduleParsing.value = true
    try {
      // 确保人员和组数据已加载
      await staffStore.loadAll()
      groups.value = staffStore.groups
      groupMembers.value = staffStore.groupMembersMap
      if (!groups.value.length) {
        ElMessage.warning('人员管理中没有值班组，无法导入。请先在人员管理中创建组和人员')
        return
      }
      const data = new Uint8Array(evt.target.result)
      const wb = XLSX.read(data, { type: 'array' })
      const ws = wb.Sheets[wb.SheetNames[0]]
      const rows = XLSX.utils.sheet_to_json(ws, { header: 1, raw: false, dateNF: 'yyyy-mm-dd' })
      const cols = resolveImportColumns(rows)
      const dataStartIdx = cols.headerIdx >= 0 ? cols.headerIdx + 1 : 2
      const dataRows = []
      for (let i = dataStartIdx; i < rows.length; i++) {
        const r = rows[i] || []
        if (r.some((c) => c != null && String(c).trim())) dataRows.push({ r, rowNum: i + 1 })
      }
      const errors = []
      if (dataRows.length === 0) {
        errors.push('表格中没有数据行')
        importScheduleErrors.value = errors
        importSchedulePreview.value = []
        return
      }

      // 严格构建组名映射（组名 -> 组对象）
      const groupNameMap = Object.fromEntries(groups.value.map(g => [g.name, g]))
      // 严格构建人员名映射（姓名 -> 员工对象）
      const empNameMap = Object.fromEntries(staffStore.employees.map(e => [e.name, e]))

      const curY = currentMonth.value.year()
      const curM = currentMonth.value.month() + 1
      const daysInMonth = currentMonth.value.daysInMonth()

      // 仅获取当前月的日期设置
      const dayInfoMap = {}
      const monthDays = await dayApi.listByMonth(curY, curM)
      for (const d of monthDays) {
        dayInfoMap[dayjs(d.date).format('YYYY-MM-DD')] = d
      }

      // 第一遍：严格验证日期、时段、组、人员，并检测日期+时段重复
      const parsed = []
      const seenRowKeys = new Set()
      for (const { r, rowNum } of dataRows) {
        const dateStr = parseDateStr(r[cols.colDate])
        if (!dateStr) {
          errors.push(`第${rowNum}行：无法识别日期"${r[cols.colDate]}"，支持格式：2026-01-01、2026/1/1、2026年1月1日、20260101、Excel日期序列号等`)
          continue
        }
        const d = dayjs(dateStr)
        if (d.year() !== curY || d.month() + 1 !== curM) {
          errors.push(`第${rowNum}行：日期"${dateStr}"不在当前月（${curY}年${curM}月），排班导入仅支持当前月`)
          continue
        }
        const dayInfo = dayInfoMap[dateStr]
        if (!dayInfo) {
          errors.push(`第${rowNum}行：日期"${dateStr}"在日期设置中不存在，请先在日期设置中初始化该月`)
          continue
        }
        const gName = String(r[cols.colGroup] ?? '').trim()
        if (!gName) {
          errors.push(`第${rowNum}行：值班组为空`)
          continue
        }
        if (!groupNameMap[gName]) {
          errors.push(`第${rowNum}行：值班组"${gName}"在人员管理中不存在，请先在人员管理中创建该组`)
          continue
        }
        const empRaw = cols.colEmps >= 0 ? r[cols.colEmps] : ''
        const empList = String(empRaw || '').split(/[、,，]/).map(n => n.trim()).filter(Boolean)
        if (empList.length === 0) {
          errors.push(`第${rowNum}行：值班人员为空`)
          continue
        }
        let hasEmpError = false
        for (const n of empList) {
          if (!empNameMap[n]) {
            errors.push(`第${rowNum}行：值班人员"${n}"在人员管理中不存在，请先在人员管理中创建该员工`)
            hasEmpError = true
          }
        }
        if (hasEmpError) continue

        const dayType = dayInfo.day_type
        const holidayName = dayType === 'holiday' ? (dayInfo.remark || null) : null
        const slotRaw = cols.colSlot >= 0 ? r[cols.colSlot] : ''
        const slotRes = parseImportSlot(slotRaw, dayType)
        if (!slotRes.ok) {
          errors.push(`第${rowNum}行：${slotRes.error}`)
          continue
        }
        const rowKey = `${dateStr}|${(slotRes.slot_codes || []).join(',')}`
        if (seenRowKeys.has(rowKey)) {
          errors.push(`第${rowNum}行：日期"${dateStr}"的时段"${slotRes.slot_label}"重复，同一日期同一时段只能出现一次`)
          continue
        }
        seenRowKeys.add(rowKey)
        parsed.push({
          date: dateStr,
          day_type: dayType,
          holiday_name: holidayName,
          group_id: groupNameMap[gName].id,
          group_name: gName,
          employees: empList.map((name, idx) => ({ id: empNameMap[name].id, name, order_id: idx + 1 })),
          slot_codes: slotRes.slot_codes,
          slot_names: slotRes.slot_names,
          all_day: slotRes.all_day,
          slot_label: slotRes.slot_label,
          track_id: slotRes.track?.id ?? null,
          track_name: slotRes.track?.name ?? null,
        })
      }

      if (errors.length > 0) {
        importScheduleErrors.value = errors
        importSchedulePreview.value = []
        return
      }

      const byDate = new Map()
      for (const item of parsed) {
        if (!byDate.has(item.date)) byDate.set(item.date, [])
        byDate.get(item.date).push(item)
      }

      // 完整性校验：只需要覆盖「有已安排时段」的日期；整日无需值班/未安排时不要求填写
      const missingDates = []
      for (let day = 1; day <= daysInMonth; day++) {
        const dateStr = `${curY}-${String(curM).padStart(2, '0')}-${String(day).padStart(2, '0')}`
        if (isTrackRule.value) {
          const dayInfo = dayInfoMap[dateStr]
          const dt = dayInfo?.day_type || (dayjs(dateStr).day() === 0 || dayjs(dateStr).day() === 6 ? 'weekend' : 'workday')
          if (plannedSlotsForDayType(dt).length === 0) continue
        }
        if (!byDate.has(dateStr)) missingDates.push(dateStr)
      }
      if (missingDates.length > 0) {
        const note = isTrackRule.value
          ? '（仅统计覆盖计划中已安排条线的日期；无需值班/未安排的日期不要求填写）'
          : ''
        errors.push(`排班导入缺少以下需要值班的日期：${missingDates.join('、')}${note}`)
      }

      // 多班次/条线规则：每天只校验「已安排条线」的时段，必须且只能有一条值班项；
      // off / 未安排的时段不要求填写（显式填写会在 parseImportSlot 阶段被拒绝）
      if (isTrackRule.value) {
        const rule = applicableRule.value
        for (const [dateStr, items] of byDate.entries()) {
          const dayInfo = dayInfoMap[dateStr]
          if (!dayInfo) continue
          const dtLabel = DAY_TYPE_META.find((d) => d.value === dayInfo.day_type)?.label || dayInfo.day_type
          const planned = plannedSlotsForDayType(dayInfo.day_type, rule)
          for (const { slot, track } of planned) {
            const covering = items.filter((it) => (it.slot_codes || []).includes(slot.code))
            if (covering.length === 0) {
              errors.push(`${dateStr}（${dtLabel}）缺少时段「${slot.name}」的值班项`)
            } else if (covering.length > 1) {
              errors.push(`${dateStr}（${dtLabel}）的时段「${slot.name}」存在多条重复值班项`)
            } else if (covering[0].track_id && covering[0].track_id !== track.id) {
              errors.push(`${dateStr}（${dtLabel}）的时段「${slot.name}」归属条线与覆盖计划不一致`)
            }
          }
        }
      }
      if (errors.length > 0) {
        importScheduleErrors.value = errors
        importSchedulePreview.value = []
        return
      }

      // 第三遍：整体验证 — 每个组的导入人员必须与人员管理中该组的当前成员完全一致
      if (errors.length === 0 && parsed.length > 0) {
        // 收集导入数据中每个组出现过的所有人员（去重）
        const importGroupPersons = new Map() // groupName -> Set(personName)
        for (const item of parsed) {
          if (!importGroupPersons.has(item.group_name)) {
            importGroupPersons.set(item.group_name, new Set())
          }
          for (const emp of item.employees) {
            importGroupPersons.get(item.group_name).add(emp.name)
          }
        }
        // 与人员管理中各组的当前成员比较：必须完全一致
        for (const [gName, importPersonSet] of importGroupPersons) {
          const group = groupNameMap[gName]
          const currentMembers = new Set(
            staffStore.employees
              .filter(e => e.group_id === group.id && e.state === 1)
              .map(e => e.name)
          )
          const importNames = [...importPersonSet]
          const missingInImport = [...currentMembers].filter(n => !importPersonSet.has(n))
          const extraInImport = importNames.filter(n => !currentMembers.has(n))
          if (missingInImport.length > 0 || extraInImport.length > 0 || importPersonSet.size !== currentMembers.size) {
            const parts = []
            if (missingInImport.length > 0) {
              parts.push(`人员管理中有但导入数据缺少：${missingInImport.join('、')}`)
            }
            if (extraInImport.length > 0) {
              parts.push(`导入数据中有但人员管理中无：${extraInImport.join('、')}`)
            }
            errors.push(`组「${gName}」的人员与人员管理不一致：${parts.join('；')}。排班导入要求该组人员与人员管理完全一致`)
          }
        }
      }

      importScheduleErrors.value = errors
      const warnings = []
      if (errors.length === 0 && isTrackRule.value) {
        const ruleWarnings = ruleCoverageWarnings.value
        if (ruleWarnings.length > 0) {
          warnings.push(
            `规则中以下时段未安排（生成时留空），导入不要求填写：${ruleWarnings.map((w) => w.message).join('；')}`
          )
        }
        if (isSealed.value && sealedEditAllowed.value) {
          warnings.push('当前为已封印月份的临时修改：确认导入后将消耗二次验证凭证，该月保持封印并写入审计')
        }
      }
      importScheduleWarnings.value = warnings
      importSchedulePreview.value = errors.length > 0 ? [] : parsed
    } catch (err) {
      ElMessage.error('文件解析失败，请检查是否为有效的 Excel 文件')
    } finally {
      importScheduleParsing.value = false
    }
  }
  reader.readAsArrayBuffer(file)
  e.target.value = ''
}

async function confirmScheduleImport() {
  if (!importSchedulePreview.value.length) return
  const y = currentMonth.value.year()
  const m = currentMonth.value.month() + 1
  const sealedEdit = isSealed.value && sealedEditAllowed.value
  if (isLocked.value && !sealedEdit) {
    ElMessage.warning(isSealed.value ? '旧规则排班已封印，请先完成管理员二次验证' : '排班已锁定，请先解锁后再导入')
    return
  }
  if (sealedEdit && !sealedEditToken.value) {
    ElMessage.warning('二次验证凭证已失效，请关闭弹窗后重新验证')
    return
  }
  importScheduleLoading.value = true
  try {
    const scheduleData = {
      year: y,
      month: m,
      schedule: importSchedulePreview.value.map(item => {
        const base = {
          date: item.date,
          day_type: item.day_type,
          holiday_name: item.holiday_name,
          group_id: item.group_id,
          group_name: item.group_name,
          employees: item.employees.map(e => ({ id: e.id, name: e.name })),
        }
        if (item.slot_codes && item.slot_codes.length) {
          base.slot_codes = item.slot_codes
          base.slot_names = item.slot_names
          base.all_day = item.all_day
        }
        if (item.track_id) {
          base.track_id = item.track_id
          base.track_name = item.track_name
        }
        return base
      }),
      step_up_token: sealedEdit ? sealedEditToken.value : null,
    }

    // 检查是否已被其他会话锁定（已封印月份仅在本次二次验证授权下允许）
    const existing = await scheduleApi.get(y, m)
    if (existing?.locked && !sealedEdit) {
      ElMessage.warning(
        isSealed.value
          ? `${y}年${m}月为已封印排班，请先完成管理员二次验证`
          : `${y}年${m}月排班已锁定，请先解锁后再导入`
      )
      return
    }

    await scheduleApi.save(scheduleData)

    // 清除当前月缓存
    const cacheKey = `${y}-${m}`
    const cacheMap = getCacheMap()
    cacheMap.delete(cacheKey)
    saveCacheMap(cacheMap)

    hasChange.value = false
    if (sealedEdit) {
      resetSealedEdit()
      ElMessage.success(`已临时修改 ${y}年${m}月 已封印排班（保持封印并写入审计）`)
    } else {
      ElMessage.success(`已成功导入 ${y}年${m}月 排班数据`)
    }

    importScheduleVisible.value = false
    importSchedulePreview.value = []
    await loadData(true)
  } catch (e) {
    console.error('导入失败:', e)
  } finally {
    importScheduleLoading.value = false
  }
}
</script>

<template>
  <div class="page">
    <!-- 页头：标题 + 月份导航 -->
    <div class="page-head">
      <div>
        <h1 class="page-title">排班管理</h1>
        <p class="page-desc">按当前适用规则生成轮转排班，可手动微调</p>
      </div>
      <div class="flex items-center gap-1.5">
        <span :title="isAtEarliestMonth ? `已到最早有排班数据的月份（${earliestMonth}），不能继续往前` : ''">
          <button class="btn-ghost px-2" :disabled="isAtEarliestMonth" @click="prevMonth">
            <el-icon><ArrowLeft /></el-icon>
          </button>
        </span>
        <div class="num text-[15px] font-semibold min-w-[112px] text-center" style="color: var(--color-text)">
          {{ currentMonth.format('YYYY 年 M 月') }}
        </div>
        <button class="btn-ghost px-2" @click="nextMonth"><el-icon><ArrowRight /></el-icon></button>
        <button class="btn-ghost" @click="goToday">今天</button>
        <el-date-picker
          v-model="monthPickerValue"
          type="month"
          format="YYYY 年 M 月"
          placeholder="跳转月份"
          :clearable="false"
          :disabled-date="isDisabledMonth"
          size="small"
          style="width: 132px"
        />
      </div>
    </div>

    <!-- 状态提示：统一 notice 样式，按语义换色 -->
    <div v-if="canEdit">
      <!-- 规则覆盖提醒：未安排只提醒，不阻止保存与生成 -->
      <div v-if="isTrackRule && ruleCoverageWarnings.length" class="notice notice-warning">
        <el-icon class="mt-0.5 shrink-0"><WarningFilled /></el-icon>
        <div>
          <span class="font-semibold">覆盖提醒（不阻止保存与生成）：</span>
          {{ ruleCoverageWarnings.map((w) => w.message).join('；') }}。这些时段生成时留空；如不需要值班，可在规则配置中设为「无需值班」。
        </div>
      </div>

      <!-- 已封印（旧规则历史存档） -->
      <div
        v-if="isLocked && isSealed"
        class="notice flex items-center justify-between gap-3 flex-wrap"
        :class="sealedEditAllowed ? 'notice-success' : 'notice-warning'"
      >
        <div class="flex items-start gap-2">
          <el-icon class="mt-0.5 shrink-0"><Lock /></el-icon>
          <div>
            <div class="font-semibold">
              {{ sealedEditAllowed ? '已通过二次验证：本次可临时修改一次' : '排班已封印（旧规则历史存档）' }}
            </div>
            <div class="opacity-80 mt-0.5">
              {{ sealedEditAllowed
                ? '可手动调整或导入后保存一次；保存成功后立即恢复封印，并写入审计记录。'
                : '默认仅可查看和统计；如需修订，需输入管理员密码并逐字输入确认短句，一次操作后自动恢复封印。' }}
            </div>
          </div>
        </div>
        <div class="flex items-center gap-2 shrink-0">
          <template v-if="!sealedEditAllowed">
            <button class="btn-warning btn-xs" @click="openSealedStepUp">
              <el-icon><Lock /></el-icon>临时修改
            </button>
          </template>
          <template v-else>
            <span class="pill pill-primary">验证有效 · 待保存</span>
            <button class="btn-ghost btn-xs" @click="exitSealedEdit">退出临时修改</button>
          </template>
        </div>
      </div>

      <!-- 普通锁定 -->
      <div v-else-if="isLocked" class="notice notice-warning flex items-center justify-between gap-3">
        <div class="flex items-center gap-2">
          <el-icon class="shrink-0"><Lock /></el-icon>
          <span><span class="font-semibold">排班已锁定</span> · 不可修改，如需调整请先解锁</span>
        </div>
        <button class="btn-warning btn-xs shrink-0" @click="toggleLock">
          <el-icon><Unlock /></el-icon>解锁
        </button>
      </div>

      <!-- 已保存但解锁 -->
      <div v-if="savedSchedule && !isLocked && scheduleState === 'saved'" class="notice notice-success flex items-center justify-between gap-3">
        <div class="flex items-center gap-2">
          <el-icon class="shrink-0"><CircleCheck /></el-icon>
          <span>
            <span class="font-semibold">排班已保存</span>
            <span v-if="!isTrackRule"> · 已解锁：该月为旧规则重建月份，重新生成后请保存并锁定</span>
            <span v-else> · 已解锁，可修改排班数据</span>
          </span>
        </div>
        <button class="btn-warning btn-xs shrink-0" @click="toggleLock">
          <el-icon><Lock /></el-icon>重新锁定
        </button>
      </div>

      <!-- 自动预览 -->
      <div v-if="scheduleState === 'preview'" class="notice notice-info">
        <el-icon class="mt-0.5 shrink-0"><View /></el-icon>
        <span><span class="font-semibold">自动预览</span> · 根据上月排班自动生成，保存后生效</span>
      </div>

      <!-- 参数 + 操作：合并成一行工具条 -->
      <div class="toolbar">
        <span v-if="applicableRule" class="toolbar-label">
          规则
          <span class="font-medium" style="color: var(--color-text-secondary)">{{ applicableRule.name }}</span>
          <span style="color: var(--color-faint)">（{{ applicableRule.display_effective_from || applicableRule.effective_from }} 起）</span>
        </span>

        <!-- 旧单线规则：单一起始组 -->
        <div v-if="!isTrackRule" class="flex items-center gap-1.5">
          <span class="toolbar-label">起始组</span>
          <el-select v-model="startGroupId" class="w-56" size="small" placeholder="选择起始组" :disabled="isLocked">
            <el-option
              v-for="g in displayGroups"
              :key="g.id"
              :label="groupOptionLabel(g)"
              :value="g.id"
              :disabled="g.fromSnapshot && !isGroupAlive(g)"
            />
          </el-select>
        </div>
        <!-- 条线规则：每条线各选起始组 -->
        <template v-else>
          <div v-for="t in requiredTracks" :key="t.id" class="flex items-center gap-1.5">
            <span class="toolbar-label" :title="trackCoverageHint(t)">{{ t.name }}</span>
            <el-select
              v-model="trackStarts[t.id]"
              class="w-48"
              size="small"
              placeholder="选择起始组"
              :disabled="isLocked"
            >
              <el-option
                v-for="g in (t.groups || [])"
                :key="g.group_id"
                :label="`${g.group_name}（${groupMemberCount(g.group_id)}人）`"
                :value="g.group_id"
                :disabled="groupMemberCount(g.group_id) === 0"
              />
            </el-select>
          </div>
        </template>

        <div class="flex items-center gap-1.5 ml-auto">
          <button
            class="btn-soft"
            @click="generateSchedule"
            :disabled="isLocked || isSealed"
            :title="isSealed ? '已封印的历史排班不可重新生成' : ''"
          >
            <el-icon><MagicStick /></el-icon>生成排班
          </button>
          <button
            class="btn-ghost"
            :disabled="isLocked && !(isSealed && sealedEditAllowed)"
            :title="isSealed && !sealedEditAllowed
              ? '排班已封印：需先点击「临时修改」完成管理员二次验证'
              : isLocked ? '排班已锁定，请先解锁后再导入' : '导入当前月排班表'"
            @click="openScheduleImportDialog"
          >
            <el-icon><Upload /></el-icon>导入
          </button>
          <button v-if="schedule.length > 0" class="btn-ghost" @click="exportSchedule">
            <el-icon><Download /></el-icon>导出
          </button>
          <button v-if="savedSchedule" class="btn-ghost" @click="viewSnapshot" title="查看保存时的组/人员快照">
            <el-icon><Memo /></el-icon>快照
          </button>
          <div class="divider-v"></div>
          <button
            class="btn-primary"
            @click="saveSchedule"
            :disabled="scheduleState !== 'dirty' || (isLocked && !(isSealed && sealedEditAllowed)) || (isTrackRule && startSelectionChanged)"
          >
            <el-icon><DocumentChecked /></el-icon>
            {{
              isSealed && sealedEditAllowed
                ? (scheduleState === 'dirty' ? '保存临时修改' : '待修改')
                : isLocked ? '已锁定' :
                scheduleState === 'saved' ? '已保存' :
                '保存排班'
            }}
          </button>
          <button
            v-if="savedSchedule"
            class="btn-danger-ghost"
            :disabled="isLocked || isSealed"
            @click="cancelSchedule"
            :title="isSealed ? '已封印排班不可取消（可经二次验证临时修改）' : '取消当月排班，恢复自动预览'"
          >
            <el-icon><Delete /></el-icon>取消排班
          </button>
        </div>
      </div>

      <!-- 行内状态提醒 -->
      <div v-if="scheduleState === 'dirty'" class="notice notice-warning">
        <el-icon class="mt-0.5 shrink-0"><Warning /></el-icon>
        <span>有未保存的改动</span>
      </div>
      <div v-if="isTrackRule && needsManualTrack && !savedSchedule" class="notice notice-warning">
        <el-icon class="mt-0.5 shrink-0"><Warning /></el-icon>
        <span>各条线轮转位置无法自动续接（条线序列 / 日期性质有调整），请为每条线选择起始组后生成排班</span>
      </div>
      <div v-if="isTrackRule && startSelectionChanged && !isLocked" class="notice notice-warning">
        <el-icon class="mt-0.5 shrink-0"><Warning /></el-icon>
        <span>起始组已修改：请点击「生成排班」按新起始组重新生成预览后再保存（当前预览仍按原起始组生成）</span>
      </div>
    </div>
    <!-- 员工账号：只读查看提示（未登录时由顶栏右上角统一提示，这里不再重复） -->
    <div v-else-if="authStore.isLoggedIn" class="notice notice-info flex items-center gap-2">
      <el-icon class="shrink-0"><View /></el-icon>
      <span>
        <span class="font-semibold">只读查看</span> · 当前为员工账号，仅可查看排班；生成、调整、保存与导出需管理员操作
      </span>
    </div>

    <!-- 排班日历 -->
    <!-- 多线条线规则的图例：左侧色条=所属条线，格子只看组与人员，不再满屏彩色标签 -->
    <div
      v-if="trackLegend.length"
      class="flex items-center gap-3 flex-wrap mb-1.5 px-0.5 text-[11px]"
      style="color: var(--color-muted)"
    >
      <span class="inline-flex items-center gap-1.5" style="color: var(--color-faint)">条线</span>
      <span v-for="t in trackLegend" :key="t.id" class="inline-flex items-center gap-1.5">
        <span class="inline-block w-2.5 h-2.5 rounded-sm shrink-0" :style="{ backgroundColor: t.color }"></span>
        {{ t.name }}
      </span>
      <span class="ml-auto" style="color: var(--color-faint)">格子左侧细色条为所属条线</span>
    </div>

    <div class="cal" v-loading="loading">
      <div class="cal-head">
        <div
          v-for="(w, i) in weekDays"
          :key="w"
          class="cal-head-cell"
          :class="i >= 5 ? 'text-[#335c96]' : ''"
        >
          周{{ w }}
        </div>
      </div>

      <div class="cal-grid">
        <div
          v-for="cell in calendarCells"
          :key="cell.date.format('YYYY-MM-DD')"
          class="cal-cell p-1.5 min-h-[104px] flex flex-col"
          :class="cell.inMonth ? cellTintClass(cell) : 'cal-cell-out'"
          :style="{ zIndex: activeSelectDate === cell.date.format('YYYY-MM-DD') ? 10 : undefined }"
        >
          <div class="flex items-center justify-between gap-1 mb-1">
            <span
              class="num text-[13px]"
              :class="cell.inMonth && (cellDayType(cell) === 'holiday' || cellDayType(cell) === 'weekend') ? 'font-semibold' : ''"
              :style="{ color: cellDateColor(cell) }"
            >
              {{ cell.date.date() }}
            </span>
            <span
              v-if="cellBadgeText(cell)"
              class="day-badge"
              :class="'day-badge-' + cellDayType(cell)"
            >
              {{ cellBadgeText(cell) }}
            </span>
          </div>

          <!-- 排班内容：以值班项为单位，一天可有多条（按日期性质 × 时段分组） -->
          <div v-if="cell.items.length" class="space-y-1.5">
            <div
              v-for="(item, itemIdx) in cell.items"
              :key="`${item.date}-${item.track_id ?? 'x'}-${itemIdx}`"
              :class="[
                itemIdx > 0 ? 'pt-1.5 border-t border-dashed border-[#e3e6ec]' : '',
                isTrackRule && trackIndexOf(item) >= 0 ? 'pl-1.5' : '',
              ]"
              :style="itemTrackStyle(item)"
              :title="itemTrackTitle(item)"
            >
              <!-- 时段：全天是默认情况不再占一行；多时段/非全天时用小字标注 -->
              <div
                v-if="slotLabel(item) !== '全天'"
                class="text-[10px] leading-tight mb-0.5 truncate"
                style="color: var(--color-faint)"
                :title="slotTitle(item)"
              >
                {{ slotLabel(item) }}
              </div>
              <el-select
                v-if="canModify"
                :model-value="item.group_id"
                size="small"
                class="w-full schedule-day-select"
                popper-class="schedule-day-popper"
                @change="(val) => changeGroupForDay(item, val)"
                @visible-change="(vis) => activeSelectDate = vis ? item.date : null"
              >
                <el-option
                  v-for="o in dayGroupOptions(item)"
                  :key="o.g.id"
                  :label="`第${o.g.order_id}组`"
                  :value="o.g.id"
                >
                  <span class="text-xs">{{ dayOptionLabel(o) }}</span>
                </el-option>
              </el-select>
              <!-- 组标签：已保存月份取快照（当时的序号+组名），组被删也不掉底 -->
              <div v-else class="text-xs font-medium leading-tight" style="color: var(--color-text-secondary)">
                {{ cellGroupLabel(item) }}
                <span
                  v-if="snapshotGroupMap[item.group_id] && !isGroupAlive(snapshotGroupMap[item.group_id])"
                  class="text-[10px]"
                  style="color: var(--color-faint)"
                >（组已撤销）</span>
              </div>
              <!-- 值班人员：保存时冻结的人员，过长换行而不是截断 -->
              <div class="text-[11px] leading-tight break-words mt-0.5" style="color: var(--color-muted)">
                {{ cellEmployeeNames(item) }}
              </div>
              <button
                v-if="canModify"
                class="text-[10px] mt-0.5 hover:underline"
                style="color: var(--color-danger)"
                @click="removeItem(item)"
              >
                移除
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 排班概览 -->
    <div v-if="schedule.length > 0" class="card p-3 mt-3">
      <div class="flex items-center gap-2 flex-wrap">
        <span class="section-label mr-1">本月概览</span>
        <div v-for="(count, name) in stats" :key="name" class="inline-flex items-center gap-1.5 px-2 py-1 rounded bg-[#f7f8fa] text-xs">
          <span style="color: var(--color-text-secondary)">{{ name }}</span>
          <span class="num font-semibold" style="color: var(--color-text)">{{ count }} 天</span>
        </div>
        <div class="inline-flex items-center gap-1.5 px-2 py-1 rounded bg-[#eef1fe] text-xs ml-auto">
          <span style="color: var(--color-text-secondary)">排班天数</span>
          <span class="num font-semibold" style="color: var(--color-primary)">{{ scheduleDayCount }} 天</span>
        </div>
        <div class="inline-flex items-center gap-1.5 px-2 py-1 rounded bg-[#f7f8fa] text-xs">
          <span style="color: var(--color-text-secondary)">值班项</span>
          <span class="num font-semibold" style="color: var(--color-text)">{{ scheduleItemCount }} 项</span>
        </div>
      </div>
    </div>

    <div v-else-if="!loading" class="card p-12 mt-3 text-center">
      <el-icon size="32" class="mb-2" style="color: var(--color-faint)"><Calendar /></el-icon>
      <div class="text-[13px] mb-1" style="color: var(--color-text-secondary)">本月尚未排班</div>
      <div class="text-xs" style="color: var(--color-faint)">系统将根据上月排班自动预览，也可手动选择起始组生成</div>
    </div>

    <!-- 快照查看弹窗 -->
    <el-dialog v-model="snapshotVisible" :title="`人员快照 — ${currentMonth.format('YYYY年M月')}`" width="720px">
      <div v-if="snapshotData">
        <div class="text-xs mb-3" style="color: var(--color-faint)">保存排班时的组与人员配置，用于历史统计回溯</div>
        <div class="mb-4">
          <div class="section-label mb-2">人员配置（共 {{ snapshotData.groups.length }} 组）</div>
          <el-table :data="snapshotData.groups" size="small" max-height="360" row-key="id">
            <el-table-column label="组序号" width="70" align="center">
              <template #default="{ row }">
                <span class="num font-semibold" style="color: var(--color-text-secondary)">{{ row.order_id }}</span>
              </template>
            </el-table-column>
            <el-table-column label="组名" min-width="140">
              <template #default="{ row }">
                <span class="font-medium" style="color: var(--color-text)">{{ row.name }}</span>
              </template>
            </el-table-column>
            <el-table-column label="人数" width="60" align="center">
              <template #default="{ row }">
                <span class="num">{{ row.employees.length }}</span>
              </template>
            </el-table-column>
            <el-table-column label="组内人员" min-width="200">
              <template #default="{ row }">
                <span v-if="row.employees.length === 0" class="text-xs" style="color: var(--color-faint)">空组</span>
                <template v-else>
                  <span
                    v-for="emp in row.employees"
                    :key="emp.id"
                    class="day-badge mr-1"
                    :class="emp.state === 1 ? 'day-badge-workday' : 'pill-neutral'"
                  >
                    {{ emp.name }}<span v-if="emp.state !== 1" class="text-[10px]">（不值班）</span>
                  </span>
                </template>
              </template>
            </el-table-column>
          </el-table>
        </div>
        <div class="notice mt-1">
          <div>
            快照只冻结「保存排班那一刻」的组与人员，用于历史统计回溯。
            人员之后的入组、离组、状态调整属于全局操作日志，请到
            <button class="btn-quiet px-1" @click="snapshotVisible = false; router.push('/audit')">操作日志</button>
            页按时间查看。
          </div>
        </div>
      </div>
      <div v-else class="py-8 text-center text-[13px]" style="color: var(--color-faint)">暂无快照数据</div>
      <template #footer>
        <button class="btn-ghost" @click="exportSnapshot">
          <el-icon><Download /></el-icon>导出 Excel
        </button>
        <button class="btn-primary ml-2" @click="snapshotVisible = false">关闭</button>
      </template>
    </el-dialog>

    <!-- 导入排班预览弹窗 -->
    <el-dialog v-model="importScheduleVisible" title="导入排班表" width="680px">
      <div v-if="isSealed && sealedEditAllowed" class="notice notice-warning">
        <el-icon class="mt-0.5 shrink-0"><Lock /></el-icon>
        <div>已封印月份临时修改：确认导入后将消耗本次二次验证凭证，该月仍保持封印并写入审计记录。</div>
      </div>
      <div class="flex items-center gap-4 mb-3 p-3 rounded-lg bg-[#f7f8fa]">
        <div class="flex-1">
          <div class="text-[13px] font-medium mb-0.5" style="color: var(--color-text)">第一步：下载模板</div>
          <div class="text-xs leading-relaxed" style="color: var(--color-muted)">
            填写日期、时段、值班组、值班人员（日期性质自动取自日期设置）。模板已按覆盖计划预填需要值班的日期与时段；未安排或「无需值班」的时段不会出现，也无需填写。
          </div>
        </div>
        <button class="btn-ghost shrink-0" @click="downloadScheduleTemplate">
          <el-icon><Download /></el-icon>下载模板
        </button>
      </div>
      <div class="flex items-center gap-4 mb-3 p-3 rounded-lg bg-[#f7f8fa]">
        <div class="flex-1">
          <div class="text-[13px] font-medium mb-0.5" style="color: var(--color-text)">第二步：选择文件</div>
          <div class="text-xs leading-relaxed" style="color: var(--color-muted)">
            仅支持导入当前月（{{ currentMonth.format('YYYY 年 M 月') }}）的排班，且只需覆盖覆盖计划中「已安排条线」的日期与时段：
            每个已安排时段每天必须且只能有一条值班项；无需值班 / 未安排的时段不要求填写，填写了会报错。
            值班组和人员必须与人员管理数据一致；旧模板缺「时段」列时按计划自动匹配（若同日跨多条条线请拆分填写）。
          </div>
        </div>
        <label class="btn-ghost cursor-pointer shrink-0">
          <el-icon><Upload /></el-icon>选择文件
          <input type="file" accept=".xlsx,.xls" class="hidden" @change="handleScheduleImport" />
        </label>
      </div>
      <!-- 解析中 -->
      <div v-if="importScheduleParsing" class="mb-3 p-4 text-center text-[13px]" style="color: var(--color-primary)">
        <el-icon class="is-loading"><Loading /></el-icon>
        正在解析文件并验证数据...
      </div>
      <!-- 校验错误 -->
      <div v-if="importScheduleErrors.length > 0" class="notice notice-danger">
        <div class="w-full">
          <div class="font-semibold mb-1">数据校验失败</div>
          <div v-for="(err, i) in importScheduleErrors" :key="i">{{ err }}</div>
        </div>
      </div>
      <!-- 警告 -->
      <div v-if="importScheduleWarnings.length > 0" class="notice notice-warning">
        <div class="w-full">
          <div class="font-semibold mb-1">注意</div>
          <div v-for="(w, i) in importScheduleWarnings" :key="i">{{ w }}</div>
        </div>
      </div>
      <!-- 预览 -->
      <div v-if="importSchedulePreview.length > 0">
        <div class="text-xs mb-2" style="color: var(--color-muted)">
          预览（共 {{ importSchedulePreview.length }} 条值班项，导入到 {{ currentMonth.format('YYYY 年 M 月') }}）
        </div>
        <el-table :data="importSchedulePreview.slice(0, 20)" size="small" max-height="320">
          <el-table-column prop="date" label="日期" width="120" />
          <el-table-column prop="slot_label" label="时段" width="90" />
          <el-table-column prop="group_name" label="值班组" width="120" />
          <el-table-column label="值班人员">
            <template #default="{ row }">
              {{ row.employees.map(e => e.name).join('、') }}
            </template>
          </el-table-column>
        </el-table>
        <div v-if="importSchedulePreview.length > 20" class="text-xs mt-2 text-center" style="color: var(--color-faint)">
          仅显示前 20 条，共 {{ importSchedulePreview.length }} 条
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="importScheduleVisible = false; importScheduleErrors = []; importScheduleWarnings = []">关闭</button>
        <button v-if="importSchedulePreview.length > 0" class="btn-primary ml-2" :disabled="importScheduleLoading" @click="confirmScheduleImport">
          {{ importScheduleLoading ? '导入中...' : (isSealed && sealedEditAllowed ? '确认临时导入' : '确认导入') }}
        </button>
      </template>
    </el-dialog>

    <!-- 已封印历史排班的管理员二次验证 -->
    <StepUpDialog
      v-model="sealedStepUpVisible"
      :scope="`schedule:${currentMonth.format('YYYY-MM')}`"
      description="该月为旧规则已封印排班。验证通过后本次仅可保存或导入一次修改，操作成功后自动恢复封印并写入审计记录。"
      @verified="onSealedStepUpVerified"
    />
  </div>
</template>
