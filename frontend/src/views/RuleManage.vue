<script setup>
// 排班规则页：从「人员管理」拆出的规则配置域（低频、复杂、面向管理员）。
// 规则版本按生效月切换；规则级「覆盖网格」是归属的唯一来源：
// 每个 (日期性质 × 时段) 只能选一个归属（条线 / 无需值班 / 未安排），
// 未安排只提醒、不阻止保存与生成；归属差异在网格中一眼可见。
// 规则卡默认只读；修改统一在「编辑配置」弹窗的原子草稿中完成，
// 新增条线可连续添加多条（带未保存标识），保存时一次校验并原子生效。
import { ref, computed, onMounted } from 'vue'
import { storeToRefs } from 'pinia'
import { ElMessage, ElMessageBox } from 'element-plus'
import draggable from 'vuedraggable'
import dayjs from 'dayjs'
import { useStaffStore } from '@/stores/staff'
import { trackApi } from '@/api/staff'
import { useAuthStore } from '@/stores/auth'
import { DAY_TYPE_META } from '@/utils/dayTypes'
import { trackPalette } from '@/utils/trackPalette'
import StepUpDialog from '@/components/StepUpDialog.vue'

const staffStore = useStaffStore()
const authStore = useAuthStore()

const { groups } = storeToRefs(staffStore)

// 是否可编辑（登录后才能编辑）
// 仅管理员可编辑：未登录访客与员工账号只能查看规则（写接口后端 401/403）
// 注意 authStore.role 未登录时默认返回 'admin'，必须同时判断 isLoggedIn
const canEdit = computed(() => authStore.canEdit)

const rules = ref([])
// 新建规则版本的默认班次时段由后端下发，前端不写死
const defaultRuleSlots = ref([])

function normalizeCoverages(raw) {
  const out = {}
  if (!raw || typeof raw !== 'object') return out
  for (const [dt, codes] of Object.entries(raw)) {
    if (Array.isArray(codes) && codes.length) out[dt] = [...codes]
  }
  return out
}

function normalizePlan(raw) {
  const out = {}
  if (!raw || typeof raw !== 'object') return out
  for (const dt of DAY_TYPE_META) {
    out[dt.value] = {}
    const cells = raw[dt.value]
    if (!cells || typeof cells !== 'object') continue
    for (const [code, val] of Object.entries(cells)) {
      if (val === 'off' || Number.isInteger(val)) out[dt.value][code] = val
    }
  }
  return out
}

async function loadRules() {
  try {
    const [list, defaults] = await Promise.all([
      trackApi.listRules(),
      trackApi.ruleDefaults().catch(() => null),
    ])
    defaultRuleSlots.value = (defaults?.slots || []).map((s) => ({ code: s.code, name: s.name }))
    rules.value = (list || []).map((r) => {
      const slots = (r.slots || []).map((s) => ({ code: s.code, name: s.name }))
      const tracks = (r.tracks || []).map((t) => ({
        ...t,
        coverages: normalizeCoverages(t.coverages),
        _groups: (t.groups || []).map((g, i) => ({
          group_id: g.group_id,
          group_name: g.group_name,
          order: i + 1,
        })),
      }))
      let plan = normalizePlan(r.coverage_plan)
      // 旧响应未带 coverage_plan 时，从条线 coverages 兜底派生（与后端迁移同口径）
      if (r.kind === 'track_based' && !r.coverage_plan) {
        plan = {}
        for (const dt of DAY_TYPE_META) plan[dt.value] = {}
        for (const t of tracks) {
          for (const [dt, codes] of Object.entries(t.coverages)) {
            if (!plan[dt]) plan[dt] = {}
            for (const code of codes) if (!(code in plan[dt])) plan[dt][code] = t.id
          }
        }
      }
      return {
        ...r,
        locked: !!r.locked,
        slots,
        tracks,
        coverage_plan: plan,
        coverage_warnings: Array.isArray(r.coverage_warnings) ? r.coverage_warnings : [],
      }
    })
  } catch (e) {
    console.error('规则加载失败:', e)
    rules.value = []
  }
}

function memberCountOf(gid) {
  return groups.value.find((g) => g.id === gid)?.employee_count ?? 0
}

function isGroupInTrack(track, gid) {
  return track._groups.some((g) => g.group_id === gid)
}

function ruleStatus(rule) {
  if (rule.legacy) return { text: '历史规则', cls: 'pill-neutral' }
  const nowYm = dayjs().format('YYYY-MM')
  const latest = rules.value[rules.value.length - 1]
  if (rule.effective_from > nowYm) return { text: '未到生效月', cls: 'pill-info' }
  if (latest && latest.id !== rule.id) return { text: '已被后续版本替代', cls: 'pill-neutral' }
  return { text: '当前生效', cls: 'pill-primary' }
}

// 读取只读规则某格归属：条线（带颜色）/ 无需值班 / 未安排
function ruleCellInfo(rule, dt, code) {
  const val = rule.coverage_plan?.[dt]?.[code]
  if (val === 'off') return { kind: 'off', label: '无需值班', pillCls: 'pill-neutral', trackIndex: -1 }
  if (Number.isInteger(val)) {
    const idx = rule.tracks.findIndex((t) => t.id === val)
    if (idx >= 0) {
      return {
        kind: 'track',
        label: rule.tracks[idx].name,
        pillCls: trackPalette(idx).chip,
        trackIndex: idx,
      }
    }
  }
  return { kind: 'unset', label: '未安排', pillCls: 'pill-warning', trackIndex: -1 }
}

function ruleCoverageWarnings(rule) {
  if (Array.isArray(rule.coverage_warnings) && rule.coverage_warnings.length) {
    return rule.coverage_warnings
  }
  const warnings = []
  for (const dt of DAY_TYPE_META) {
    for (const slot of rule.slots || []) {
      const info = ruleCellInfo(rule, dt.value, slot.code)
      if (info.kind === 'unset') {
        warnings.push({
          day_type: dt.value,
          day_type_label: dt.label,
          slot_code: slot.code,
          slot_name: slot.name,
          message: `${dt.label} · ${slot.name} 未安排条线（生成时该时段留空）`,
        })
      }
    }
  }
  return warnings
}

function coverageGridStyle(slotCount, firstCol = '96px', colMin = '120px') {
  const n = Math.max(slotCount || 0, 1)
  return { gridTemplateColumns: `${firstCol} repeat(${n}, minmax(${colMin}, 1fr))` }
}

