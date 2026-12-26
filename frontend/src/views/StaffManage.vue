<script setup>
import { ref, onMounted, computed, watch, nextTick } from 'vue'
import { storeToRefs } from 'pinia'
import { ElMessage, ElMessageBox } from 'element-plus'
import draggable from 'vuedraggable'
import dayjs from 'dayjs'
import * as XLSX from 'xlsx'
import { useStaffStore } from '@/stores/staff'
import { groupApi, employeeApi, accountApi } from '@/api/staff'
import { useAuthStore } from '@/stores/auth'

const staffStore = useStaffStore()
const authStore = useAuthStore()

const { groups, employees } = storeToRefs(staffStore)
const selectedGroupId = ref(null) // null = 全部, -1 = 未分组/不值班, -2 = 已删除（软删除，不再排班）
const keyword = ref('')
const loading = ref(false)

// 是否可编辑：仅管理员（未登录访客与员工账号只能查看）
// 注意 authStore.role 未登录时默认返回 'admin'，必须同时判断 isLoggedIn
const canEdit = computed(() => authStore.canEdit)

// 过滤后的员工列表（按组顺序 + 组内排序）
const filteredEmployees = computed(() => {
  // 已删除视图：数据来自 include_deleted 列表，与在册员工分开，互不污染
  if (selectedGroupId.value === -2) {
    let gone = deletedEmployees.value
    if (keyword.value) gone = gone.filter((e) => e.name.includes(keyword.value))
    return [...gone].sort((a, b) => (b.deleted_at || '').localeCompare(a.deleted_at || ''))
  }
  let list = employees.value
  if (selectedGroupId.value === -1) {
    list = list.filter((e) => !e.group_id || e.state === 0)
  } else if (selectedGroupId.value !== null) {
    list = list.filter((e) => e.group_id === selectedGroupId.value)
  }
  if (keyword.value) {
    list = list.filter((e) => e.name.includes(keyword.value))
  }
  // 按 group.order_id 排序，同组内按 employee.order_id 排序
  const groupOrderMap = new Map(groups.value.map(g => [g.id, g.order_id]))
  return [...list].sort((a, b) => {
    const ga = groupOrderMap.get(a.group_id) || 9999
    const gb = groupOrderMap.get(b.group_id) || 9999
    if (ga !== gb) return ga - gb
    return (a.order_id || 0) - (b.order_id || 0)
  })
})

// 未分组/不值班的人数
const unassignedCount = computed(() =>
  employees.value.filter((e) => !e.group_id || e.state === 0).length
)

// ===== 已删除（软删除）人员 =====
// 删除员工只打 deleted_at 标记，保留 id 供历史排班统计追溯（见后端 employees.py 说明）。
// 「删除」只是从人员列表移出、不再参与排班，不代表离职。
// 列表默认只取在册；这里单独取一份含已删除的名单，供「已删除」视图、恢复、彻底删除使用。
const deletedEmployees = ref([])

async function loadDeleted() {
  try {
    const all = await employeeApi.list({ include_deleted: true })
    deletedEmployees.value = (all || []).filter((e) => e.deleted_at)
  } catch {
    deletedEmployees.value = []
  }
}

function fmtDeletedAt(iso) {
  return iso ? dayjs(iso).format('YYYY-MM-DD') + ' 删除' : '已删除'
}

// ===== 员工自助账号 =====
// employee_id -> { username, is_active, last_login_at }
const accountMap = ref({})

async function loadAccounts() {
  // 自助账号列表是管理员专属接口（员工访问会 403 并触发拦截器误报「登录过期」），
  // 只读查看时不请求；账号列本身也按 canEdit 隐藏
  if (!canEdit.value) {
    accountMap.value = {}
    return
  }
  try {
    const list = await accountApi.list()
    const map = {}
    for (const a of list || []) map[a.employee_id] = a
    accountMap.value = map
  } catch {
    accountMap.value = {}
  }
}

function accountOf(empId) {
  return accountMap.value[empId] || null
}

const accDialogVisible = ref(false)
const accSaving = ref(false)
const accTarget = ref(null)
const accForm = ref({ username: '', password: '', is_active: true })

async function openAccountDialog(row) {
  accTarget.value = row
  const existing = accountOf(row.id)
  accForm.value = {
    username: existing?.username || '',
    password: '',
    is_active: existing ? existing.is_active : true,
  }
  accDialogVisible.value = true
}

async function saveAccount() {
  const row = accTarget.value
  if (!row) return
  const existing = accountOf(row.id)
  if (!existing && (!accForm.value.username.trim() || !accForm.value.password)) {
    ElMessage.warning('首次开通需填写用户名和密码')
    return
  }
  if (!existing && accForm.value.password.length < 6) {
    ElMessage.warning('密码至少 6 位')
    return
  }
  if (existing && accForm.value.password && accForm.value.password.length < 6) {
    ElMessage.warning('密码至少 6 位')
    return
  }
  accSaving.value = true
  try {
    const payload = { username: accForm.value.username.trim(), is_active: accForm.value.is_active }
    if (accForm.value.password) payload.password = accForm.value.password
    await accountApi.upsert(row.id, payload)
    ElMessage.success(existing ? '账号已更新' : '账号已开通')
    accDialogVisible.value = false
    await loadAccounts()
  } catch (e) {
    console.error('操作失败:', e)
  } finally {
    accSaving.value = false
  }
}

async function removeAccount() {
  const row = accTarget.value
  if (!row) return
  try {
    await ElMessageBox.confirm(
      `确定注销「${row.name}」的自助账号？其值班记录不受影响。`,
      '注销账号',
      { type: 'warning' }
    )
  } catch {
    return
  }
  try {
    await accountApi.remove(row.id)
    ElMessage.success('账号已注销')
    accDialogVisible.value = false
    await loadAccounts()
  } catch (e) {
    console.error('操作失败:', e)
  }
}

async function loadData() {
  loading.value = true
  try {
    await staffStore.loadAll()
    await Promise.all([loadAccounts(), loadDeleted()])
  } finally {
    loading.value = false
  }
}

// 写操作后强制刷新缓存
async function refreshData() {
  loading.value = true
  try {
    await staffStore.refresh()
    await Promise.all([loadAccounts(), loadDeleted()])
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  loadData()
})

/* ===== 组管理 ===== */
const groupDialogVisible = ref(false)
const groupForm = ref({ id: null, name: '', order_id: 1 })
const groupDialogTitle = computed(() => (groupForm.value.id ? '编辑组' : '新建组'))

function openGroupDialog(group = null) {
  if (!canEdit.value) return
  if (group) {
    groupForm.value = { id: group.id, name: group.name, order_id: group.order_id }
  } else {
    // 新建组：序号自动分配为最大值+1（后端也会处理）
    const maxOrder = groups.value.reduce((mx, g) => Math.max(mx, g.order_id || 0), 0)
    groupForm.value = { id: null, name: '', order_id: maxOrder + 1 }
  }
  groupDialogVisible.value = true
}

