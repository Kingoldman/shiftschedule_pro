<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import dayjs from 'dayjs'
import * as XLSX from 'xlsx'
import { dayApi } from '@/api/day'
import { scheduleApi } from '@/api/schedule'
import { useAuthStore } from '@/stores/auth'
import { parseDateStr, CHINESE_HOLIDAYS } from '@/utils/format'

const authStore = useAuthStore()
const canEdit = computed(() => authStore.canEdit)

const currentMonth = ref(dayjs())
const monthPickerValue = computed({
  get: () => currentMonth.value.toDate(),
  set: (d) => { if (d) currentMonth.value = dayjs(d) }
})
const days = ref([])
const loading = ref(false)
const monthHasSchedule = ref(false)
const canEditDays = computed(() => canEdit.value && !monthHasSchedule.value)

const selectedDates = ref(new Set())

// localStorage 缓存
const DAY_CACHE_KEY = 'day_info_cache'
const DAY_CACHE_TTL = 5 * 60 * 1000 // 5 分钟有效期
const SCHEDULE_CACHE_KEY = 'shift_schedule_cache' // 排班页缓存键（跨页失效用）

function getDayCacheMap() {
  try {
    return new Map(JSON.parse(localStorage.getItem(DAY_CACHE_KEY) || '[]'))
  } catch { return new Map() }
}
function saveDayCacheMap(map) {
  try {
    const entries = [...map.entries()]
    if (entries.length > 12) entries.splice(0, entries.length - 12)
    localStorage.setItem(DAY_CACHE_KEY, JSON.stringify(entries))
  } catch {}
}
// 跨页失效：修改日期属性后，同步清除排班页（ScheduleMake）缓存中对应月份的数据
// 因为 ScheduleMake 缓存了 days 的副本，日期属性变化后需重新拉取
function invalidateScheduleCache(monthKeys) {
  try {
    const raw = JSON.parse(localStorage.getItem(SCHEDULE_CACHE_KEY) || '[]')
    const entries = raw.filter(([k]) => !monthKeys.includes(k))
    if (entries.length !== raw.length) {
      localStorage.setItem(SCHEDULE_CACHE_KEY, JSON.stringify(entries))
    }
  } catch {}
}

// 当前选中的日期性质
const activeDayType = ref('holiday')
const holidayRemark = ref('')
const dayTypeOptions = [
  { value: 'workday', label: '工作日', color: 'bg-gray-100 text-gray-600' },
  { value: 'weekend', label: '周末', color: 'bg-blue-100 text-blue-700' },
  { value: 'holiday', label: '节假日', color: 'bg-red-100 text-red-600' },
  { value: 'vacation', label: '调休补班', color: 'bg-orange-100 text-orange-600' },
]

// 节假日名称下拉选项：中国法定节假日 + 自定义输入
const holidayOptions = CHINESE_HOLIDAYS.map(h => ({ value: h, label: h }))
const customHolidayInput = ref('')

function onHolidaySelect(val) {
  holidayRemark.value = val
}

async function loadDays(forceRefresh = false) {
  loading.value = true
  selectedDates.value.clear()
  try {
    const y = currentMonth.value.year()
    const m = currentMonth.value.month() + 1
    const cacheKey = `${y}-${m}`

    // 排班状态始终实时检查（不缓存），因为决定了日期属性是否可编辑
    try {
      const schedule = await scheduleApi.get(y, m)
      monthHasSchedule.value = !!schedule
    } catch {
      monthHasSchedule.value = false
    }

    if (!forceRefresh) {
      const cacheMap = getDayCacheMap()
      if (cacheMap.has(cacheKey)) {
        const cached = cacheMap.get(cacheKey)
        // TTL 检查：超过有效期则丢弃缓存，重新请求
        if (cached.ts && Date.now() - cached.ts < DAY_CACHE_TTL) {
          days.value = cached.days
          return
        }
        // 缓存过期，清除旧条目
        cacheMap.delete(cacheKey)
        saveDayCacheMap(cacheMap)
      }
    }

    const data = await dayApi.listByMonth(y, m)
    days.value = data
    const cacheMap = getDayCacheMap()
    cacheMap.set(cacheKey, { days: data, ts: Date.now() })
    saveDayCacheMap(cacheMap)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  loadDays()
  // 预先拉一次已修改清单，供「年度修改记录」按钮显示当年天数
  loadAllModified()
})
// 注意：不能直接 watch(currentMonth, loadDays)，因为 watch 回调签名是 (newVal, oldVal)，
// loadDays 的 forceRefresh 参数会被误传为 dayjs 对象（truthy），导致缓存逻辑被跳过
watch(currentMonth, () => loadDays())

