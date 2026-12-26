import http from './http'

// 操作日志（操作审计）API —— 只读，管理员专用
export const auditApi = {
  list: (params) => http.get('/audit', { params }),
  facets: () => http.get('/audit/facets'),
}