async function saveGroup() {
  if (!groupForm.value.name.trim()) {
    ElMessage.warning('请输入组名')
    return
  }
  try {
    if (groupForm.value.id) {
      // 编辑组：先更新名称，再处理序号变更
      const oldOrder = groups.value.find(g => g.id === groupForm.value.id)?.order_id
      await groupApi.update(groupForm.value.id, { name: groupForm.value.name })
      // 如果序号变了，用插入逻辑重新排序
      const newOrder = groupForm.value.order_id
      if (oldOrder !== undefined && newOrder !== oldOrder) {
        const total = groups.value.length
        const clamped = Math.max(1, Math.min(newOrder, total))
        // 构建新数组：把当前组从旧位置移除，插入到新位置
        const arr = groups.value.filter(g => g.id !== groupForm.value.id)
        const target = groups.value.find(g => g.id === groupForm.value.id)
        if (target) {
          arr.splice(clamped - 1, 0, target)
          const items = arr.map((g, i) => ({ id: g.id, order_id: i + 1 }))
          arr.forEach((g, i) => (g.order_id = i + 1))
          await groupApi.batchSort(items)
        }
      }
      ElMessage.success('已更新')
    } else {
      // 新建组：先创建（后端自动分配到末尾），再用 batchSort 插入到目标位置
      const created = await groupApi.create({ name: groupForm.value.name, order_id: groupForm.value.order_id })
      const total = groups.value.length + 1 // 新建后总数+1
      const targetOrder = Math.max(1, Math.min(groupForm.value.order_id, total))
      // 如果目标位置不是末尾，需要重排
      if (targetOrder < total) {
        // 把新组插入到目标位置
        const arr = [...groups.value]
        arr.splice(targetOrder - 1, 0, created)
        const items = arr.map((g, i) => ({ id: g.id, order_id: i + 1 }))
        await groupApi.batchSort(items)
      }
      ElMessage.success('已创建')
    }
    groupDialogVisible.value = false
    await refreshData()
  } catch (e) {
    console.error('操作失败:', e)
    // 失败时同步后端真实状态（name 可能已改但 batchSort 失败，或反之）
    await refreshData()
  }
}

async function deleteGroup(group) {
  if (!canEdit.value) return
  const members = employees.value.filter(e => e.group_id === group.id)
  const memberNames = members.map(e => e.name).join('、') || '无'
  try {
    await ElMessageBox.confirm(
      `确认删除组「${group.name}」？\n\n组内 ${members.length} 名成员将移入「未分组/不值班」，不会被删除：\n${memberNames}`,
      '删除确认',
      { type: 'warning', customClass: 'whitespace-pre-line' }
    )
    await groupApi.remove(group.id)
    ElMessage.success(members.length > 0
      ? `已删除组「${group.name}」，${members.length} 名组员已移入未分组`
      : `已删除空组「${group.name}」`)
    if (selectedGroupId.value === group.id) selectedGroupId.value = null
    await refreshData()
  } catch (e) { console.error('操作失败:', e) }
}

// 拖拽组排序
async function onGroupDragEnd() {
  if (!canEdit.value) return
  const items = groups.value.map((g, i) => ({ id: g.id, order_id: i + 1 }))
  groups.value.forEach((g, i) => (g.order_id = i + 1))
  try {
    await groupApi.batchSort(items)
    ElMessage.success('排序已保存')
    // 强制刷新缓存，确保 localStorage 同步更新
    await refreshData()
  } catch (e) {
    await refreshData()
  }
}

/* ===== 批量调整组顺序（序号直达 / 置顶置底，一次保存） =====
   拖拽只适合小幅微调；组多时要跨十几位挪一个组非常费劲。
   这里把组按当前顺序列成清单：直接改「序号」就把该组插到那一位置（其余顺延），
   也可用 ↑ ↓ 微调或 ⤒ ⤓ 置顶/置底，最后统一保存（一次 batchSort）。 */
const groupOrderDialogVisible = ref(false)
const groupOrderSaving = ref(false)
const groupOrderDraft = ref([])       // [{ id, name, employee_count }] 按草稿顺序排列
const groupOrderOriginalIds = ref([]) // 打开时的顺序，用于判断有无改动

const groupOrderDirty = computed(() => {
  const a = groupOrderOriginalIds.value
  const b = groupOrderDraft.value.map((g) => g.id)
  return a.length !== b.length || a.some((id, i) => id !== b[i])
})

function openGroupOrderDialog() {
  if (!canEdit.value) return
  groupOrderDraft.value = groups.value
    .slice()
    .sort((a, b) => (a.order_id || 0) - (b.order_id || 0))
    .map((g) => ({ id: g.id, name: g.name, employee_count: g.employee_count || 0 }))
  groupOrderOriginalIds.value = groupOrderDraft.value.map((g) => g.id)
  groupOrderDialogVisible.value = true
}

// 把第 index 行（0 基）移动到第 target 位（1 基）；其余自动顺延重编号
function moveGroupTo(index, target) {
  const arr = groupOrderDraft.value
  const item = arr[index]
  if (!item) return
  const t = Math.max(1, Math.min(Number(target) || index + 1, arr.length)) - 1
  if (t === index) return
  arr.splice(index, 1)
  arr.splice(t, 0, item)
}

function moveGroupStep(index, delta) {
  moveGroupTo(index, index + 1 + delta)
}

function moveGroupTop(index) {
  moveGroupTo(index, 1)
}

function moveGroupBottom(index) {
  moveGroupTo(index, groupOrderDraft.value.length)
}

function resetGroupOrderDraft() {
  const order = new Map(groupOrderOriginalIds.value.map((id, i) => [id, i]))
  groupOrderDraft.value.sort((a, b) => (order.get(a.id) ?? 0) - (order.get(b.id) ?? 0))
}

async function saveGroupOrder() {
  if (!canEdit.value || groupOrderSaving.value) return
  groupOrderSaving.value = true
  try {
    const items = groupOrderDraft.value.map((g, i) => ({ id: g.id, order_id: i + 1 }))
    await groupApi.batchSort(items)
    const pos = new Map(items.map((it) => [it.id, it.order_id]))
    groups.value.forEach((g) => {
      if (pos.has(g.id)) g.order_id = pos.get(g.id)
    })
    groups.value.sort((a, b) => (a.order_id || 0) - (b.order_id || 0))
    groupOrderDialogVisible.value = false
    ElMessage.success(`组顺序已保存（共 ${items.length} 个组）`)
    await refreshData()
  } catch (e) {
    console.error('保存组顺序失败:', e)
  } finally {
    groupOrderSaving.value = false
  }
}

/* ===== 员工管理 ===== */
const empDialogVisible = ref(false)
const empForm = ref({ id: null, name: '', group_id: null, state: 1, order_id: 1 })
const empDialogTitle = computed(() => (empForm.value.id ? '编辑员工' : '新增员工'))
// 防止表单初始化时 watch 误触发
let skipWatch = false

// 监听值班状态变化：关闭值班时自动清除分组
watch(() => empForm.value.state, (newState, oldState) => {
  if (skipWatch) return
  if (newState === 0 && oldState === 1 && empForm.value.group_id) {
    empForm.value.group_id = null
    ElMessage.info('关闭值班后自动移除所属组')
  }
})

// 切换组时重置组内序号到新组的末尾
watch(() => empForm.value.group_id, (newGid, oldGid) => {
  if (skipWatch) return
  if (newGid === oldGid) return
  if (!newGid) {
    empForm.value.order_id = 1
    return
  }
  // 编辑时若仍是原组，保留原序号
  if (empForm.value.id) {
    const orig = employees.value.find(e => e.id === empForm.value.id)
    if (orig && orig.group_id === newGid) return
  }
  const count = employees.value.filter(e => e.group_id === newGid && e.state === 1).length
  empForm.value.order_id = count + 1
})