// 日历表格数据
const calendarCells = computed(() => {
  const start = currentMonth.value.startOf('month')
  const startDay = start.day()
  const leadingDays = startDay === 0 ? 6 : startDay - 1
  const daysInMonth = currentMonth.value.daysInMonth()
  const cells = []
  for (let i = 0; i < leadingDays; i++) {
    const d = start.subtract(leadingDays - i, 'day')
    cells.push({ date: d, inMonth: false, info: null })
  }
  for (let i = 1; i <= daysInMonth; i++) {
    const d = currentMonth.value.date(i)
    const info = days.value.find((x) => dayjs(x.date).isSame(d, 'day'))
    cells.push({ date: d, inMonth: true, info })
  }
  const remaining = 42 - cells.length
  for (let i = 1; i <= remaining; i++) {
    const d = start.add(daysInMonth + i - 1, 'day')
    cells.push({ date: d, inMonth: false, info: null })
  }
  return cells
})

const weekDays = ['一', '二', '三', '四', '五', '六', '日']

function weekdayName(dateStr) {
  const d = dayjs(dateStr).day()
  return ['日', '一', '二', '三', '四', '五', '六'][d]
}

function dayTypeClass(dayType) {
  return dayTypeOptions.find((o) => o.value === dayType)?.color || ''
}

function dayTypeLabel(dayType) {
  return dayTypeOptions.find((o) => o.value === dayType)?.label || ''
}

/** 日历格子和导出中的显示：节假日只显示名称，其他显示性质标签 */
function dayDisplay(info) {
  if (!info) return ''
  if (info.day_type === 'holiday' && info.remark) return info.remark
  return dayTypeLabel(info.day_type)
}

/** 判断某日期是否被修改过（与默认状态不一致）
 *  默认状态：周六/周日=weekend，其余=workday，无备注
 */
function isModified(info) {
  if (!info) return false
  const d = dayjs(info.date)
  const defaultType = (d.day() === 0 || d.day() === 6) ? 'weekend' : 'workday'
  if (info.day_type !== defaultType) return true
  if (info.remark && info.remark.trim()) return true
  return false
}

// 仅查看已修改日期
const showModifiedOnly = ref(false)

// 当月已修改日期列表
const modifiedDays = computed(() => {
  return days.value.filter(d => isModified(d))
})

// 过滤后的日历高亮：是否高亮显示已修改日期
const highlightModified = ref(true)

// ===== 已修改日期：按年度查看（日期一般按整年设置） =====
const modifiedDialogVisible = ref(false)
const allModifiedDays = ref([])
const modifiedLoading = ref(false)
const MODIFIED_ALL_YEARS = 'all'
const modifiedYear = ref(dayjs().year())

async function loadAllModified() {
  try {
    const data = await dayApi.listModified()
    allModifiedDays.value = data || []
  } catch {
    // 保留已有数据，避免弹窗闪空
  }
}

// 年份选项：数据里出现过的年份 + 当前查看月份所在年份，倒序
const modifiedYearOptions = computed(() => {
  const ys = new Set(
    allModifiedDays.value.map((d) => Number(String(d.date).slice(0, 4)))
  )
  ys.add(currentMonth.value.year())
  return [...ys].filter((y) => !Number.isNaN(y)).sort((a, b) => b - a)
})
function modifiedYearCount(year) {
  const prefix = `${year}-`
  return allModifiedDays.value.filter((d) => d.date.startsWith(prefix)).length
}
const currentYearModifiedCount = computed(() =>
  modifiedYearCount(currentMonth.value.year())
)
const filteredModifiedDays = computed(() => {
  if (modifiedYear.value === MODIFIED_ALL_YEARS) return allModifiedDays.value
  const prefix = `${modifiedYear.value}-`
  return allModifiedDays.value.filter((d) => d.date.startsWith(prefix))
})
// 所选年度 12 个月的修改天数分布，点有修改的月份直接跳到该月日历
const modifiedMonthStats = computed(() => {
  if (modifiedYear.value === MODIFIED_ALL_YEARS) return []
  const counts = Array.from({ length: 12 }, () => 0)
  for (const d of filteredModifiedDays.value) {
    const m = Number(String(d.date).slice(5, 7))
    if (m >= 1 && m <= 12) counts[m - 1]++
  }
  return counts
})
function jumpToModifiedMonth(month) {
  currentMonth.value = dayjs(
    `${modifiedYear.value}-${String(month).padStart(2, '0')}-01`
  )
  showModifiedOnly.value = true
  modifiedDialogVisible.value = false
}