// 条线负责范围展示行：每个日期性质一行，勾满全部时段显示「全天」
function trackCoverageRows(rule, track) {
  const slots = rule.slots || []
  const allCodes = slots.map((s) => s.code)
  const cov = track.coverages || {}
  const rows = []
  for (const dt of DAY_TYPE_META) {
    const codes = cov[dt.value] || []
    if (!codes.length) continue
    const ordered = allCodes.filter((c) => codes.includes(c))
    const names = ordered.map((c) => slots.find((s) => s.code === c)?.name || c)
    const full = allCodes.length > 0 && ordered.length === allCodes.length
    rows.push({
      dayType: dt.value,
      label: dt.label,
      slotLabel: full ? '全天' : names.join('+'),
      full,
    })
  }
  return rows
}

/* ===== 规则版本编辑弹窗（原子草稿，保存时一次校验并提交） ===== */
const ruleDialogVisible = ref(false)
const ruleSaving = ref(false)
const coverageGridRef = ref(null)
const ruleDraft = ref({ id: null, name: '', effective_from: '', slots: [], tracks: [], plan: {} })

function scrollToCoverageGrid() {
  coverageGridRef.value?.scrollIntoView({ behavior: 'smooth', block: 'center' })
}
const ruleDialogTitle = computed(() => (ruleDraft.value.id ? '编辑规则配置' : '新增规则版本'))
const newDraftTrackCount = computed(() => ruleDraft.value.tracks.filter((t) => !t.id).length)

/* ===== 覆盖安排：逐格下拉 =====
   弹窗是「左：条线列表 / 右：当前条线详情」的主从结构；
   覆盖网格每个格子是一个下拉框（条线 / 无需值班 / 未安排），逐格单独指定，
   不依赖任何「先选笔再点格子」的连续状态，改哪格点哪格。 */
const activeTrackIdx = ref(0)

const activeTrack = computed(() => ruleDraft.value.tracks[activeTrackIdx.value] || null)

function selectTrack(index) {
  if (!ruleDraft.value.tracks[index]) return
  activeTrackIdx.value = index
}

// 左侧条线列表里的一行摘要：负责范围 + 组数
function trackCoverageSummary(track) {
  const rows = draftTrackCoverageRows(track)
  if (!rows.length) return '尚未分配负责时段'
  return rows.map((r) => `${r.label}·${r.slotLabel}`).join(' / ')
}

let draftKeySeed = 0

function newDraftTrack() {
  const key = `draft-${Date.now().toString(36)}-${++draftKeySeed}`
  return {
    id: null,
    _key: key,
    client_key: key,
    name: '',
    _groups: [],
  }
}

function cloneTrackForDraft(t) {
  const key = `t-${t.id}`
  return {
    id: t.id ?? null,
    _key: key,
    client_key: key,
    name: t.name || '',
    _groups: (t._groups || []).map((g, i) => ({
      group_id: g.group_id,
      group_name: g.group_name,
      order: i + 1,
    })),
  }
}

function draftTrackRef(track) {
  return track.id ? `track:${track.id}` : `new:${track.client_key}`
}

function makeEmptyPlan(slots) {
  const plan = {}
  for (const dt of DAY_TYPE_META) {
    plan[dt.value] = {}
    for (const slot of slots) plan[dt.value][slot.code] = ''
  }
  return plan
}

function buildDraftPlan(rule, tracks) {
  const plan = makeEmptyPlan(rule.slots || [])
  for (const dt of DAY_TYPE_META) {
    for (const slot of rule.slots || []) {
      const val = rule.coverage_plan?.[dt.value]?.[slot.code]
      if (val === 'off') plan[dt.value][slot.code] = 'off'
      else if (Number.isInteger(val) && tracks.some((t) => t.id === val)) {
        plan[dt.value][slot.code] = `track:${val}`
      }
    }
  }
  return plan
}

function openRuleEditor(rule = null) {
  if (!canEdit.value) return
  if (rule) {
    if (rule.legacy || rule.locked) return
    const slots = (rule.slots || []).map((s) => ({ code: s.code, name: s.name }))
    const tracks = rule.tracks.map(cloneTrackForDraft)
    ruleDraft.value = {
      id: rule.id,
      name: rule.name,
      effective_from: rule.effective_from,
      slots,
      tracks,
      plan: buildDraftPlan({ ...rule, slots }, tracks),
    }
  } else {
    const slots = defaultRuleSlots.value.map((s) => ({ ...s }))
    ruleDraft.value = {
      id: null,
      name: '',
      effective_from: '',
      slots,
      tracks: [newDraftTrack()],
      plan: makeEmptyPlan(slots),
    }
  }
  ruleDialogVisible.value = true
  // 每次打开都回到第一条线
  activeTrackIdx.value = 0
}

function addDraftTrack() {
  // 原子草稿：可连续新增多条，各自带「未保存」标识；保存时统一校验并生效
  ruleDraft.value.tracks.push(newDraftTrack())
  // 新增后直接选中该条线，方便紧接着配置名称与组
  selectTrack(ruleDraft.value.tracks.length - 1)
}

function removeDraftTrack(index) {
  const track = ruleDraft.value.tracks[index]
  if (!track) return
  const refVal = draftTrackRef(track)
  // 删除条线时，其已占用的格退回「未安排」，不会留下悬空引用
  for (const dt of DAY_TYPE_META) {
    for (const code of Object.keys(ruleDraft.value.plan[dt.value] || {})) {
      if (ruleDraft.value.plan[dt.value][code] === refVal) {
        ruleDraft.value.plan[dt.value][code] = ''
      }
    }
  }
  ruleDraft.value.tracks.splice(index, 1)
  // 选中项跟着收敛，避免指向已删除的条线
  const nextIdx = Math.min(index, ruleDraft.value.tracks.length - 1)
  activeTrackIdx.value = Math.max(0, nextIdx)
}

function addDraftSlot() {
  const code = `s${Date.now().toString(36)}${Math.random().toString(36).slice(2, 4)}`
  ruleDraft.value.slots.push({ code, name: '' })
  for (const dt of DAY_TYPE_META) {
    if (!ruleDraft.value.plan[dt.value]) ruleDraft.value.plan[dt.value] = {}
    ruleDraft.value.plan[dt.value][code] = ''
  }
}

