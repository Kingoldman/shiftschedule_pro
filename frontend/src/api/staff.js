import http from './http'

// 值班组 API
export const groupApi = {
  list: () => http.get('/groups'),
  create: (data) => http.post('/groups', data),
  update: (id, data) => http.put(`/groups/${id}`, data),
  remove: (id) => http.delete(`/groups/${id}`),
  batchSort: (items) => http.put('/groups/batch/sort', { items }),
  importGroups: (data) => http.post('/groups/import', data),
  importGroupsOverwrite: (data) => http.post('/groups/import-overwrite', data),
}

// 员工 API
export const employeeApi = {
  list: (params) => http.get('/employees', { params }),
  create: (data) => http.post('/employees', data),
  update: (id, data) => http.put(`/employees/${id}`, data),
  remove: (id) => http.delete(`/employees/${id}`),
  batchSort: (items) => http.put('/employees/batch/sort', { items }),
  // 新建前预检姓名：是否与在册人员重名、是否存在同名已删除人员（可用于「接续历史」）
  checkName: (name) => http.get('/employees/check-name', { params: { name } }),
  // 已删除人员恢复（保留原 id，历史统计自然连续）
  restore: (id) => http.post(`/employees/${id}/restore`),
  // 彻底删除（不可恢复，仅对已删除人员；历史排班快照与统计仍保留）
  purge: (id) => http.delete(`/employees/${id}/purge`),
}

// 员工自助账号 API（管理员操作）
export const accountApi = {
  // 批量查询所有员工账号状态（避免列表页 N+1 请求）
  list: () => http.get('/employees/accounts'),
  get: (empId) => http.get(`/employees/${empId}/account`),
  upsert: (empId, data) => http.put(`/employees/${empId}/account`, data),
  remove: (empId) => http.delete(`/employees/${empId}/account`),
}

// 排班规则版本与条线 API
export const trackApi = {
  listRules: () => http.get('/tracks/rules'),
  ruleDefaults: () => http.get('/tracks/rule-defaults'),
  createRule: (data) => http.post('/tracks/rules', data),
  updateRule: (ruleId, data) => http.put(`/tracks/rules/${ruleId}`, data),
  saveRuleConfig: (ruleId, data) => http.put(`/tracks/rules/${ruleId}/config`, data),
  lockRule: (ruleId) => http.post(`/tracks/rules/${ruleId}/lock`),
  unlockRule: (ruleId) => http.post(`/tracks/rules/${ruleId}/unlock`),
  deleteRule: (ruleId) => http.delete(`/tracks/rules/${ruleId}`),
  addTrack: (ruleId, data) => http.post(`/tracks/rules/${ruleId}/tracks`, data),
  updateTrack: (trackId, data) => http.put(`/tracks/${trackId}`, data),
  deleteTrack: (trackId) => http.delete(`/tracks/${trackId}`),
  setGroups: (trackId, groupIds) => http.put(`/tracks/${trackId}/groups`, { group_ids: groupIds }),
}

// 员工自助 API（仅返回本人数据）
export const meApi = {
  months: () => http.get('/me/months'),
  schedule: (year, month) => http.get(`/me/schedule/${year}/${month}`),
}