async function openModifiedDialog() {
  // 默认看当前查看月份所在年度；该年没有修改时自动切到最近有修改的年份
  modifiedYear.value = currentMonth.value.year()
  modifiedDialogVisible.value = true
  modifiedLoading.value = true
  try {
    await loadAllModified()
    if (
      modifiedYearCount(modifiedYear.value) === 0 &&
      allModifiedDays.value.length > 0
    ) {
      const latest = modifiedYearOptions.value.find(
        (y) => modifiedYearCount(y) > 0
      )
      if (latest) modifiedYear.value = latest
    }
  } finally {
    modifiedLoading.value = false
  }
}

function toggleSelect(dateStr) {
  if (!canEditDays.value) return
  if (selectedDates.value.has(dateStr)) {
    selectedDates.value.delete(dateStr)
  } else {
    selectedDates.value.add(dateStr)
  }
}

async function batchSetDayType() {
  if (!canEditDays.value) return
  if (selectedDates.value.size === 0) {
    ElMessage.warning('请先选择日期')
    return
  }
  // 节假日必须输入名称
  if (activeDayType.value === 'holiday' && !holidayRemark.value.trim()) {
    ElMessage.warning('请输入节假日名称（如：劳动节、中秋节），或从下拉选项中选择')
    return
  }
  const remark = activeDayType.value === 'holiday' ? holidayRemark.value.trim() : null
  const items = Array.from(selectedDates.value).map((d) => ({
    date: d,
    day_type: activeDayType.value,
    remark,
  }))
  try {
    await dayApi.batchUpdate(items)
    ElMessage.success(`已将 ${items.length} 天设为「${remark || dayTypeLabel(activeDayType.value)}」`)
    const y = currentMonth.value.year()
    const m = currentMonth.value.month() + 1
    const cacheMap = getDayCacheMap()
    cacheMap.delete(`${y}-${m}`)
    saveDayCacheMap(cacheMap)
    invalidateScheduleCache([`${y}-${m}`])
    await loadDays(true)
    loadAllModified()
  } catch (e) { console.error('操作失败:', e) }
}

/** 计算某日期的默认性质：周六/周日=weekend，其余=workday */
function defaultDayType(dateStr) {
  const d = dayjs(dateStr)
  return (d.day() === 0 || d.day() === 6) ? 'weekend' : 'workday'
}