function removeDraftSlot(index) {
  if (ruleDraft.value.slots.length <= 1) {
    ElMessage.warning('至少保留一个班次时段')
    return
  }
  const code = ruleDraft.value.slots[index].code
  for (const dt of DAY_TYPE_META) {
    if (ruleDraft.value.plan[dt.value]) delete ruleDraft.value.plan[dt.value][code]
  }
  ruleDraft.value.slots.splice(index, 1)
}

// 草稿网格单元格：值 ''（未安排）/ "off"（无需值班）/ track:<id> / new:<client_key>
const draftPlanOptions = computed(() => [
  { value: '', label: '未安排（生成留空）', kind: 'unset', trackIndex: -1 },
  { value: 'off', label: '无需值班', kind: 'off', trackIndex: -1 },
  ...ruleDraft.value.tracks.map((t, idx) => ({
    value: draftTrackRef(t),
    label: t.name.trim() || `未命名条线 ${idx + 1}`,
    kind: 'track',
    trackIndex: idx,
  })),
])

function draftRefIndex(val) {
  if (!val || val === 'off') return -1
  if (val.startsWith('track:')) {
    const id = Number(val.slice(6))
    return ruleDraft.value.tracks.findIndex((t) => t.id === id)
  }
  if (val.startsWith('new:')) {
    const key = val.slice(4)
    return ruleDraft.value.tracks.findIndex((t) => !t.id && t.client_key === key)
  }
  return -1
}

function getDraftCell(dt, code) {
  return ruleDraft.value.plan?.[dt]?.[code] ?? ''
}

function setDraftPlanCell(dt, code, value) {
  if (!ruleDraft.value.plan[dt]) ruleDraft.value.plan[dt] = {}
  ruleDraft.value.plan[dt][code] = value
}

// 格子外框：按归属显示条线色（条线=对应色底，无需值班=灰，未安排=琥珀虚线）
function cellWrapClass(dt, code) {
  const val = getDraftCell(dt, code)
  if (val === 'off') return 'border-gray-200 bg-gray-50'
  const idx = draftRefIndex(val)
  if (idx >= 0) return trackPalette(idx).chip
  return 'border-dashed border-amber-300 bg-amber-50/70'
}

function cellDotClass(dt, code) {
  const val = getDraftCell(dt, code)
  if (val === 'off') return 'bg-gray-400'
  const idx = draftRefIndex(val)
  if (idx >= 0) return trackPalette(idx).dot
  return 'bg-amber-500'
}

// 未安排是软提醒：不阻止保存，仅提示用户生成时这些时段会留空
const draftCoverageWarnings = computed(() => {
  const d = ruleDraft.value
  const warnings = []
  for (const dt of DAY_TYPE_META) {
    for (const slot of d.slots) {
      const val = getDraftCell(dt.value, slot.code)
      if (val === 'off') continue
      if (draftRefIndex(val) >= 0) continue
      const slotName = slot.name.trim() || '未命名时段'
      warnings.push({
        day_type: dt.value,
        day_type_label: dt.label,
        slot_code: slot.code,
        slot_name: slotName,
        message: `${dt.label} · ${slotName} 未安排（生成时留空）`,
      })
    }
  }
  return warnings
})

// 条线草稿的负责范围（由覆盖网格派生，只读展示）
function draftTrackCoverageRows(track) {
  const refVal = draftTrackRef(track)
  const slots = ruleDraft.value.slots || []
  const rows = []
  for (const dt of DAY_TYPE_META) {
    const codes = slots
      .filter((s) => getDraftCell(dt.value, s.code) === refVal)
      .map((s) => s.code)
    if (!codes.length) continue
    const names = codes.map((c) => slots.find((s) => s.code === c)?.name?.trim() || c)
    rows.push({
      dayType: dt.value,
      label: dt.label,
      slotLabel: codes.length === slots.length ? '全天' : names.join('+'),
    })
  }
  return rows
}

// 防御性校验：网格值不能引用已不存在的条线（删除时会清理，属兜底）
function validateDraftPlanRefs() {
  const d = ruleDraft.value
  for (const dt of DAY_TYPE_META) {
    for (const slot of d.slots) {
      const val = getDraftCell(dt.value, slot.code)
      if (val && val !== 'off' && draftRefIndex(val) < 0) {
        return `「${dt.label} · ${slot.name.trim() || '未命名'}」引用的条线已不存在，请重新选择`
      }
    }
  }
  return null
}

function toggleDraftGroup(track, group) {
  const idx = track._groups.findIndex((g) => g.group_id === group.id)
  if (idx >= 0) {
    track._groups.splice(idx, 1)
  } else {
    track._groups.push({
      group_id: group.id,
      group_name: group.name,
      order: track._groups.length + 1,
    })
  }
  track._groups.forEach((g, i) => (g.order = i + 1))
}

function selectAllDraftGroups(track) {
  for (const g of groups.value) {
    if (!isGroupInTrack(track, g.id)) {
      track._groups.push({
        group_id: g.id,
        group_name: g.name,
        order: track._groups.length + 1,
      })
    }
  }
  track._groups.forEach((g, i) => (g.order = i + 1))
}

function clearDraftGroups(track) {
  track._groups = []
}

function onDraftGroupsDragEnd(track) {
  track._groups.forEach((g, i) => (g.order = i + 1))
}