// 组内序号上限：新建或「从别处调入本组」时可排到末尾（组内人数 + 1）；
// 只有本人已在该组内时才是组内人数。
//
// 【易错点】原实现按 `empForm.id ? count : count + 1` 判断，把「编辑时换了组」
// 当成了「编辑时留在原组」，导致把一个未分组的人调进 2 人组时上限被压成 2：
// 序号显示 2 且无法再加，保存后还会把原 2 号挤到 3 号，而不是追加到末尾。
const empMaxOrder = computed(() => {
  const gid = empForm.value.group_id
  if (!gid) return 1
  const count = employees.value.filter(e => e.group_id === gid && e.state === 1).length
  const alreadyInGroup = empForm.value.id
    ? employees.value.some(e => e.id === empForm.value.id && e.group_id === gid && e.state === 1)
    : false
  return alreadyInGroup ? count : count + 1
})

function openEmpDialog(emp = null) {
  if (!canEdit.value) return
  skipWatch = true
  if (emp) {
    empForm.value = { ...emp }
  } else {
    const targetGid = selectedGroupId.value && selectedGroupId.value > 0 ? selectedGroupId.value : null
    const count = targetGid
      ? employees.value.filter(e => e.group_id === targetGid && e.state === 1).length
      : 0
    empForm.value = {
      id: null,
      name: '',
      group_id: targetGid,
      state: 1,
      order_id: count + 1,
    }
  }
  empDialogVisible.value = true
  nextTick(() => { skipWatch = false })
}

async function saveEmp() {
  if (!empForm.value.name.trim()) {
    ElMessage.warning('请输入姓名')
    return
  }
  try {
    let groupId = empForm.value.group_id ?? null
    const state = empForm.value.state ?? 1
    if (state === 0 && groupId) {
      ElMessage.warning('不值班状态无法分配组，请先开启值班或移除所属组')
      return
    }

    // 序号夹紧到合法区间
    const newOrderId = groupId
      ? Math.max(1, Math.min(empForm.value.order_id, empMaxOrder.value))
      : 1

    if (empForm.value.id) {
      // 编辑：先更新基础字段（含 group_id、order_id）
      const oldEmp = employees.value.find(e => e.id === empForm.value.id)
      const oldGroupId = oldEmp?.group_id ?? null
      const oldOrderId = oldEmp?.order_id ?? 1

      await employeeApi.update(empForm.value.id, {
        name: empForm.value.name,
        group_id: groupId,
        state,
        order_id: newOrderId,
      })

      // 组或序号变化时重排相关组
      const groupChanged = groupId !== oldGroupId
      const orderChanged = groupId === oldGroupId && newOrderId !== oldOrderId
      if (groupChanged || orderChanged) {
        const sortItems = []
        // 旧组：移除该员工后重排为无空隙
        if (oldGroupId && groupChanged) {
          const remain = employees.value
            .filter(e => e.group_id === oldGroupId && e.id !== empForm.value.id)
            .sort((a, b) => (a.order_id || 0) - (b.order_id || 0))
          remain.forEach((e, i) => {
            if (e.order_id !== i + 1) {
              sortItems.push({ id: e.id, order_id: i + 1, group_id: oldGroupId })
            }
          })
        }
        // 新组：插入到目标位置后重排
        if (groupId) {
          const cur = employees.value
            .filter(e => e.group_id === groupId && e.id !== empForm.value.id)
            .sort((a, b) => (a.order_id || 0) - (b.order_id || 0))
          const insertAt = Math.max(0, Math.min(newOrderId - 1, cur.length))
          cur.splice(insertAt, 0, { id: empForm.value.id })
          cur.forEach((e, i) => {
            if (e.id === empForm.value.id) {
              sortItems.push({ id: empForm.value.id, order_id: i + 1, group_id: groupId })
            } else {
              const orig = employees.value.find(x => x.id === e.id)
              if (orig && orig.order_id !== i + 1) {
                sortItems.push({ id: e.id, order_id: i + 1, group_id: groupId })
              }
            }
          })
        }
        if (sortItems.length > 0) {
          await employeeApi.batchSort(sortItems)
        }
      }
      ElMessage.success('已更新')
    } else {
      // 新建前预检姓名：在册重名直接拦下；存在同名已删除人员时问是否「接续历史」。
      // 为什么要问：删除是软删除、保留 id，历史排班记录按 id 匹配——
      // 接续则复用原 id，历史统计自动合并；不接续则另起新记录，两段统计分开。
      const name = empForm.value.name.trim()
      const chk = await employeeApi.checkName(name)
      if (chk.active) {
        ElMessage.warning('姓名已存在，请修改后重试')
        return
      }
      let restoreId = null
      if (chk.deleted) {
        const when = chk.deleted.deleted_at ? dayjs(chk.deleted.deleted_at).format('YYYY-MM-DD') : ''
        try {
          await ElMessageBox.confirm(
            `已存在同名已删除人员「${name}」${when ? `（${when} 删除）` : ''}。\n\n接续历史：复用同一条人员记录，历史排班统计自动合并到此人。\n新建独立人员：另起新记录，与历史统计分开。`,
            '发现同名已删除人员',
            {
              confirmButtonText: '接续历史',
              cancelButtonText: '新建独立人员',
              distinguishCancelAndClose: true,
              type: 'warning',
            }
          )
          restoreId = chk.deleted.id
        } catch (act) {
          if (act === 'close') return
          // 选择「新建独立人员」：restoreId 保持 null
        }
      }

      // 新建：先以末位创建，再用 batchSort 调整到目标位置
      const targetEmps = groupId
        ? employees.value.filter(e => e.group_id === groupId && e.state === 1).sort((a, b) => (a.order_id || 0) - (b.order_id || 0))
        : []
      const created = await employeeApi.create({
        name,
        group_id: groupId,
        state,
        order_id: targetEmps.length + 1,
        ...(restoreId ? { restore_id: restoreId } : {}),
      })
      // 目标位置不在末位时重排
      if (groupId && newOrderId < targetEmps.length + 1) {
        const newOrdering = [...targetEmps]
        newOrdering.splice(Math.max(0, newOrderId - 1), 0, { id: created.id })
        const sortItems = newOrdering.map((e, i) => ({ id: e.id, order_id: i + 1, group_id: groupId }))
        await employeeApi.batchSort(sortItems)
      }
      ElMessage.success(restoreId ? '已接续历史并恢复在职' : '已新增')
    }
    empDialogVisible.value = false
    await refreshData()
  } catch (e) {
    console.error('操作失败:', e)
    // 失败时同步后端真实状态，避免乐观更新导致 UI 与后端不一致
    await refreshData()
  }
}

// 重排指定组：删除/移出后保持序号连续无空隙
async function renumberGroup(groupId, excludeId = null) {
  if (!groupId) return
  const remain = employees.value
    .filter(e => e.group_id === groupId && e.id !== excludeId)
    .sort((a, b) => (a.order_id || 0) - (b.order_id || 0))
  const sortItems = []
  remain.forEach((e, i) => {
    if (e.order_id !== i + 1) {
      sortItems.push({ id: e.id, order_id: i + 1, group_id: groupId })
    }
  })
  if (sortItems.length > 0) {
    await employeeApi.batchSort(sortItems)
  }
}

