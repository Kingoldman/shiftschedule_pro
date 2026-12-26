import http from './http'

// 认证相关 API
export const authApi = {
  login: (username, password) => http.post('/auth/login', { username, password }),
  getMe: () => http.get('/auth/me'),
  changePassword: (oldPassword, newPassword) =>
    http.post('/auth/change-password', { old_password: oldPassword, new_password: newPassword }),
  // 退出登录：让后端清除 httpOnly Cookie
  logout: () => http.post('/auth/logout'),
  // 管理员二次验证：获取确认短句 / 用密码+确认短句换取一次性凭证
  stepUpChallenge: (scope) => http.post('/auth/step-up/challenge', { scope }),
  verifyStepUp: (data) => http.post('/auth/step-up', data),
}