async function saveRuleDraft() {
  const d = ruleDraft.value
  const name = (d.name || '').trim()
  if (!name) {
    ElMessage.warning('请输入规则名称')
    return
  }
  if (!d.effective_from) {
    ElMessage.warning('请选择生效月份')
    return
  }
  if (!d.slots.length) {
    ElMessage.warning('规则版本至少需要保留一个班次时段')
    return
  }
  for (let i = 0; i < d.slots.length; i++) {
    if (!d.slots[i].name.trim()) {
      ElMessage.warning(`第 ${i + 1} 个班次时段名称不能为空`)
      return
    }
  }
  for (let i = 0; i < d.tracks.length; i++) {
    if (!d.tracks[i].name.trim()) {
      ElMessage.warning(`第 ${i + 1} 条条线名称不能为空`)
      return
    }
  }
  const refError = validateDraftPlanRefs()
  if (refError) {
    ElMessage.warning(refError)
    return
  }
  ruleSaving.value = true
  try {
    const coverage_plan = {}
    for (const dt of DAY_TYPE_META) {
      const cells = {}
      for (const slot of d.slots) {
        const val = getDraftCell(dt.value, slot.code)
        if (val === 'off' || draftRefIndex(val) >= 0) cells[slot.code] = val
      }
      if (Object.keys(cells).length) coverage_plan[dt.value] = cells
    }
    const payload = {
      name,
      effective_from: d.effective_from,
      slots: d.slots.map((s) => ({ code: s.code, name: s.name.trim() })),
      tracks: d.tracks.map((t) => ({
        id: t.id ?? null,
        client_key: t.client_key,
        name: t.name.trim(),
        group_ids: (t._groups || []).map((g) => g.group_id),
      })),
      coverage_plan,
    }
    const warnCount = draftCoverageWarnings.value.length
    let saved
    if (d.id) {
      saved = await trackApi.saveRuleConfig(d.id, payload)
      ElMessage.success(
        warnCount
          ? `规则配置已保存（${warnCount} 个时段未安排，生成时留空）`
          : '规则配置已保存'
      )
    } else {
      saved = await trackApi.createRule(payload)
      ElMessage.success(
        warnCount
          ? `规则版本已创建（${warnCount} 个时段未安排，生成时留空）`
          : '规则版本已创建'
      )
    }
    if (saved?.coverage_warnings?.length) {
      ElMessage.info(`未安排提醒：${saved.coverage_warnings.map((w) => w.message).join('；')}`)
    }
    ruleDialogVisible.value = false
    await loadRules()
  } catch (e) {
    // 校验失败时保留弹窗和草稿，由用户修改后重试；错误提示由 http 拦截器统一展示
    console.error('规则保存失败:', e)
  } finally {
    ruleSaving.value = false
  }
}

async function toggleRuleLock(rule) {
  if (!canEdit.value || rule.legacy) return
  try {
    if (rule.locked) {
      await ElMessageBox.confirm(
        `确定解锁规则版本「${rule.name}」？解锁后可重新编辑配置。`,
        '解锁确认',
        { type: 'warning', confirmButtonText: '确认解锁', cancelButtonText: '取消' }
      )
      await trackApi.unlockRule(rule.id)
      ElMessage.success('规则版本已解锁')
    } else {
      await ElMessageBox.confirm(
        `锁定后将无法修改或删除规则版本「${rule.name}」的配置，如需修改需先解锁。确定锁定？`,
        '锁定确认',
        { type: 'warning', confirmButtonText: '确认锁定', cancelButtonText: '取消' }
      )
      await trackApi.lockRule(rule.id)
      ElMessage.success('规则版本已锁定')
    }
    await loadRules()
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') console.error('锁定操作失败:', e)
  }
}

async function removeRule(rule) {
  if (!canEdit.value || rule.legacy || rule.locked) return
  try {
    await ElMessageBox.confirm(
      `确定删除规则版本「${rule.name}」？其下所有条线配置会一并删除。`,
      '删除规则版本',
      { type: 'warning' }
    )
  } catch {
    return
  }
  try {
    await trackApi.deleteRule(rule.id)
    await loadRules()
    ElMessage.success('规则版本已删除')
  } catch (e) {
    console.error('删除规则版本失败:', e)
  }
}

/* ===== 旧单线规则：管理员二次验证后临时修改（一次有效，改后恢复只读） ===== */
const stepUpVisible = ref(false)
const stepUpScope = ref('')
const stepUpTargetRule = ref(null)
const legacyDialogVisible = ref(false)
const legacySaving = ref(false)
const legacyToken = ref('')
const legacyForm = ref({ id: null, name: '', effective_from: '' })

function openLegacyStepUp(rule) {
  if (!canEdit.value || !rule?.legacy) return
  stepUpTargetRule.value = rule
  stepUpScope.value = `rule:${rule.id}`
  stepUpVisible.value = true
}

function onLegacyStepUpVerified(payload) {
  const rule = stepUpTargetRule.value
  if (!rule) return
  legacyForm.value = {
    id: rule.id,
    name: rule.name,
    effective_from: rule.effective_from,
  }
  legacyToken.value = payload.token
  stepUpTargetRule.value = null
  legacyDialogVisible.value = true
}

function onLegacyDialogClosed() {
  legacyToken.value = ''
  legacyForm.value = { id: null, name: '', effective_from: '' }
}

async function saveLegacyRule() {
  const name = (legacyForm.value.name || '').trim()
  if (!name) {
    ElMessage.warning('请输入规则名称')
    return
  }
  if (!legacyForm.value.effective_from) {
    ElMessage.warning('请选择生效月份')
    return
  }
  if (!legacyToken.value) {
    ElMessage.warning('二次验证凭证已失效，请关闭后重新验证')
    return
  }
  legacySaving.value = true
  try {
    await trackApi.updateRule(legacyForm.value.id, {
      name,
      effective_from: legacyForm.value.effective_from,
      step_up_token: legacyToken.value,
    })
    ElMessage.success('旧规则信息已临时修改，规则保持只读')
    legacyToken.value = ''
    legacyDialogVisible.value = false
    await loadRules()
  } catch (e) {
    // 错误由全局拦截器提示；凭证可能已过期/已使用，需要重新验证
    console.error('旧规则临时修改失败:', e)
  } finally {
    legacySaving.value = false
  }
}

onMounted(() => {
  // 组列表用于条线组序列选择与人数展示；规则数据独立加载
  staffStore.loadAll()
  loadRules()
})
</script>