async function deleteEmp(emp) {
  if (!canEdit.value) return
  try {
    await ElMessageBox.confirm(
      `确认删除「${emp.name}」？\n\n删除后将从人员列表移出、不再参与排班，其历史排班记录与统计仍会保留；\n可在「已删除」中恢复，或彻底删除。`,
      '删除确认',
      { type: 'warning' }
    )
    const oldGroupId = emp.group_id
    await employeeApi.remove(emp.id)
    // 删除后重排原组，保持序号连续
    if (oldGroupId) await renumberGroup(oldGroupId, emp.id)
    ElMessage.success('已删除')
    await refreshData()
  } catch (e) { console.error('操作失败:', e) }
}

async function restoreEmp(emp) {
  if (!canEdit.value) return
  try {
    await ElMessageBox.confirm(
      `将「${emp.name}」恢复到人员列表？\n\n会复用原人员记录，历史排班统计自动接续；恢复后请为其重新分配组。`,
      '恢复人员',
      { type: 'info' }
    )
    await employeeApi.restore(emp.id)
    ElMessage.success('已恢复')
    selectedGroupId.value = null
    await refreshData()
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') console.error('操作失败:', e)
  }
}

// 彻底删除：从人员表移除，不可恢复；历史排班快照里仍留有当时的 id/姓名，统计记录不受影响。
// 需要二次确认，确认框明确写出「不可恢复」与「统计仍保留」，避免误以为会丢历史。
async function purgeEmp(emp) {
  if (!canEdit.value) return
  try {
    await ElMessageBox.confirm(
      `彻底删除「${emp.name}」？此操作不可恢复。\n\n人员记录将从名单中永久移除，以后无法再恢复或接续；\n历史排班记录与统计仍按原快照保留，个人查询里仍能查到。`,
      '彻底删除',
      { type: 'warning', confirmButtonText: '彻底删除', cancelButtonText: '取消' }
    )
    await employeeApi.purge(emp.id)
    ElMessage.success('已彻底删除')
    await refreshData()
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') console.error('操作失败:', e)
  }
}

async function toggleState(emp) {
  if (!canEdit.value) return
  try {
    const newState = emp.state === 1 ? 0 : 1
    const updateData = { state: newState }
    const oldGroupId = emp.group_id
    // 设为不值班时，同时清除组（调入待分配）
    if (newState === 0 && emp.group_id) {
      updateData.group_id = null
    }
    await employeeApi.update(emp.id, updateData)
    // 移出组后重排原组
    if (newState === 0 && oldGroupId) await renumberGroup(oldGroupId, emp.id)
    ElMessage.success(newState === 1 ? '已设为值班' : '已设为不值班，移入待分配')
    await refreshData()
  } catch (e) {
    console.error('操作失败:', e)
    // 失败时同步后端真实状态，避免乐观更新改了 store 但后端未改成功
    await refreshData()
  }
}

function groupName(id) {
  const g = groups.value.find((x) => x.id === id)
  return g?.name || '未分组'
}

function groupOrderId(id) {
  const g = groups.value.find((x) => x.id === id)
  return g?.order_id || null
}

// 批量重命名所有组为组员姓名拼接
async function batchRenameGroups() {
  if (!canEdit.value) return
  try {
    await ElMessageBox.confirm(
      '将所有组名重命名为组内人员姓名拼接（如：张三李二），确认继续？',
      '批量重命名',
      { type: 'info' }
    )
    let count = 0
    for (const g of groups.value) {
      const emps = employees.value.filter(e => e.group_id === g.id && e.state === 1)
      const newName = emps.map(e => e.name).join('') || g.name
      if (newName !== g.name) {
        await groupApi.update(g.id, { name: newName, order_id: g.order_id })
        count++
      }
    }
    ElMessage.success(`已重命名 ${count} 个组`)
    await refreshData()
  } catch (e) { console.error('操作失败:', e) }
}

function exportStaffStatus() {
  if (!canEdit.value) {
    ElMessage.warning('请先登录后再导出')
    return
  }
  if (groups.value.length === 0 && employees.value.length === 0) {
    ElMessage.warning('暂无人员和组数据可导出')
    return
  }
  const title = '人员值班状态表'
  const headers = ['组序号', '组名', '姓名', '值班状态', '组内排序']

  // Sheet1: 人员配置（与排班快照格式一致）
  const empRows = []
  for (const g of groups.value) {
    const gEmps = employees.value.filter(e => e.group_id === g.id)
    for (const emp of gEmps) {
      empRows.push({
        '组序号': g.order_id,
        '组名': g.name,
        '姓名': emp.name,
        '值班状态': emp.state === 1 ? '值班' : '不值班',
        '组内排序': emp.order_id,
      })
    }
    if (gEmps.length === 0) {
      empRows.push({
        '组序号': g.order_id,
        '组名': g.name,
        '姓名': '（空组）',
        '值班状态': '-',
        '组内排序': '-',
      })
    }
  }
  // 如果没有任何行，添加一个空行占位以避免报错
  if (empRows.length === 0) {
    empRows.push({
      '组序号': '-',
      '组名': '-',
      '姓名': '暂无数据',
      '值班状态': '-',
      '组内排序': '-',
    })
  }
  const ws1 = XLSX.utils.json_to_sheet(empRows)
  XLSX.utils.sheet_add_aoa(ws1, [[title]], { origin: 'A1' })
  XLSX.utils.sheet_add_aoa(ws1, [headers], { origin: 'A2' })
  XLSX.utils.sheet_add_json(ws1, empRows, { origin: 'A3', skipHeader: true })
  ws1['!cols'] = [{ wch: 8 }, { wch: 12 }, { wch: 10 }, { wch: 10 }, { wch: 10 }]
  ws1['!merges'] = [{ s: { r: 0, c: 0 }, e: { r: 0, c: 4 } }]

  const wb = XLSX.utils.book_new()
  XLSX.utils.book_append_sheet(wb, ws1, '人员配置')

  // Sheet2: 未分组/不值班人员
  const unassigned = employees.value.filter(e => !e.group_id || e.state === 0)
  if (unassigned.length > 0) {
    const unTitle = '未分组/不值班人员'
    const unHeaders = ['姓名', '所属组', '值班状态']
    const unRows = unassigned.map(emp => ({
      '姓名': emp.name,
      '所属组': emp.group_id ? groupName(emp.group_id) : '未分组',
      '值班状态': emp.state === 1 ? '值班' : '不值班',
    }))
    const ws2 = XLSX.utils.json_to_sheet(unRows)
    XLSX.utils.sheet_add_aoa(ws2, [[unTitle]], { origin: 'A1' })
    XLSX.utils.sheet_add_aoa(ws2, [unHeaders], { origin: 'A2' })
    XLSX.utils.sheet_add_json(ws2, unRows, { origin: 'A3', skipHeader: true })
    ws2['!cols'] = [{ wch: 10 }, { wch: 14 }, { wch: 10 }]
    ws2['!merges'] = [{ s: { r: 0, c: 0 }, e: { r: 0, c: 2 } }]
    XLSX.utils.book_append_sheet(wb, ws2, '未分组不值班')
  }

  const ts = dayjs().format('YYYYMMDDHHmmss')
  XLSX.writeFile(wb, `人员状态_${ts}.xlsx`)
  ElMessage.info('正在导出，请在下载对话框中确认保存')
}

// ===== 导入 Excel =====
const importDialogVisible = ref(false)
const importPreview = ref([])
const importLoading = ref(false)
const importErrors = ref([])
const importWarnings = ref([])
const importMode = ref('append') // 'append' | 'overwrite'
const duplicateNames = ref([]) // 重名检测