/** 重置选中的日期为默认状态（工作日/周末，无备注） */
async function resetSelectedToDefault() {
  if (!canEditDays.value) return
  if (selectedDates.value.size === 0) {
    ElMessage.warning('请先选择日期')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确认将选中的 ${selectedDates.value.size} 天重置为默认状态（工作日/周末，清除节假日和调休）？`,
      '重置确认',
      { type: 'warning', confirmButtonText: '确认重置', cancelButtonText: '取消' }
    )
  } catch { return }
  const items = Array.from(selectedDates.value).map((d) => ({
    date: d,
    day_type: defaultDayType(d),
    remark: null,
  }))
  try {
    await dayApi.batchUpdate(items)
    ElMessage.success(`已重置 ${items.length} 天为默认状态`)
    const y = currentMonth.value.year()
    const m = currentMonth.value.month() + 1
    const cacheMap = getDayCacheMap()
    cacheMap.delete(`${y}-${m}`)
    saveDayCacheMap(cacheMap)
    invalidateScheduleCache([`${y}-${m}`])
    await loadDays(true)
    loadAllModified()
  } catch (e) { console.error('操作失败:', e) }
}

/** 重置当月所有日期为默认状态 */
async function resetMonthToDefault() {
  if (!canEditDays.value) return
  try {
    await ElMessageBox.confirm(
      `确认将 ${currentMonth.value.format('YYYY年M月')} 所有日期重置为默认状态？此操作将清除该月所有节假日、调休补班设置。`,
      '重置当月',
      { type: 'warning', confirmButtonText: '确认重置', cancelButtonText: '取消' }
    )
  } catch { return }
  const daysInMonth = currentMonth.value.daysInMonth()
  const items = []
  for (let i = 1; i <= daysInMonth; i++) {
    const d = currentMonth.value.date(i)
    items.push({
      date: d.format('YYYY-MM-DD'),
      day_type: defaultDayType(d.format('YYYY-MM-DD')),
      remark: null,
    })
  }
  try {
    await dayApi.batchUpdate(items)
    ElMessage.success(`已重置 ${items.length} 天为默认状态`)
    const y = currentMonth.value.year()
    const m = currentMonth.value.month() + 1
    const cacheMap = getDayCacheMap()
    cacheMap.delete(`${y}-${m}`)
    saveDayCacheMap(cacheMap)
    invalidateScheduleCache([`${y}-${m}`])
    await loadDays(true)
    loadAllModified()
  } catch (e) { console.error('操作失败:', e) }
}

function prevMonth() {
  currentMonth.value = currentMonth.value.subtract(1, 'month')
}
function nextMonth() {
  currentMonth.value = currentMonth.value.add(1, 'month')
}
function goToday() {
  currentMonth.value = dayjs()
}

const monthStats = computed(() => {
  const stats = { workday: 0, weekend: 0, holiday: 0, vacation: 0 }
  days.value.forEach((d) => {
    if (d.day_type in stats) stats[d.day_type]++
  })
  return stats
})

// ===== 导入日期 Excel =====
const importDayVisible = ref(false)
const importDayPreview = ref([])
const importDayLoading = ref(false)
const importDayErrors = ref([])
const importDayParsing = ref(false)

// 导入预览涉及的月份
const importPreviewMonths = computed(() => {
  const months = new Set()
  for (const item of importDayPreview.value) {
    const d = dayjs(item.date)
    months.add(`${d.year()}年${d.month() + 1}月`)
  }
  return [...months].sort()
})
// 当前月是否在导入数据中
const importIncludesCurrentMonth = computed(() => {
  const currentKey = `${currentMonth.value.year()}年${currentMonth.value.month() + 1}月`
  return importPreviewMonths.value.includes(currentKey)
})

function openDayImportDialog() {
  importDayErrors.value = []
  importDayPreview.value = []
  importDayParsing.value = false
  importDayVisible.value = true
}

function downloadDayTemplate() {
  const y = currentMonth.value.year()
  const m = currentMonth.value.month() + 1
  const mm = String(m).padStart(2, '0')
  const title = '日期设置导入模板（可导入任意月份的日期）'
  const exampleRows = [
    { '日期': `${y}-${mm}-01`, '日期性质': '工作日', '节假日名称': '' },
    { '日期': `${y}-${mm}-02`, '日期性质': '周末', '节假日名称': '' },
    { '日期': `${y}-${mm}-03`, '日期性质': '工作日', '节假日名称': '' },
    { '日期': `${y}-${mm}-04`, '日期性质': '周末', '节假日名称': '' },
    { '日期': `${y}-${mm}-05`, '日期性质': '节假日', '节假日名称': '劳动节' },
    { '日期': `${y}-${mm}-06`, '日期性质': '调休补班', '节假日名称': '' },
  ]
  const ws = XLSX.utils.json_to_sheet(exampleRows)
  XLSX.utils.sheet_add_aoa(ws, [[title]], { origin: 'A1' })
  XLSX.utils.sheet_add_aoa(ws, [Object.keys(exampleRows[0])], { origin: 'A2' })
  XLSX.utils.sheet_add_json(ws, exampleRows, { origin: 'A3', skipHeader: true })
  ws['!cols'] = [{ wch: 16 }, { wch: 10 }, { wch: 16 }]
  ws['!merges'] = [{ s: { r: 0, c: 0 }, e: { r: 0, c: 2 } }]
  const wb = XLSX.utils.book_new()
  XLSX.utils.book_append_sheet(wb, ws, '日期设置')
  XLSX.writeFile(wb, '日期设置导入模板.xlsx')
}

function handleDayImportFile(e) {
  const file = e.target.files?.[0]
  if (!file) return
  // 清除之前的状态
  importDayErrors.value = []
  importDayPreview.value = []
  importDayParsing.value = true
  const reader = new FileReader()
  reader.onload = async (evt) => {
    try {
      const data = new Uint8Array(evt.target.result)
      const wb = XLSX.read(data, { type: 'array' })
      const ws = wb.Sheets[wb.SheetNames[0]]
      const rows = XLSX.utils.sheet_to_json(ws, { header: 1, raw: false, dateNF: 'yyyy-mm-dd' })
      const dataRows = rows.slice(2).filter(r => r[0] != null && String(r[0]).trim())
      // 校验
      const errors = []
      if (dataRows.length === 0) {
        errors.push('表格中没有数据行（请从第3行开始填写数据，前两行是标题和表头）')
      }
      const dayTypeMap = { '工作日': 'workday', '周末': 'weekend', '节假日': 'holiday', '调休补班': 'vacation' }
      const parsed = []
      const seenDates = new Set()
      for (let i = 0; i < dataRows.length; i++) {
        const r = dataRows[i]
        const rowNum = i + 3
        // 日期解析
        const dateStr = parseDateStr(r[0])
        if (!dateStr) {
          errors.push(`第${rowNum}行A列：无法识别日期"${r[0]}"，支持格式：2026-01-01、2026/1/1、2026年1月1日、20260101、Excel日期序列号等`)
          continue
        }
        // 重复日期检查
        if (seenDates.has(dateStr)) {
          errors.push(`第${rowNum}行A列：日期"${dateStr}"重复`)
          continue
        }
        seenDates.add(dateStr)
        // 日期性质
        const dtVal = String(r[1] || '').trim()
        const dayType = dayTypeMap[dtVal]
        if (!dayType) {
          errors.push(`第${rowNum}行B列：日期性质应为"工作日/周末/节假日/调休补班"之一，当前为"${dtVal}"`)
          continue
        }
        // 节假日必须有名称
        const remark = String(r[2] || '').trim()
        if (dayType === 'holiday' && !remark) {
          errors.push(`第${rowNum}行C列：节假日必须填写节假日名称（如：劳动节、中秋节）`)
          continue
        }
        parsed.push({
          date: dateStr,
          day_type: dayType,
          remark: dayType === 'holiday' ? remark : null,
        })
      }
      // 检查涉及的月份是否已保存排班（已保存排班的月份不允许修改日期属性）
      if (errors.length === 0 && parsed.length > 0) {
        const importMonths = new Map() // "y-m" -> [dateStr, ...]
        for (const item of parsed) {
          const d = dayjs(item.date)
          const key = `${d.year()}-${d.month() + 1}`
          if (!importMonths.has(key)) importMonths.set(key, { year: d.year(), month: d.month() + 1, dates: [] })
          importMonths.get(key).dates.push(item.date)
        }
        const lockedMonths = []
        for (const [, info] of importMonths) {
          try {
            const schedule = await scheduleApi.get(info.year, info.month)
            if (schedule) {
              lockedMonths.push(`${info.year}年${info.month}月`)
            }
          } catch {}
        }
        if (lockedMonths.length > 0) {
          errors.push(`以下月份已保存排班，日期属性不可修改：${lockedMonths.join('、')}。请先到「排班」页面取消对应月份的排班后再导入`)
        }
      }
      importDayErrors.value = errors
      importDayPreview.value = errors.length > 0 ? [] : parsed
    } catch (err) {
      ElMessage.error('文件解析失败，请检查是否为有效的 Excel 文件')
      importDayErrors.value = ['文件解析失败，请确认文件为有效的 .xlsx 或 .xls 格式']
      importDayPreview.value = []
    } finally {
      importDayParsing.value = false
    }
  }
  reader.onerror = () => {
    importDayParsing.value = false
    ElMessage.error('文件读取失败，请重试')
  }
  reader.readAsArrayBuffer(file)
  e.target.value = ''
}

async function confirmDayImport() {
  if (!importDayPreview.value.length) return
  importDayLoading.value = true
  try {
    // 转换为纯对象数组，避免 Vue 响应式代理在 axios 序列化时出问题
    const items = importDayPreview.value.map(item => ({
      date: item.date,
      day_type: item.day_type,
      remark: item.remark,
    }))
    const result = await dayApi.batchUpdate(items)

    // 分析导入数据涉及哪些月份（使用与缓存一致的 key 格式：YYYY-M）
    const importedMonths = new Set()
    for (const item of items) {
      const d = dayjs(item.date)
      importedMonths.add(`${d.year()}-${d.month() + 1}`)
    }
    const monthList = [...importedMonths].sort()
    const currentKey = `${currentMonth.value.year()}-${currentMonth.value.month() + 1}`

    // 清除所有受影响月份的缓存
    const cacheMap = getDayCacheMap()
    for (const mk of monthList) {
      cacheMap.delete(mk)
    }
    saveDayCacheMap(cacheMap)
    // 跨页失效：同步清除排班页缓存
    invalidateScheduleCache(monthList)

    importDayVisible.value = false
    const importCount = items.length
    importDayPreview.value = []

    // 如果当前月在导入数据中，刷新视图；否则提示用户切换
    if (importedMonths.has(currentKey)) {
      await loadDays(true)
      loadAllModified()
      ElMessage.success(result.msg || `已导入 ${importCount} 天日期设置`)
    } else {
      loadAllModified()
      const monthLabels = monthList.map(mk => {
        const [y, m] = mk.split('-').map(Number)
        return `${y}年${m}月`
      })
      ElMessage.success(`已导入 ${importCount} 天日期设置（${monthLabels.join('、')}），已切换到对应月份`)
      // 自动切换到第一个导入月份
      const [y, m] = monthList[0].split('-').map(Number)
      currentMonth.value = dayjs(`${y}-${String(m).padStart(2, '0')}-01`)
    }
  } catch (e) {
    console.error('日期导入失败:', e)
    ElMessage.error('日期导入失败: ' + (e.response?.data?.detail || e.message || '未知错误'))
  } finally {
    importDayLoading.value = false
  }
}
</script>

<template>
  <div class="page">
    <!-- 页头：标题 + 月份导航 -->
    <div class="page-head">
      <div>
        <h1 class="page-title">日期设置</h1>
        <p class="page-desc">点击日期多选，批量设置为节假日或调休补班</p>
      </div>
      <div class="flex items-center gap-1.5">
        <button class="btn-ghost px-2" @click="prevMonth"><el-icon><ArrowLeft /></el-icon></button>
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
          size="small"
          style="width: 132px"
        />
      </div>
    </div>

    <!-- 工具条：选择 → 设定性质 → 应用，一行完成 -->
    <template v-if="canEdit">
      <div v-if="monthHasSchedule" class="notice notice-warning">
        <el-icon class="mt-0.5 shrink-0"><Lock /></el-icon>
        <span>本月已保存排班，日期属性已锁定不可修改。如需调整请先到「排班管理」取消当月排班。</span>
      </div>

      <div v-if="canEditDays" class="toolbar">
        <span class="toolbar-label">
          已选 <span class="num font-semibold" style="color: var(--color-primary)">{{ selectedDates.size }}</span> 天
        </span>
        <div class="divider-v"></div>
        <span class="toolbar-label">设为</span>
        <div class="seg">
          <button
            v-for="opt in dayTypeOptions"
            :key="opt.value"
            class="seg-item"
            :class="activeDayType === opt.value ? 'seg-item-active' : ''"
            @click="activeDayType = opt.value"
          >
            {{ opt.label }}
          </button>
        </div>
        <!-- 节假日名称：下拉选择 + 自定义输入 -->
        <template v-if="activeDayType === 'holiday'">
          <el-select
            :model-value="holidayOptions.some(o => o.value === holidayRemark) ? holidayRemark : ''"
            placeholder="选择节假日"
            size="small"
            class="w-28"
            clearable
            @change="onHolidaySelect"
          >
            <el-option v-for="opt in holidayOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
          </el-select>
          <el-input
            v-model="holidayRemark"
            size="small"
            placeholder="或自定义名称"
            class="w-28"
            clearable
          />
        </template>
        <button class="btn-primary ml-auto" @click="batchSetDayType" :disabled="selectedDates.size === 0">
          <el-icon><Check /></el-icon>应用
        </button>
        <button class="btn-ghost" :disabled="selectedDates.size === 0" @click="resetSelectedToDefault">
          <el-icon><RefreshLeft /></el-icon>重置选中
        </button>
        <button class="btn-quiet" @click="resetMonthToDefault">
          <el-icon><Refresh /></el-icon>重置当月
        </button>
      </div>

      <!-- 当月有修改时的提示 + 筛选 -->
      <div v-if="modifiedDays.length > 0" class="notice notice-warning">
        <el-icon class="mt-0.5 shrink-0"><WarningFilled /></el-icon>
        <span>当月有 <span class="num font-semibold">{{ modifiedDays.length }}</span> 天已修改</span>
        <label class="ml-auto flex items-center gap-1.5 cursor-pointer shrink-0">
          <input type="checkbox" v-model="showModifiedOnly" />
          <span>仅看已修改</span>
        </label>
      </div>
    </template>
    <div v-else class="notice">登录后可编辑日期性质</div>

    <!-- 日历：紧凑网格，一屏看全整月 -->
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
          class="cal-cell px-2 py-1.5 flex items-center justify-between gap-1"
          :class="[
            cell.inMonth ? (canEditDays ? 'cursor-pointer hover:bg-[#f7f8fa]' : '') : 'cal-cell-out',
            selectedDates.has(cell.date.format('YYYY-MM-DD')) ? '!bg-[#eef1fe] ring-1 ring-inset ring-[#3f4bd0]' : '',
            (showModifiedOnly && cell.inMonth && !(cell.info && isModified(cell.info))) ? 'opacity-30' : '',
          ]"
          @click="cell.inMonth && toggleSelect(cell.date.format('YYYY-MM-DD'))"
        >
          <span
            class="num text-[13px]"
            :class="[
              !cell.inMonth ? 'text-[#cfd4dd]' : (cell.date.day() === 0 || cell.date.day() === 6) ? 'text-[#335c96]' : 'text-[#3f4652]',
              selectedDates.has(cell.date.format('YYYY-MM-DD')) ? 'font-semibold text-[#3f4bd0]' : '',
            ]"
          >
            {{ cell.date.date() }}
          </span>
          <span
            v-if="cell.info && cell.inMonth"
            class="day-badge truncate"
            :class="'day-badge-' + cell.info.day_type"
            :title="dayDisplay(cell.info)"
          >
            {{ dayDisplay(cell.info) }}
          </span>
          <!-- 已修改标记点 -->
          <span
            v-if="cell.inMonth && cell.info && isModified(cell.info)"
            class="absolute top-1 right-1 w-1.5 h-1.5 rounded-full bg-[#dfa23c]"
            title="已修改"
          ></span>
        </div>
      </div>
    </div>

    <!-- 月份统计 + 已修改明细 -->
    <div class="grid grid-cols-1 lg:grid-cols-[320px_1fr] gap-3 mt-3">
      <div class="card p-3">
        <div class="section-label mb-2">当月天数分布</div>
        <div class="grid grid-cols-2 gap-2">
          <div v-for="opt in dayTypeOptions" :key="opt.value" class="flex items-center justify-between px-2.5 py-2 rounded-md bg-[#f7f8fa]">
            <span class="day-badge" :class="'day-badge-' + opt.value">{{ opt.label }}</span>
            <span class="num text-[15px] font-semibold" style="color: var(--color-text)">{{ monthStats[opt.value] }}</span>
          </div>
        </div>
      </div>

      <div v-if="canEdit && modifiedDays.length > 0" class="card p-3">
        <div class="flex items-center justify-between mb-2">
          <div class="section-label">已修改日期明细</div>
          <span class="text-[11px]" style="color: var(--color-faint)">默认：按星期推算工作日 / 周末</span>
        </div>
        <div class="flex flex-wrap gap-1.5 max-h-28 overflow-y-auto">
          <div
            v-for="d in modifiedDays"
            :key="d.date"
            class="inline-flex items-center gap-1.5 px-2 py-1 rounded bg-[#f7f8fa] text-xs"
          >
            <span class="num" style="color: var(--color-text-secondary)">{{ d.date }}</span>
            <span style="color: var(--color-faint)">周{{ weekdayName(d.date) }}</span>
            <span class="day-badge" :class="'day-badge-' + d.day_type">{{ dayDisplay(d) }}</span>
          </div>
        </div>
      </div>
    </div>

    <!-- 全局操作：针对所有日期，放右下 -->
    <div class="flex items-center gap-2 mt-3">
      <button v-if="canEdit" class="btn-ghost" :disabled="monthHasSchedule" @click="openDayImportDialog">
        <el-icon><Upload /></el-icon>导入日期
      </button>
      <button class="btn-ghost" @click="openModifiedDialog">
        <el-icon><List /></el-icon>
        <span>{{ currentMonth.year() }} 年修改记录</span>
        <span
          v-if="currentYearModifiedCount > 0"
          class="num text-xs"
          style="color: var(--color-muted)"
        >{{ currentYearModifiedCount }} 天</span>
      </button>
    </div>

    <!-- 导入日期设置弹窗 -->
    <el-dialog v-model="importDayVisible" title="导入日期设置" width="560px">
      <div class="flex items-center gap-4 mb-3 p-3 rounded-lg bg-[#f7f8fa]">
        <div class="flex-1">
          <div class="text-[13px] font-medium mb-0.5" style="color: var(--color-text)">第一步：下载模板</div>
          <div class="text-xs" style="color: var(--color-muted)">按模板格式填写日期、日期性质和节假日名称，支持跨月数据</div>
        </div>
        <button class="btn-ghost shrink-0" @click="downloadDayTemplate">
          <el-icon><Download /></el-icon>下载模板
        </button>
      </div>
      <div class="flex items-center gap-4 mb-3 p-3 rounded-lg bg-[#f7f8fa]">
        <div class="flex-1">
          <div class="text-[13px] font-medium mb-0.5" style="color: var(--color-text)">第二步：选择文件</div>
          <div class="text-xs leading-relaxed" style="color: var(--color-muted)">支持多种日期格式（2026-01-01、2026/1/1、2026年1月1日、20260101、Excel 日期等），节假日必须填写名称。已保存排班的月份不可导入</div>
        </div>
        <label class="btn-ghost cursor-pointer shrink-0">
          <el-icon><Upload /></el-icon>选择文件
          <input type="file" accept=".xlsx,.xls" class="hidden" @change="handleDayImportFile" />
        </label>
      </div>
      <!-- 解析中 -->
      <div v-if="importDayParsing" class="mb-3 p-4 text-center text-[13px]" style="color: var(--color-primary)">
        <el-icon class="is-loading"><Loading /></el-icon>
        正在解析文件并验证数据...
      </div>
      <!-- 校验错误 -->
      <div v-if="importDayErrors.length > 0" class="notice notice-danger">
        <div class="w-full">
          <div class="font-semibold mb-1">数据校验失败</div>
          <div v-for="(err, i) in importDayErrors" :key="i">{{ err }}</div>
        </div>
      </div>
      <div v-if="importDayPreview.length > 0">
        <div class="text-xs mb-2 flex items-center gap-2 flex-wrap" style="color: var(--color-muted)">
          <span>预览（共 {{ importDayPreview.length }} 天）</span>
          <span class="pill pill-primary">{{ importPreviewMonths.join('、') }}</span>
          <span v-if="!importIncludesCurrentMonth" style="color: var(--color-warning)">当前月不在导入数据中，导入后将自动切换到对应月份</span>
        </div>
        <el-table :data="importDayPreview.slice(0, 30)" size="small" max-height="280">
          <el-table-column prop="date" label="日期" width="120" />
          <el-table-column label="性质" width="90">
            <template #default="{ row }">
              <span class="day-badge" :class="'day-badge-' + row.day_type">{{ dayTypeLabel(row.day_type) }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="remark" label="节假日名称" />
        </el-table>
        <div v-if="importDayPreview.length > 30" class="text-xs mt-2 text-center" style="color: var(--color-faint)">
          仅显示前 30 条，共 {{ importDayPreview.length }} 条
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="importDayVisible = false; importDayErrors = []">关闭</button>
        <button v-if="importDayPreview.length > 0" class="btn-primary ml-2" :disabled="importDayLoading" @click="confirmDayImport">
          {{ importDayLoading ? '导入中...' : '确认导入' }}
        </button>
      </template>
    </el-dialog>

    <!-- 已修改日期：默认看当前年度，可切年份或看全部 -->
    <el-dialog v-model="modifiedDialogVisible" title="已修改日期" width="780px">
      <div v-loading="modifiedLoading">
        <!-- 年度筛选：年份逐年累积，用下拉而不是一排标签，年份再多也不会挤成一堆 -->
        <div class="flex items-center gap-2 flex-wrap mb-3">
          <span class="text-xs shrink-0" style="color: var(--color-muted)">年度</span>
          <el-select v-model="modifiedYear" size="small" style="width: 180px">
            <el-option
              v-for="y in modifiedYearOptions"
              :key="y"
              :label="`${y} 年 · ${modifiedYearCount(y)} 天`"
              :value="y"
            />
            <el-option
              :label="`全部年份 · ${allModifiedDays.length} 天`"
              :value="MODIFIED_ALL_YEARS"
            />
          </el-select>
          <span class="ml-auto text-xs shrink-0" style="color: var(--color-muted)">
            共 <span class="num font-semibold" style="color: var(--color-text)">{{ filteredModifiedDays.length }}</span> 天
          </span>
        </div>

        <!-- 年度内各月分布：点有修改的月份直接跳到该月日历 -->
        <div v-if="modifiedYear !== MODIFIED_ALL_YEARS" class="mb-3">
          <div class="text-[11px] mb-1.5" style="color: var(--color-faint)">
            {{ modifiedYear }} 年各月修改天数（点击月份可跳转到该月日历）
          </div>
          <div class="grid grid-cols-6 gap-1.5">
            <button
              v-for="(n, idx) in modifiedMonthStats"
              :key="idx"
              class="flex items-center justify-between px-2 py-1.5 rounded-md text-xs transition-colors"
              :class="n > 0 ? 'bg-[#fdf8ee] hover:bg-[#f9edcf] cursor-pointer' : 'bg-[#f7f8fa] cursor-default'"
              :disabled="n === 0"
              :title="n > 0 ? `跳转到 ${modifiedYear} 年 ${idx + 1} 月（${n} 天已修改）` : `${idx + 1} 月无修改`"
              @click="jumpToModifiedMonth(idx + 1)"
            >
              <span :style="n > 0 ? 'color: #71431a' : 'color: var(--color-faint)'">{{ idx + 1 }} 月</span>
              <span class="num font-semibold" :style="n > 0 ? 'color: #ad6c1a' : 'color: var(--color-faint)'">{{ n }}</span>
            </button>
          </div>
        </div>

        <div v-if="filteredModifiedDays.length === 0 && !modifiedLoading" class="py-8 text-center text-[13px]" style="color: var(--color-faint)">
          {{
            modifiedYear === MODIFIED_ALL_YEARS
              ? "暂无已修改的日期"
              : `${modifiedYear} 年暂无已修改的日期`
          }}
        </div>
        <el-table v-else :data="filteredModifiedDays" size="small" max-height="440">
          <el-table-column prop="date" label="日期" width="130" />
          <el-table-column label="星期" width="80">
            <template #default="{ row }">周{{ weekdayName(row.date) }}</template>
          </el-table-column>
          <el-table-column label="原性质" width="110">
            <template #default="{ row }">
              <span class="text-xs" style="color: var(--color-faint)">{{ dayTypeLabel(row.default_type) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="当前性质" width="130">
            <template #default="{ row }">
              <span class="day-badge" :class="'day-badge-' + row.day_type">{{ dayTypeLabel(row.day_type) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="节假日名称">
            <template #default="{ row }">
              <span v-if="row.remark" class="text-[13px]" style="color: var(--color-text-secondary)">{{ row.remark }}</span>
              <span v-else style="color: var(--color-faint)">—</span>
            </template>
          </el-table-column>
        </el-table>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="modifiedDialogVisible = false">关闭</button>
      </template>
    </el-dialog>
  </div>
</template>
