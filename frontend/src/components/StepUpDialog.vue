<template>
  <el-dialog
    :model-value="modelValue"
    title="管理员二次验证"
    width="520px"
    :close-on-click-modal="false"
    @update:model-value="emit('update:modelValue', $event)"
    @open="onOpen"
    @closed="onClosed"
  >
    <div class="space-y-3">
      <div class="notice notice-warning">
        <el-icon class="mt-0.5 shrink-0"><WarningFilled /></el-icon>
        <div>
          <div class="font-semibold">{{ targetLabel || '受保护的历史数据' }}</div>
          <div>{{ description || '此操作为高风险修改：验证通过后仅本次有效，执行一次后自动恢复锁定/只读并写入审计记录。' }}</div>
        </div>
      </div>

      <div v-if="challengeLoading" class="text-xs py-4 text-center" style="color: var(--color-muted)">正在获取确认短句…</div>
      <div v-else-if="challengeError" class="notice notice-danger">
        {{ challengeError }}
      </div>
      <template v-else>
        <div>
          <div class="text-xs font-medium mb-1.5" style="color: var(--color-text-secondary)">请完整输入下面这行确认文字</div>
          <div class="flex items-center gap-2 rounded-md px-3 py-2" style="border: 1px dashed var(--color-warning-border); background: var(--color-warning-soft)">
            <span class="mono text-[13px] font-semibold tracking-wide select-all flex-1" style="color: #5f391a">{{ phrase }}</span>
            <button type="button" class="btn-ghost btn-xs shrink-0" @click="copyPhrase">复制</button>
          </div>
        </div>

        <div>
          <label class="text-xs font-medium" style="color: var(--color-text-secondary)">确认短句</label>
          <el-input
            v-model="phraseInput"
            class="mt-1"
            placeholder="请逐字输入上方确认文字"
            autocomplete="off"
            clearable
          />
          <div v-if="phraseInput && !phraseMatched" class="text-[11px] mt-1" style="color: var(--color-danger)">
            与上方确认文字不一致（需完全一致，包含空格与标点）
          </div>
        </div>

        <div>
          <label class="text-xs font-medium" style="color: var(--color-text-secondary)">当前管理员密码</label>
          <el-input
            v-model="password"
            class="mt-1"
            type="password"
            show-password
            placeholder="输入当前登录管理员的密码"
            autocomplete="current-password"
          />
        </div>

        <div>
          <label class="text-xs font-medium" style="color: var(--color-text-secondary)">修改原因 <span class="font-normal" style="color: var(--color-faint)">（可选，将写入审计记录）</span></label>
          <el-input
            v-model="reason"
            class="mt-1"
            maxlength="200"
            show-word-limit
            placeholder="例如：补录历史月份值班人员"
          />
        </div>
      </template>
    </div>
    <template #footer>
      <button type="button" class="btn-ghost" @click="emit('update:modelValue', false)">取消</button>
      <button
        type="button"
        class="btn-warning-solid ml-2"
        :disabled="!canSubmit"
        @click="submit"
      >
        {{ submitting ? '验证中…' : '验证并继续' }}
      </button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { WarningFilled } from '@element-plus/icons-vue'
import { authApi } from '@/api/auth'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  scope: { type: String, default: '' },
  description: { type: String, default: '' },
})
const emit = defineEmits(['update:modelValue', 'verified'])

const challengeLoading = ref(false)
const challengeError = ref('')
const phrase = ref('')
const targetLabel = ref('')
const phraseInput = ref('')
const password = ref('')
const reason = ref('')
const submitting = ref(false)

const phraseMatched = computed(() => !!phrase.value && phraseInput.value.trim() === phrase.value)
const canSubmit = computed(
  () => !challengeLoading.value && !challengeError.value && phraseMatched.value && !!password.value && !submitting.value
)

async function onOpen() {
  phrase.value = ''
  targetLabel.value = ''
  phraseInput.value = ''
  password.value = ''
  reason.value = ''
  challengeError.value = ''
  if (!props.scope) return
  challengeLoading.value = true
  try {
    const data = await authApi.stepUpChallenge(props.scope)
    phrase.value = data.phrase || ''
    targetLabel.value = data.target_label || ''
    if (!phrase.value) challengeError.value = '未获取到确认短句，请关闭后重试'
  } catch (e) {
    challengeError.value = '无法获取确认短句，请关闭后重试'
  } finally {
    challengeLoading.value = false
  }
}

function onClosed() {
  password.value = ''
  phraseInput.value = ''
  reason.value = ''
  challengeError.value = ''
}

async function copyPhrase() {
  try {
    await navigator.clipboard.writeText(phrase.value)
    ElMessage.success('确认短句已复制')
  } catch {
    ElMessage.info('请手动选中上方文字复制')
  }
}

async function submit() {
  if (!canSubmit.value) return
  submitting.value = true
  try {
    const data = await authApi.verifyStepUp({
      scope: props.scope,
      password: password.value,
      phrase: phraseInput.value.trim(),
      reason: reason.value.trim(),
    })
    emit('verified', { token: data.token, scope: data.scope, reason: data.reason || '' })
    emit('update:modelValue', false)
  } catch (e) {
    // 失败原因由全局拦截器提示；清空密码要求重新输入
    password.value = ''
  } finally {
    submitting.value = false
  }
}
</script>