function openImportDialog() {
  importErrors.value = []
  importWarnings.value = []
  importPreview.value = []
  importMode.value = 'append'
  duplicateNames.value = []
  importDialogVisible.value = true
}

function downloadStaffTemplate() {
  const title = '人员导入模板'
  const exampleRows = [
    { '组序号': 1, '组名': '甲组', '姓名': '张三', '值班状态': '值班', '组内排序': 1 },
    { '组序号': 1, '组名': '甲组', '姓名': '李四', '值班状态': '值班', '组内排序': 2 },
    { '组序号': 2, '组名': '乙组', '姓名': '王五', '值班状态': '值班', '组内排序': 1 },
    { '组序号': 2, '组名': '乙组', '姓名': '赵六', '值班状态': '不值班', '组内排序': 2 },
  ]
  const ws = XLSX.utils.json_to_sheet(exampleRows)
  XLSX.utils.sheet_add_aoa(ws, [[title]], { origin: 'A1' })
  XLSX.utils.sheet_add_aoa(ws, [Object.keys(exampleRows[0])], { origin: 'A2' })
  XLSX.utils.sheet_add_json(ws, exampleRows, { origin: 'A3', skipHeader: true })
  ws['!cols'] = [{ wch: 8 }, { wch: 12 }, { wch: 10 }, { wch: 10 }, { wch: 10 }]
  ws['!merges'] = [{ s: { r: 0, c: 0 }, e: { r: 0, c: 4 } }]
  const wb = XLSX.utils.book_new()
  XLSX.utils.book_append_sheet(wb, ws, '人员配置')
  XLSX.writeFile(wb, '人员导入模板.xlsx')
}

function handleImportFile(e) {
  const file = e.target.files?.[0]
  if (!file) return
  const reader = new FileReader()
  reader.onload = (evt) => {
    try {
      const data = new Uint8Array(evt.target.result)
      const wb = XLSX.read(data, { type: 'array' })
      const ws = wb.Sheets[wb.SheetNames[0]]
      const rows = XLSX.utils.sheet_to_json(ws, { header: 1, raw: false })
      const dataRows = rows.slice(2).filter(r => r.length > 0 && r[2] && String(r[2]).trim() && String(r[2]) !== '（空组）')
      // 校验
      const errors = []
      const warnings = []
      if (dataRows.length === 0) {
        errors.push('表格中没有数据行')
      }
      const validStatuses = ['值班', '不值班']

      // 组序号/组名一致性检查
      const orderNameMap = new Map() // orderId -> groupName
      const nameOrderMap = new Map() // groupName -> orderId
      for (let i = 0; i < dataRows.length; i++) {
        const r = dataRows[i]
        const rowNum = i + 3
        const orderId = r[0] != null ? Number(r[0]) : null
        const gName = String(r[1] || '').trim()
        if (!gName) {
          errors.push(`第${rowNum}行B列：组名为空`)
          continue
        }
        if (orderId != null) {
          if (orderNameMap.has(orderId) && orderNameMap.get(orderId) !== gName) {
            errors.push(`第${rowNum}行B列：组序号${orderId}对应的组名不一致，已有"${orderNameMap.get(orderId)}"，当前为"${gName}"`)
          }
          orderNameMap.set(orderId, gName)
          if (nameOrderMap.has(gName) && nameOrderMap.get(gName) !== orderId) {
            errors.push(`第${rowNum}行A列：组名"${gName}"对应的组序号不一致，已有${nameOrderMap.get(gName)}，当前为${orderId}`)
          }
          nameOrderMap.set(gName, orderId)
        }
        const empName = String(r[2] || '').trim()
        if (!empName || empName === '（空组）') continue
        if (r[3] !== undefined && !validStatuses.includes(String(r[3]))) {
          errors.push(`第${rowNum}行D列：值班状态应为"值班"或"不值班"，当前为"${r[3]}"`)
        }
      }

      // 重名检测（导入数据内部 + 与现有数据）
      const importNames = new Map() // name -> count
      for (const r of dataRows) {
        const empName = String(r[2] || '').trim()
        if (!empName || empName === '（空组）') continue
        importNames.set(empName, (importNames.get(empName) || 0) + 1)
      }
      const internalDuplicates = [...importNames.entries()].filter(([, c]) => c > 1).map(([n]) => n)
      const existingNames = new Set(employees.value.map(e => e.name))
      const existingGroupNames = new Set(groups.value.map(g => g.name))
      const externalDuplicates = [...importNames.keys()].filter(n => existingNames.has(n))

      if (internalDuplicates.length > 0) {
        errors.push(`导入数据内部有重名：${internalDuplicates.join('、')}，请修改后重新导入`)
      }

      // 追加模式下，与现有人员/组重名均不允许导入（交给人工处理或改用覆盖模式）
      if (importMode.value === 'append') {
        if (externalDuplicates.length > 0) {
          errors.push(`以下人员名与现有人员重复，无法导入：${externalDuplicates.join('、')}（请修改后重试，或改用覆盖模式）`)
        }
        // 组名重名检测：与现有组重名
        const importGroupNames = new Set()
        for (const r of dataRows) {
          const gName = String(r[1] || '').trim()
          if (gName) importGroupNames.add(gName)
        }
        const externalGroupDuplicates = [...importGroupNames].filter(n => existingGroupNames.has(n))
        if (externalGroupDuplicates.length > 0) {
          errors.push(`以下组名与现有组重复，无法导入：${externalGroupDuplicates.join('、')}（请修改后重试，或改用覆盖模式）`)
        }
      }
      duplicateNames.value = []

      importErrors.value = errors
      importWarnings.value = warnings
      if (errors.length > 0) {
        importPreview.value = []
        return
      }

      // 按组聚合
      const groupMap = new Map()
      for (const r of dataRows) {
        const orderId = r[0] != null ? Number(r[0]) : null
        const gName = String(r[1] || '').trim() || '未命名组'
        const empName = String(r[2] || '').trim()
        if (!empName || empName === '（空组）') continue
        const state = r[3] === '不值班' ? 0 : 1
        if (!groupMap.has(gName)) groupMap.set(gName, { order_id: orderId, employees: [] })
        groupMap.get(gName).employees.push({ name: empName, state })
      }
      if (groupMap.size === 0) {
        importErrors.value = ['未解析到有效的人员数据']
        importPreview.value = []
      } else {
        importPreview.value = Array.from(groupMap.entries()).map(([name, data]) => ({ name, order_id: data.order_id, employees: data.employees }))
      }
    } catch (err) {
      ElMessage.error('文件解析失败，请检查是否为有效的 Excel 文件')
    }
  }
  reader.readAsArrayBuffer(file)
  e.target.value = ''
}

async function confirmImport() {
  if (!importPreview.value.length) return
  // 覆盖模式需二次确认
  if (importMode.value === 'overwrite') {
    try {
      await ElMessageBox.confirm(
        '覆盖模式将删除所有现有组和员工，替换为导入数据。此操作不可撤销，确认继续？',
        '覆盖警告',
        { type: 'warning', confirmButtonText: '确认覆盖', cancelButtonText: '取消' }
      )
    } catch { return }
  }
  importLoading.value = true
  try {
    // 构建导入数据：员工以对象形式携带 state，保留不值班员工
    const data = importPreview.value.map(g => ({
      name: g.name,
      employees: g.employees.map(e => ({ name: e.name, state: e.state }))
    }))
    let result
    if (importMode.value === 'overwrite') {
      result = await groupApi.importGroupsOverwrite(data)
    } else {
      result = await groupApi.importGroups(data)
    }
    ElMessage.success(result.msg)
    importDialogVisible.value = false
    importPreview.value = []
    await refreshData()
  } catch (e) { console.error('导入失败:', e) } finally {
    importLoading.value = false
  }
}
</script>