<template>
  <div class="page">
    <!-- 页头 -->
    <div class="page-head">
      <div>
        <h1 class="page-title">排班规则</h1>
        <p class="page-desc">
          {{ canEdit ? '按生效月管理规则版本与条线轮转配置；值班组与人员在「人员管理」维护' : '查看各生效月的规则版本与条线轮转配置（只读）' }}
        </p>
      </div>
      <button v-if="canEdit" class="btn-primary" @click="openRuleEditor()">
        <el-icon><Plus /></el-icon>新增规则版本
      </button>
    </div>

    <!-- 只读查看提示：员工账号登录后不显示任何写入口 -->
    <div v-if="!canEdit" class="notice notice-info">
      <el-icon class="mt-0.5 shrink-0"><View /></el-icon>
      <span>
        <span class="font-semibold">只读查看</span> · 当前为员工账号，仅可查看规则版本与条线配置；新增、编辑、锁定与删除需管理员操作
      </span>
    </div>

    <!-- 说明 -->
    <div class="notice">
      <el-icon class="mt-0.5 shrink-0"><InfoFilled /></el-icon>
      <div>
        覆盖网格按「日期性质 × 班次时段」逐格归属，是归属的唯一来源：每一格（某日期性质下的某一个时段）最多归属一条线，也可设为「无需值班」或留空（留空仅提醒，生成时该时段留空）。同一日期性质下，日间、夜间及其他自定义时段可分别归属不同条线。配置修改在「编辑配置」弹窗中一次原子保存。
      </div>
    </div>

    <!-- 规则版本列表 -->
    <div v-if="!rules.length" class="card p-10 text-center text-[13px]" style="color: var(--color-faint)">
      暂无规则版本
    </div>

    <div class="space-y-3">
      <div
        v-for="rule in rules"
        :key="rule.id"
        class="card p-4"
      >
        <!-- 规则版本头部 -->
        <div class="flex items-start justify-between mb-3 gap-2 flex-wrap">
          <div class="flex items-center gap-2 flex-wrap min-w-0">
            <span class="text-[15px] font-semibold" style="color: var(--color-text)">{{ rule.name }}</span>
            <span class="text-xs" style="color: var(--color-faint)">{{ rule.display_effective_from || rule.effective_from }} 起生效</span>
            <span v-if="!rule.legacy && rule.slots.length" class="text-xs" style="color: var(--color-faint)">
              时段：{{ rule.slots.map((s) => s.name).join(' / ') }}
            </span>
            <span class="pill" :class="ruleStatus(rule).cls">{{ ruleStatus(rule).text }}</span>
            <span v-if="rule.locked" class="pill pill-warning">
              <el-icon><Lock /></el-icon>已锁定
            </span>
            <span v-if="!rule.legacy && ruleCoverageWarnings(rule).length" class="pill pill-warning">
              <el-icon><WarningFilled /></el-icon>{{ ruleCoverageWarnings(rule).length }} 个时段未安排
            </span>
          </div>
          <div v-if="canEdit" class="flex items-center gap-1.5 shrink-0">
            <template v-if="rule.legacy">
              <button
                class="btn-warning btn-xs"
                title="需管理员密码 + 确认短句，修改一次后恢复只读"
                @click="openLegacyStepUp(rule)"
              >
                <el-icon><Lock /></el-icon>临时修改
              </button>
            </template>
            <template v-else-if="!rule.locked">
              <button class="btn-ghost btn-xs" @click="openRuleEditor(rule)">
                <el-icon><Edit /></el-icon>编辑配置
              </button>
              <button class="btn-warning btn-xs" @click="toggleRuleLock(rule)">
                <el-icon><Lock /></el-icon>锁定
              </button>
              <button class="btn-danger-ghost btn-xs" @click="removeRule(rule)">
                <el-icon><Delete /></el-icon>删除
              </button>
            </template>
            <template v-else>
              <button class="btn-warning btn-xs" @click="toggleRuleLock(rule)">
                <el-icon><Unlock /></el-icon>解锁
              </button>
            </template>
          </div>
        </div>

        <!-- 旧单线规则：只读（可二次验证后临时修改） -->
        <div v-if="rule.legacy" class="rounded-md bg-[#f7f8fa] px-3 py-2 text-xs leading-relaxed" style="color: var(--color-muted)">
          所有日期共用全局组顺序轮转，仅用于历史月份补排。规则配置与已封印排班默认只读；如需修订，点击「临时修改」完成管理员二次验证，修改仅本次有效并写入审计。
        </div>

        <!-- 条线规则（只读展示） -->
        <template v-else>
          <div v-if="rule.locked" class="notice notice-warning">
            <el-icon class="mt-0.5 shrink-0"><Lock /></el-icon>
            <span>规则版本已锁定，配置只读；解锁后可重新编辑。</span>
          </div>

          <!-- 覆盖网格 -->
          <div class="mb-3">
            <div class="section-label mb-1.5">覆盖安排（日期性质 × 时段）</div>
            <div class="rounded-md overflow-hidden" style="border: 1px solid var(--color-border)">
              <div class="grid text-xs bg-[#f7f8fa]" :style="coverageGridStyle(rule.slots.length)" style="border-bottom: 1px solid var(--color-border)">
                <div class="px-2.5 py-1.5 font-medium" style="color: var(--color-muted)">日期性质</div>
                <div v-for="slot in rule.slots" :key="slot.code" class="px-2.5 py-1.5 font-medium" style="color: var(--color-text-secondary)">
                  {{ slot.name }}
                </div>
                <div v-if="!rule.slots.length" class="px-2.5 py-1.5" style="color: var(--color-faint)">未配置时段</div>
              </div>
              <div
                v-for="dt in DAY_TYPE_META"
                :key="dt.value"
                class="grid last:border-b-0"
                :style="coverageGridStyle(rule.slots.length)"
                style="border-bottom: 1px solid var(--color-surface-sunken)"
              >
                <div class="px-2.5 py-2 text-xs font-medium" style="color: var(--color-muted)">{{ dt.label }}</div>
                <div v-for="slot in rule.slots" :key="slot.code" class="px-2 py-1.5 min-w-0">
                  <span
                    class="pill max-w-full"
                    :class="ruleCellInfo(rule, dt.value, slot.code).pillCls"
                    :title="ruleCellInfo(rule, dt.value, slot.code).label"
                  >
                    <span
                      v-if="ruleCellInfo(rule, dt.value, slot.code).trackIndex >= 0"
                      class="w-1.5 h-1.5 rounded-full shrink-0"
                      :class="trackPalette(ruleCellInfo(rule, dt.value, slot.code).trackIndex).dot"
                    ></span>
                    <span class="truncate">{{ ruleCellInfo(rule, dt.value, slot.code).label }}</span>
                  </span>
                </div>
              </div>
            </div>
            <div v-if="ruleCoverageWarnings(rule).length" class="notice notice-warning mt-2">
              <el-icon class="mt-0.5 shrink-0"><WarningFilled /></el-icon>
              <div>
                <span class="font-semibold">未安排提醒（不阻止保存与生成）：</span>
                {{ ruleCoverageWarnings(rule).map((w) => w.message).join('；') }}
              </div>
            </div>
          </div>

          <div v-if="!rule.tracks.length" class="text-xs mb-2" style="color: var(--color-muted)">
            尚未添加条线；覆盖网格中未安排的时段生成时留空，也可以将不需要值班的时段设为「无需值班」。
          </div>
          <div class="grid md:grid-cols-2 gap-2.5">
            <div
              v-for="(track, tIdx) in rule.tracks"
              :key="track.id"
              class="rounded-md p-3"
              :style="track._groups.length ? 'border: 1px solid var(--color-border)' : 'border: 1px dashed var(--color-border-strong)'"
            >
              <div class="flex items-center gap-1.5 mb-2 min-w-0">
                <span class="w-2 h-2 rounded-full shrink-0" :class="trackPalette(tIdx).dot"></span>
                <span class="text-[13px] font-semibold truncate" style="color: var(--color-text)">{{ track.name }}</span>
                <span class="text-xs shrink-0" style="color: var(--color-faint)">{{ track._groups.length }} 个组</span>
              </div>

              <div class="flex items-start gap-1.5 flex-wrap mb-2">
                <span class="text-xs shrink-0" style="color: var(--color-faint)">负责范围</span>
                <span
                  v-for="row in trackCoverageRows(rule, track)"
                  :key="row.dayType"
                  class="pill"
                  :class="trackPalette(tIdx).chip"
                >
                  {{ row.label }} · {{ row.slotLabel }}
                </span>
                <span v-if="!trackCoverageRows(rule, track).length" class="text-xs" style="color: var(--color-warning)">
                  尚未分配负责任意时段
                </span>
              </div>

              <div>
                <div class="text-xs mb-1" style="color: var(--color-muted)">组轮转顺序</div>
                <div v-if="track._groups.length" class="flex flex-wrap gap-1">
                  <div
                    v-for="element in track._groups"
                    :key="element.group_id"
                    class="px-2 py-0.5 rounded text-xs flex items-center gap-1"
                    :class="[trackPalette(tIdx).solid, memberCountOf(element.group_id) === 0 ? 'opacity-55' : '']"
                  >
                    <span class="text-[10px] opacity-80 font-semibold num">{{ element.order }}</span>
                    <span>{{ element.group_name }}</span>
                    <span class="opacity-75 num">{{ memberCountOf(element.group_id) }}</span>
                  </div>
                </div>
                <div v-else class="text-xs" style="color: var(--color-faint)">尚未选择组</div>
              </div>
            </div>
          </div>
        </template>
      </div>
    </div>

    <!-- 规则版本编辑弹窗
         结构：① 基本信息 → ② 班次时段 → ③ 条线与组（左列表 / 右详情 主从）→ ④ 覆盖安排（逐格下拉）
         条线与组的配置只显示「当前选中条线」的一份，不再每条线重复一整面组墙 -->
    <el-dialog
      v-model="ruleDialogVisible"
      :title="ruleDialogTitle"
      width="1080px"
      top="4vh"
      :close-on-click-modal="false"
    >
      <div class="space-y-3 max-h-[74vh] overflow-y-auto pr-1">
        <!-- ① 基本信息 -->
        <section class="rounded-lg p-3" style="border: 1px solid var(--color-border)">
          <div class="section-title mb-2">① 基本信息</div>
          <el-form label-position="top">
            <div class="grid md:grid-cols-2 gap-3">
              <el-form-item label="规则名称" required>
                <el-input v-model="ruleDraft.name" placeholder="如：双条线轮转" maxlength="30" />
              </el-form-item>
              <el-form-item label="生效月份" required>
                <el-date-picker
                  v-model="ruleDraft.effective_from"
                  type="month"
                  value-format="YYYY-MM"
                  format="YYYY 年 M 月"
                  placeholder="选择生效月份"
                  :clearable="false"
                  style="width: 100%"
                />
                <div class="text-xs mt-1" style="color: var(--color-faint)">该月起（含）按此规则版本生成排班，之前月份不受影响</div>
              </el-form-item>
            </div>
          </el-form>
        </section>

        <!-- ② 班次时段（规则版本级，默认由后端下发日间/夜间） -->
        <section class="rounded-lg p-3" style="border: 1px solid var(--color-border)">
          <div class="flex items-center justify-between mb-2 gap-2">
            <div>
              <div class="section-title">② 班次时段</div>
              <div class="text-xs mt-0.5" style="color: var(--color-faint)">
                可改名或增删，至少保留一个；删除时段会同时清除覆盖网格中对应的格
              </div>
            </div>
            <button class="btn-ghost btn-xs shrink-0" @click="addDraftSlot">
              <el-icon><Plus /></el-icon>新增时段
            </button>
          </div>
          <div v-if="!ruleDraft.slots.length" class="text-xs" style="color: var(--color-warning)">
            至少需要保留一个班次时段，请点击「新增时段」
          </div>
          <div class="flex flex-wrap gap-2">
            <div
              v-for="(slot, sIdx) in ruleDraft.slots"
              :key="slot.code"
              class="flex items-center gap-1.5 bg-[#f7f8fa] rounded-md px-2 py-1"
            >
              <el-input
                v-model="slot.name"
                size="small"
                maxlength="20"
                placeholder="时段名称"
                style="width: 110px"
              />
              <button
                class="btn-danger-ghost btn-xs shrink-0"
                @click="removeDraftSlot(sIdx)"
              >
                删除
              </button>
            </div>
          </div>
        </section>

        <!-- ③ 条线与组：左列表 / 右详情 -->
        <section>
          <div class="flex items-center justify-between gap-2 flex-wrap mb-2">
            <div class="flex items-center gap-2 flex-wrap">
              <div class="section-title">③ 条线与组</div>
              <span v-if="newDraftTrackCount" class="pill pill-warning">{{ newDraftTrackCount }} 条新增 · 未保存</span>
              <span class="text-xs" style="color: var(--color-faint)">共 {{ ruleDraft.tracks.length }} 条</span>
            </div>
            <button class="btn-soft btn-xs" @click="addDraftTrack">
              <el-icon><Plus /></el-icon>新增条线
            </button>
          </div>

          <div class="notice mb-2">
            草稿模式：可连续新增多条条线，不影响线上配置；点击底部「保存」时统一校验并原子生效，取消或关闭弹窗将丢弃全部草稿。
          </div>

          <div class="grid lg:grid-cols-[250px_1fr] gap-3 items-start">
            <!-- 左：条线列表 -->
            <div
              class="rounded-lg p-1.5 space-y-1"
              style="border: 1px solid var(--color-border); background: var(--color-surface-sunken, #f7f8fa)"
            >
              <div
                v-for="(track, tIdx) in ruleDraft.tracks"
                :key="track._key"
                class="rounded-md px-2 py-1.5 cursor-pointer transition-colors"
                :class="tIdx === activeTrackIdx
                  ? 'bg-white ring-1 ring-inset ring-[#3f4bd0]'
                  : 'hover:bg-white/70'"
                @click="selectTrack(tIdx)"
              >
                <div class="flex items-center gap-1.5">
                  <span class="w-2.5 h-2.5 rounded-full shrink-0" :class="trackPalette(tIdx).dot"></span>
                  <span class="text-[13px] font-medium truncate flex-1" style="color: var(--color-text)">
                    {{ track.name.trim() || `未命名条线 ${tIdx + 1}` }}
                  </span>
                  <span class="num text-[11px] shrink-0" style="color: var(--color-faint)">{{ track._groups.length }} 组</span>
                  <span
                    class="cursor-pointer text-xs opacity-40 hover:opacity-100 shrink-0"
                    style="color: var(--color-danger)"
                    title="删除该条线"
                    @click.stop="removeDraftTrack(tIdx)"
                  >×</span>
                </div>
                <div class="text-[11px] mt-0.5 truncate" style="color: var(--color-faint)">
                  {{ trackCoverageSummary(track) }}
                </div>
              </div>
              <div
                v-if="!ruleDraft.tracks.length"
                class="text-xs p-3 text-center"
                style="color: var(--color-muted)"
              >
                尚未添加条线，点击右上角「新增条线」开始配置（不添加条线也能保存，此时所有时段按网格留空 / 无需值班处理）
              </div>
            </div>

            <!-- 右：当前条线详情 -->
            <div v-if="activeTrack" class="rounded-lg p-3" style="border: 1px solid var(--color-border)">
              <div class="flex items-center gap-2 mb-3 flex-wrap">
                <span class="w-2.5 h-2.5 rounded-full shrink-0" :class="trackPalette(activeTrackIdx).dot"></span>
                <span class="text-xs shrink-0" style="color: var(--color-faint)">条线 {{ activeTrackIdx + 1 }}</span>
                <el-input
                  v-model="activeTrack.name"
                  placeholder="条线名称，例如：周末日间线"
                  size="small"
                  maxlength="30"
                  class="flex-1 min-w-[180px]"
                />
                <span v-if="!activeTrack.id" class="pill pill-warning shrink-0">新增 · 未保存</span>
                <span v-else class="pill pill-neutral shrink-0">已保存</span>
                <button class="btn-ghost btn-xs shrink-0" @click="scrollToCoverageGrid">
                  去分配时段 ↓
                </button>
              </div>

              <div class="mb-3">
                <div class="text-xs mb-1" style="color: var(--color-muted)">
                  组轮转顺序
                  <span v-if="activeTrack._groups.length > 1" style="color: var(--color-faint)">
                    （拖拽调整；排班从该顺序的首个有效组开始，之后按月自动续接；仅影响本条线，不改全局组顺序）
                  </span>
                </div>
                <draggable
                  v-model="activeTrack._groups"
                  item-key="group_id"
                  class="flex flex-wrap gap-1.5 min-h-[28px]"
                  @end="onDraftGroupsDragEnd(activeTrack)"
                >
                  <template #item="{ element }">
                    <div
                      class="px-2 py-1 rounded-md text-xs flex items-center gap-1"
                      :class="[trackPalette(activeTrackIdx).solid, memberCountOf(element.group_id) === 0 ? 'opacity-55' : '']"
                    >
                      <span class="text-[10px] opacity-80 font-semibold num">{{ element.order }}</span>
                      <span class="cursor-grab active:cursor-grabbing opacity-60">⋮⋮</span>
                      <span>{{ element.group_name }}</span>
                      <span class="opacity-75 num">{{ memberCountOf(element.group_id) }}</span>
                      <span
                        class="ml-0.5 cursor-pointer opacity-70 hover:!opacity-100"
                        @click="toggleDraftGroup(activeTrack, { id: element.group_id, name: element.group_name })"
                      >×</span>
                    </div>
                  </template>
                </draggable>
                <div v-if="!activeTrack._groups.length" class="text-xs" style="color: var(--color-faint)">
                  尚未选择组：在下方点击组标签即可加入
                </div>
              </div>

              <div>
                <div class="flex items-center justify-between mb-1">
                  <span class="text-xs" style="color: var(--color-muted)">全部组（点击加入 / 移出本条线）</span>
                  <div class="flex items-center gap-1.5">
                    <button class="btn-ghost btn-xs" @click="selectAllDraftGroups(activeTrack)">全选</button>
                    <button class="btn-ghost btn-xs" @click="clearDraftGroups(activeTrack)">清空</button>
                  </div>
                </div>
                <div class="flex flex-wrap gap-1.5 rounded-md p-2 max-h-40 overflow-y-auto bg-[#f7f8fa]">
                  <button
                    v-for="g in groups"
                    :key="g.id"
                    type="button"
                    class="px-2 py-1 rounded-md text-xs flex items-center gap-1 transition-colors"
                    :class="isGroupInTrack(activeTrack, g.id)
                      ? trackPalette(activeTrackIdx).solid
                      : 'bg-white text-[#3f4652] hover:bg-[#eff1f5]'"
                    :style="isGroupInTrack(activeTrack, g.id) ? '' : 'border: 1px solid var(--color-border)'"
                    @click="toggleDraftGroup(activeTrack, g)"
                  >
                    <span>{{ g.name }}</span>
                    <span class="opacity-60 num">{{ g.employee_count || 0 }}</span>
                  </button>
                  <span v-if="!groups.length" class="text-xs" style="color: var(--color-faint)">暂无值班组</span>
                </div>
              </div>
            </div>

            <div
              v-else
              class="rounded-lg p-6 text-center text-xs"
              style="color: var(--color-muted); border: 1px dashed var(--color-border-strong)"
            >
              左侧还没有条线。点击「新增条线」后，在这里配置它的名称与组轮转顺序。
            </div>
          </div>
        </section>

        <!-- ④ 覆盖安排（日期性质 × 时段）：逐格下拉选择 -->
        <section ref="coverageGridRef" class="rounded-lg p-3 scroll-mt-4" style="border: 1px solid var(--color-border)">
          <div class="mb-2">
            <div class="section-title">④ 覆盖安排（日期性质 × 时段）</div>
            <div class="text-xs leading-relaxed mt-0.5" style="color: var(--color-faint)">
              每一格单独选择归属：某条线、无需值班，或留作「未安排」（仅提醒，不阻止保存，生成时留空）。
            </div>
          </div>

          <div class="rounded-md overflow-hidden" style="border: 1px solid var(--color-border)">
            <div class="grid text-xs bg-[#f7f8fa]" :style="coverageGridStyle(ruleDraft.slots.length, '112px', '160px')" style="border-bottom: 1px solid var(--color-border)">
              <div class="px-2.5 py-2 font-medium" style="color: var(--color-muted)">日期性质</div>
              <div v-for="slot in ruleDraft.slots" :key="slot.code" class="px-2.5 py-2 font-medium" style="color: var(--color-text-secondary)">
                {{ slot.name.trim() || '未命名时段' }}
              </div>
              <div v-if="!ruleDraft.slots.length" class="px-2.5 py-2" style="color: var(--color-faint)">请先在上方添加时段</div>
            </div>
            <div
              v-for="dt in DAY_TYPE_META"
              :key="dt.value"
              class="grid last:border-b-0"
              :style="coverageGridStyle(ruleDraft.slots.length, '112px', '160px')"
              style="border-bottom: 1px solid var(--color-surface-sunken)"
            >
              <div class="px-2.5 py-2 text-xs font-medium flex items-center" style="color: var(--color-muted)">{{ dt.label }}</div>
              <div v-for="slot in ruleDraft.slots" :key="slot.code" class="p-1 min-w-0">
                <div
                  class="flex items-center gap-1 rounded-md border px-1.5 py-0.5 transition-colors"
                  :class="cellWrapClass(dt.value, slot.code)"
                >
                  <span class="w-1.5 h-1.5 rounded-full shrink-0" :class="cellDotClass(dt.value, slot.code)"></span>
                  <el-select
                    :model-value="getDraftCell(dt.value, slot.code)"
                    size="small"
                    class="flex-1 min-w-0 draft-cell-select"
                    placeholder="未安排"
                    @update:model-value="(v) => setDraftPlanCell(dt.value, slot.code, v)"
                  >
                    <el-option v-for="opt in draftPlanOptions" :key="opt.value" :label="opt.label" :value="opt.value">
                      <div class="flex items-center gap-2">
                        <span
                          class="inline-block w-1.5 h-1.5 rounded-full"
                          :class="opt.kind === 'track' ? trackPalette(opt.trackIndex).dot : opt.kind === 'off' ? 'bg-gray-400' : 'bg-amber-500'"
                        ></span>
                        <span :class="opt.kind === 'unset' ? 'text-[#8a5218]' : opt.kind === 'off' ? 'text-[#6f7785]' : ''">{{ opt.label }}</span>
                      </div>
                    </el-option>
                  </el-select>
                </div>
              </div>
            </div>
          </div>

          <div v-if="draftCoverageWarnings.length" class="notice notice-warning mt-2">
            <el-icon class="mt-0.5 shrink-0"><WarningFilled /></el-icon>
            <div>
              <span class="font-semibold">未安排提醒（不阻止保存）：</span>
              {{ draftCoverageWarnings.map((w) => w.message).join('；') }}。如这些时段不需要值班，请将对应格改为「无需值班」。
            </div>
          </div>
          <div v-else class="notice notice-success mt-2">
            <el-icon class="mt-0.5 shrink-0"><CircleCheckFilled /></el-icon>
            <div>全部时段均已明确归属条线或设为「无需值班」，无未安排提醒。</div>
          </div>
        </section>
      </div>
      <template #footer>
        <div class="flex items-center justify-between gap-3 flex-wrap">
          <div class="text-xs text-left" style="color: var(--color-muted)">
            共 {{ ruleDraft.tracks.length }} 条条线<span v-if="newDraftTrackCount">（其中 {{ newDraftTrackCount }} 条新增未保存）</span>
            <span v-if="draftCoverageWarnings.length" style="color: var(--color-warning)"> · {{ draftCoverageWarnings.length }} 个时段未安排（不阻止保存）</span>
          </div>
          <div class="flex items-center gap-2">
            <button class="btn-ghost" @click="ruleDialogVisible = false">取消并丢弃草稿</button>
            <button class="btn-primary" :disabled="ruleSaving" @click="saveRuleDraft">
              {{ ruleSaving ? '保存中...' : (ruleDraft.id ? '保存全部更改' : '创建规则版本') }}
            </button>
          </div>
        </div>
      </template>
    </el-dialog>

    <!-- 管理员二次验证（旧规则临时修改） -->
    <StepUpDialog
      v-model="stepUpVisible"
      :scope="stepUpScope"
      description="旧单线规则为历史存档。验证通过后本次仅可提交一次修改，保存后立即恢复只读并写入审计记录。"
      @verified="onLegacyStepUpVerified"
    />

    <!-- 旧规则信息临时修改（一次性：保存后恢复只读） -->
    <el-dialog
      v-model="legacyDialogVisible"
      title="临时修改旧规则信息"
      width="480px"
      :close-on-click-modal="false"
      @closed="onLegacyDialogClosed"
    >
      <div class="space-y-3">
        <div class="notice notice-warning">
          <el-icon class="mt-0.5 shrink-0"><Lock /></el-icon>
          <div>
            <div class="font-semibold">管理员二次验证已通过（本次仅可提交一次）</div>
            <div>保存后旧规则立即恢复只读，本次修改会写入审计记录；如保存失败需重新验证。</div>
          </div>
        </div>
        <el-form label-position="top">
          <el-form-item label="规则名称" required>
            <el-input v-model="legacyForm.name" maxlength="30" placeholder="旧规则名称" />
          </el-form-item>
          <el-form-item label="生效月份" required>
            <el-date-picker
              v-model="legacyForm.effective_from"
              type="month"
              value-format="YYYY-MM"
              format="YYYY 年 M 月"
              placeholder="选择生效月份"
              :clearable="false"
              style="width: 100%"
            />
            <div class="text-xs mt-1" style="color: var(--color-faint)">旧规则通常用于历史月份补排，修改生效月份会影响历史月份适用规则，请谨慎操作。</div>
          </el-form-item>
        </el-form>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="legacyDialogVisible = false">取消</button>
        <button class="btn-warning-solid ml-2" :disabled="legacySaving" @click="saveLegacyRule">
          {{ legacySaving ? '保存中...' : '确认临时修改' }}
        </button>
      </template>
    </el-dialog>
  </div>
</template>