<template>
  <div class="page">
    <!-- 页头 -->
    <div class="page-head">
      <div>
        <h1 class="page-title">人员管理</h1>
        <p class="page-desc">
          {{ canEdit ? '管理值班组与员工，拖拽组标签或「批量调整顺序」可调整轮转顺序' : '查看值班组与人员名单（只读）' }}
        </p>
      </div>
      <div v-if="canEdit" class="flex items-center gap-1.5 flex-wrap">
        <button class="btn-ghost" @click="$router.push('/rules')">
          <el-icon><Operation /></el-icon>排班规则
        </button>
        <button class="btn-ghost" @click="exportStaffStatus">
          <el-icon><Download /></el-icon>导出
        </button>
        <button class="btn-ghost" @click="openImportDialog">
          <el-icon><Upload /></el-icon>导入
        </button>
        <button class="btn-ghost" @click="batchRenameGroups">
          <el-icon><EditPen /></el-icon>一键命名
        </button>
        <button class="btn-ghost" @click="openGroupDialog()">
          <el-icon><Plus /></el-icon>新建组
        </button>
        <button class="btn-ghost" @click="openEmpDialog()">
          <el-icon><Plus /></el-icon>新增员工
        </button>
      </div>
    </div>

    <!-- 只读查看提示：员工账号登录后不显示任何写入口 -->
    <div v-if="!canEdit" class="notice notice-info">
      <el-icon class="mt-0.5 shrink-0"><View /></el-icon>
      <span>
        <span class="font-semibold">只读查看</span> · 当前为员工账号，仅可查看组与人员信息；新建、导入、调整顺序、编辑与删除需管理员操作
      </span>
    </div>

    <!-- 组筛选：全部 / 未分组 / 各组（可拖拽排序） -->
    <div class="toolbar items-start">
      <span class="toolbar-label pt-1">筛选</span>
      <div class="flex-1 min-w-0">
        <div class="flex items-center gap-1.5 flex-wrap">
          <button
            class="px-2.5 py-1 rounded-md text-[13px] transition-colors"
            :class="selectedGroupId === null ? 'bg-[#eef1fe] text-[#3f4bd0] font-semibold' : 'text-[#3f4652] hover:bg-[#f7f8fa]'"
            @click="selectedGroupId = null"
          >
            全部 <span class="num text-xs opacity-60">{{ employees.length }}</span>
          </button>
          <button
            class="px-2.5 py-1 rounded-md text-[13px] transition-colors"
            :class="selectedGroupId === -1 ? 'bg-[#fdf2f2] text-[#b6333a] font-semibold' : 'text-[#6f7785] hover:bg-[#f7f8fa]'"
            @click="selectedGroupId = -1"
          >
            未分组 / 不值班 <span class="num text-xs opacity-60">{{ unassignedCount }}</span>
          </button>
          <button
            class="px-2.5 py-1 rounded-md text-[13px] transition-colors"
            :class="selectedGroupId === -2 ? 'bg-[#eef1fe] text-[#3f4bd0] font-semibold' : 'text-[#6f7785] hover:bg-[#f7f8fa]'"
            @click="selectedGroupId = -2"
          >
            已删除 <span class="num text-xs opacity-60">{{ deletedEmployees.length }}</span>
          </button>
        </div>
        <!-- 选中「未分组 / 不值班」时不再展示组标签：这一档看的正是没有组的人，
             再摆一排组标签既冗余又自相矛盾（曾被反馈"点了未分组，组还在"）。 -->
        <div v-if="selectedGroupId === -1" class="text-xs mt-1.5" style="color: var(--color-faint)">
          当前只显示未分组 / 不值班人员；点击「全部」可回到各组视图并调整组顺序。
        </div>
        <div v-else-if="selectedGroupId === -2" class="text-xs mt-1.5" style="color: var(--color-faint)">
          这里只显示已删除的人员（不再参与排班，并非离职）：历史排班统计仍按原记录保留，自助账号已停用；可「恢复」回人员列表，也可「彻底删除」（会再确认）。
        </div>
        <div v-if="groups.length > 0 && selectedGroupId !== -1 && selectedGroupId !== -2" class="flex items-start gap-1.5 mt-1.5">
          <span class="toolbar-label pt-1">组</span>
          <draggable
            v-model="groups"
            item-key="id"
            class="flex flex-wrap gap-1.5"
            :disabled="!canEdit"
            @end="onGroupDragEnd"
          >
            <template #item="{ element }">
              <div
                class="px-2 py-1 rounded-md text-[13px] transition-colors flex items-center gap-1.5 group cursor-pointer"
                :class="selectedGroupId === element.id
                  ? 'bg-[#eef1fe] text-[#3f4bd0] font-semibold'
                  : 'bg-[#f7f8fa] text-[#3f4652] hover:bg-[#eff1f5]'"
                @click="selectedGroupId = element.id"
              >
                <span class="num text-[10px] opacity-50 font-semibold">{{ element.order_id }}</span>
                <span v-if="canEdit" class="cursor-grab active:cursor-grabbing opacity-30 group-hover:opacity-60 text-xs">⋮⋮</span>
                <span>{{ element.name }}</span>
                <span class="num text-xs opacity-60">{{ element.employee_count }}</span>
                <template v-if="canEdit">
                  <span
                    class="opacity-0 group-hover:opacity-60 hover:!opacity-100 cursor-pointer text-xs"
                    @click.stop="openGroupDialog(element)"
                  >✎</span>
                  <span
                    class="opacity-0 group-hover:opacity-60 hover:!opacity-100 cursor-pointer text-xs"
                    style="color: var(--color-danger)"
                    @click.stop="deleteGroup(element)"
                  >×</span>
                </template>
              </div>
            </template>
          </draggable>
          <button
            v-if="canEdit && groups.length > 1"
            class="px-2 py-1 rounded-md text-xs transition-colors shrink-0"
            style="color: var(--color-muted); border: 1px dashed var(--color-border-strong)"
            title="组多时拖拽太费劲：按序号一次重排全部组"
            @click="openGroupOrderDialog"
          >
            批量调整顺序
          </button>
        </div>
      </div>
    </div>

    <!-- 员工列表 -->
    <div class="card">
      <div class="flex items-center justify-between gap-3 px-3.5 py-2.5" style="border-bottom: 1px solid var(--color-border)">
        <div class="section-title">
          员工列表
          <span class="num text-xs font-normal ml-1" style="color: var(--color-faint)">{{ filteredEmployees.length }}</span>
        </div>
        <el-input
          v-model="keyword"
          placeholder="搜索姓名"
          size="small"
          class="w-44"
          clearable
        >
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
      </div>

      <el-table
        :data="filteredEmployees"
        v-loading="loading"
        style="width: 100%"
        row-key="id"
        max-height="560"
        :border="false"
      >
        <el-table-column label="姓名" prop="name" min-width="120">
          <template #default="{ row }">
            <span class="font-medium" :style="row.deleted_at ? 'color: var(--color-faint)' : 'color: var(--color-text)'">{{ row.name }}</span>
            <span v-if="row.deleted_at" class="text-[11px] ml-1.5" style="color: var(--color-faint)">{{ fmtDeletedAt(row.deleted_at) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="组序号" min-width="80" align="center">
          <template #default="{ row }">
            <span v-if="groupOrderId(row.group_id)" class="num text-[13px]">{{ groupOrderId(row.group_id) }}</span>
            <span v-else style="color: var(--color-faint)">-</span>
          </template>
        </el-table-column>
        <el-table-column label="所属组" min-width="140">
          <template #default="{ row }">
            <span class="text-[13px]" style="color: var(--color-text-secondary)">{{ groupName(row.group_id) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="组内序号" min-width="90" align="center">
          <template #default="{ row }">
            <span v-if="row.group_id && row.state === 1" class="num text-[13px]">{{ row.order_id }}</span>
            <span v-else style="color: var(--color-faint)">-</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" min-width="100">
          <template #default="{ row }">
            <span v-if="row.deleted_at" class="pill pill-danger">已删除</span>
            <button
              v-else-if="canEdit"
              class="pill cursor-pointer transition-colors"
              :class="row.state === 1 ? 'pill-success' : 'pill-neutral'"
              @click="toggleState(row)"
            >
              {{ row.state === 1 ? '值班' : '不值班' }}
            </button>
            <span v-else class="pill" :class="row.state === 1 ? 'pill-success' : 'pill-neutral'">
              {{ row.state === 1 ? '值班' : '不值班' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column v-if="canEdit" label="自助账号" min-width="130" align="center">
          <template #default="{ row }">
            <span v-if="row.deleted_at" class="text-xs" style="color: var(--color-faint)">已停用</span>
            <button
              v-else
              class="pill cursor-pointer transition-colors"
              :class="accountOf(row.id)
                ? (accountOf(row.id).is_active ? 'pill-primary' : 'pill-neutral')
                : 'pill-neutral opacity-70'"
              @click="openAccountDialog(row)"
            >
              <template v-if="accountOf(row.id)">
                {{ accountOf(row.id).is_active ? accountOf(row.id).username : '已停用' }}
              </template>
              <template v-else>未开通</template>
            </button>
          </template>
        </el-table-column>
        <el-table-column v-if="canEdit" label="操作" min-width="180" align="right">
          <template #default="{ row }">
            <template v-if="row.deleted_at">
              <button class="btn-quiet" @click="restoreEmp(row)">
                <el-icon><RefreshLeft /></el-icon>恢复
              </button>
              <button class="btn-danger-ghost" @click="purgeEmp(row)">
                <el-icon><Delete /></el-icon>彻底删除
              </button>
            </template>
            <template v-else>
              <button class="btn-quiet" @click="openAccountDialog(row)">
                <el-icon><Key /></el-icon>账号
              </button>
              <button class="btn-quiet" @click="openEmpDialog(row)">
                <el-icon><Edit /></el-icon>编辑
              </button>
              <button class="btn-danger-ghost" @click="deleteEmp(row)">
                <el-icon><Delete /></el-icon>删除
              </button>
            </template>
          </template>
        </el-table-column>
      </el-table>

      <div v-if="!loading && filteredEmployees.length === 0" class="py-14 text-center text-[13px]" style="color: var(--color-faint)">
        <el-icon size="28" class="mb-2"><UserFilled /></el-icon>
        <div v-if="selectedGroupId === -2">暂无已删除人员</div>
        <div v-else>暂无员工，点击右上角「新增员工」开始</div>
      </div>
    </div>

    <!-- 批量调整组顺序（组多时替代拖拽） -->
    <el-dialog v-model="groupOrderDialogVisible" title="批量调整顺序" width="560px" :close-on-click-modal="false">
      <div class="text-xs mb-2 leading-relaxed" style="color: var(--color-muted)">
        按当前轮转顺序列出全部组。直接改「序号」并回车，该组会插到该位置、其余组自动顺延；
        也可以用 ↑ ↓ 微调，或用 ⤒ / ⤓ 置顶、置底。改完点「保存顺序」一次生效。
      </div>
      <div class="rounded-md overflow-hidden" style="border: 1px solid var(--color-border)">
        <div
          class="grid items-center text-xs px-3 py-2 bg-[#f7f8fa]"
          style="grid-template-columns: 64px 1fr 56px 156px; color: var(--color-muted); border-bottom: 1px solid var(--color-border)"
        >
          <div>序号</div>
          <div>组名</div>
          <div class="text-center">人数</div>
          <div class="text-right">快速调整</div>
        </div>
        <div class="max-h-[52vh] overflow-y-auto">
          <div
            v-for="(g, idx) in groupOrderDraft"
            :key="g.id"
            class="grid items-center px-3 py-1.5 text-[13px]"
            :style="{
              gridTemplateColumns: '64px 1fr 56px 156px',
              borderTop: idx ? '1px solid var(--color-surface-sunken)' : 'none',
            }"
          >
            <div>
              <el-input-number
                :model-value="idx + 1"
                :min="1"
                :max="groupOrderDraft.length"
                :controls="false"
                size="small"
                class="order-num-input"
                @change="(v) => moveGroupTo(idx, v)"
              />
            </div>
            <div class="truncate pr-2 font-medium" style="color: var(--color-text)">{{ g.name }}</div>
            <div class="num text-center text-xs" style="color: var(--color-muted)">{{ g.employee_count }}</div>
            <div class="flex items-center justify-end gap-1">
              <button class="row-move-btn" :disabled="idx === 0" title="置顶（移到第 1 位）" @click="moveGroupTop(idx)">
                <el-icon><Top /></el-icon>
              </button>
              <button class="row-move-btn" :disabled="idx === 0" title="上移一位" @click="moveGroupStep(idx, -1)">
                <el-icon><ArrowUp /></el-icon>
              </button>
              <button class="row-move-btn" :disabled="idx === groupOrderDraft.length - 1" title="下移一位" @click="moveGroupStep(idx, 1)">
                <el-icon><ArrowDown /></el-icon>
              </button>
              <button class="row-move-btn" :disabled="idx === groupOrderDraft.length - 1" title="置底（移到末位）" @click="moveGroupBottom(idx)">
                <el-icon><Bottom /></el-icon>
              </button>
            </div>
          </div>
        </div>
      </div>
      <template #footer>
        <div class="flex items-center justify-between gap-3">
          <div class="text-xs" style="color: var(--color-muted)">
            共 {{ groupOrderDraft.length }} 个组<span v-if="groupOrderDirty" style="color: var(--color-warning)"> · 顺序已改动，尚未保存</span>
          </div>
          <div class="flex items-center gap-2">
            <button class="btn-ghost" :disabled="!groupOrderDirty" @click="resetGroupOrderDraft">还原</button>
            <button class="btn-ghost" @click="groupOrderDialogVisible = false">取消</button>
            <button class="btn-primary" :disabled="!groupOrderDirty || groupOrderSaving" @click="saveGroupOrder">
              {{ groupOrderSaving ? '保存中...' : '保存顺序' }}
            </button>
          </div>
        </div>
      </template>
    </el-dialog>

    <!-- 组编辑弹窗 -->
    <el-dialog v-model="groupDialogVisible" :title="groupDialogTitle" width="400px">
      <el-form label-position="top">
        <el-form-item label="组名">
          <el-input v-model="groupForm.name" placeholder="如：第一组" />
        </el-form-item>
        <el-form-item label="排序号">
          <el-input-number
            v-model="groupForm.order_id"
            :min="1"
            :max="groupForm.id ? groups.length : groups.length + 1"
            controls-position="right"
            style="width: 100%"
          />
          <div class="text-xs mt-1" style="color: var(--color-faint)">修改序号将按插入方式调整，其他组序号依次递补</div>
        </el-form-item>
      </el-form>
      <template #footer>
        <button class="btn-ghost" @click="groupDialogVisible = false">取消</button>
        <button class="btn-primary ml-2" @click="saveGroup">保存</button>
      </template>
    </el-dialog>

    <!-- 员工编辑弹窗 -->
    <el-dialog v-model="empDialogVisible" :title="empDialogTitle" width="440px">
      <el-form label-position="top">
        <el-form-item label="姓名" required>
          <el-input v-model="empForm.name" placeholder="请输入姓名" />
        </el-form-item>
        <el-form-item label="所属组">
          <el-select v-model="empForm.group_id" placeholder="未分组" clearable class="w-full">
            <el-option v-for="g in groups" :key="g.id" :label="`${g.order_id}. ${g.name}`" :value="g.id" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="empForm.group_id && empForm.state === 1" label="组内序号">
          <el-input-number
            v-model="empForm.order_id"
            :min="1"
            :max="empMaxOrder"
            controls-position="right"
            style="width: 100%"
          />
          <div class="text-xs mt-1" style="color: var(--color-faint)">修改序号将按插入方式调整，组内其他成员序号依次递补</div>
        </el-form-item>
        <el-form-item label="参与值班">
          <el-switch v-model="empForm.state" :active-value="1" :inactive-value="0" />
        </el-form-item>
      </el-form>
      <template #footer>
        <button class="btn-ghost" @click="empDialogVisible = false">取消</button>
        <button class="btn-primary ml-2" @click="saveEmp">保存</button>
      </template>
    </el-dialog>

    <!-- 员工自助账号弹窗 -->
    <el-dialog
      v-model="accDialogVisible"
      :title="accTarget ? `自助账号 · ${accTarget.name}` : '自助账号'"
      width="440px"
    >
      <el-form label-position="top">
        <el-form-item label="登录账号" required>
          <el-input v-model="accForm.username" placeholder="用于员工登录，2-30 位" />
        </el-form-item>
        <el-form-item label="登录密码">
          <el-input
            v-model="accForm.password"
            type="password"
            show-password
            :placeholder="accountOf(accTarget?.id) ? '留空表示不修改密码' : '至少 6 位'"
          />
        </el-form-item>
        <el-form-item label="启用登录">
          <el-switch v-model="accForm.is_active" />
        </el-form-item>
      </el-form>
      <div class="notice">
        员工账号只能查看本人值班安排，无法进入排班与统计页面。重置密码会使其已登录的会话立即失效。
      </div>
      <template #footer>
        <div class="flex items-center justify-between">
          <button
            v-if="accountOf(accTarget?.id)"
            class="btn-danger-ghost"
            @click="removeAccount"
          >
            <el-icon><Delete /></el-icon>注销账号
          </button>
          <span v-else></span>
          <div>
            <button class="btn-ghost" @click="accDialogVisible = false">取消</button>
            <button class="btn-primary ml-2" :disabled="accSaving" @click="saveAccount">
              {{ accSaving ? '保存中...' : '保存' }}
            </button>
          </div>
        </div>
      </template>
    </el-dialog>

    <!-- 导入预览弹窗 -->
    <el-dialog v-model="importDialogVisible" title="导入人员与组" width="560px">
      <div class="flex items-center gap-4 mb-3 p-3 rounded-lg bg-[#f7f8fa]">
        <div class="flex-1">
          <div class="text-[13px] font-medium mb-0.5" style="color: var(--color-text)">第一步：下载模板</div>
          <div class="text-xs" style="color: var(--color-muted)">按模板格式填写组和人员信息，同一组序号的组名必须一致</div>
        </div>
        <button class="btn-ghost shrink-0" @click="downloadStaffTemplate">
          <el-icon><Download /></el-icon>下载模板
        </button>
      </div>
      <div class="flex items-center gap-4 mb-3 p-3 rounded-lg bg-[#f7f8fa]">
        <div class="flex-1">
          <div class="text-[13px] font-medium mb-0.5" style="color: var(--color-text)">第二步：选择文件</div>
          <div class="text-xs" style="color: var(--color-muted)">追加模式下，与现有组 / 人员重名将无法导入，请修改后重试或改用覆盖模式</div>
        </div>
        <label class="btn-ghost cursor-pointer shrink-0">
          <el-icon><Upload /></el-icon>选择文件
          <input type="file" accept=".xlsx,.xls" class="hidden" @change="handleImportFile" />
        </label>
      </div>
      <!-- 导入模式选择 -->
      <div class="mb-3 p-3 rounded-lg" style="border: 1px solid var(--color-border)">
        <div class="section-label mb-2">导入模式</div>
        <div class="flex gap-4 flex-wrap">
          <label class="flex items-center gap-1.5 text-xs cursor-pointer">
            <input type="radio" v-model="importMode" value="append" />
            <span style="color: var(--color-text-secondary)">尾部新增</span>
            <span style="color: var(--color-faint)">— 忽略组序号，追加到现有数据末尾</span>
          </label>
          <label class="flex items-center gap-1.5 text-xs cursor-pointer">
            <input type="radio" v-model="importMode" value="overwrite" />
            <span style="color: var(--color-text-secondary)">覆盖</span>
            <span style="color: var(--color-danger)">— 清空现有数据后导入</span>
          </label>
        </div>
      </div>
      <!-- 校验错误 -->
      <div v-if="importErrors.length > 0" class="notice notice-danger">
        <div class="w-full">
          <div class="font-semibold mb-1">数据校验失败</div>
          <div v-for="(err, i) in importErrors" :key="i">{{ err }}</div>
        </div>
      </div>
      <!-- 警告 -->
      <div v-if="importWarnings.length > 0" class="notice notice-warning">
        <div class="w-full">
          <div class="font-semibold mb-1">注意</div>
          <div v-for="(w, i) in importWarnings" :key="i">{{ w }}</div>
        </div>
      </div>
      <!-- 预览 -->
      <div v-if="importPreview.length > 0">
        <div class="text-xs mb-2" style="color: var(--color-muted)">
          预览（共 {{ importPreview.reduce((s,g) => s + g.employees.length, 0) }} 人）
        </div>
        <div v-for="g in importPreview" :key="g.name" class="mb-2 p-2.5 rounded-md bg-[#f7f8fa]">
          <div class="flex items-center gap-2 mb-1.5">
            <span class="font-medium text-[13px]" style="color: var(--color-text)">{{ g.name }}</span>
            <span class="text-xs" style="color: var(--color-faint)">{{ g.employees.length }} 人</span>
          </div>
          <div class="flex flex-wrap gap-1">
            <span
              v-for="emp in g.employees"
              :key="emp.name"
              class="day-badge"
              :class="emp.state === 1 ? 'day-badge-workday' : 'pill-neutral'"
            >
              {{ emp.name }}
            </span>
          </div>
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="importDialogVisible = false; importErrors = []; importWarnings = []">关闭</button>
        <button v-if="importPreview.length > 0" class="btn-primary ml-2" :disabled="importLoading" @click="confirmImport">
          {{ importLoading ? '导入中...' : importMode === 'overwrite' ? '确认覆盖导入' : '确认新增导入' }}
        </button>
      </template>
    </el-dialog>
  </div>
</template>
