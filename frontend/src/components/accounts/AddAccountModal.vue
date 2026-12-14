<script setup lang="ts">
import { computed, nextTick, ref, toRef, watch } from 'vue'
import { ChevronDown, ChevronRight, Phone, QrCode, FileDown } from '@lucide/vue'
import Modal from '../Modal.vue'
import AccountApiCredentials from './AccountApiCredentials.vue'
import AddAccountCodeStep from './AddAccountCodeStep.vue'
import AddAccountImportStep from './AddAccountImportStep.vue'
import AddAccountQrStep from './AddAccountQrStep.vue'
import { updateAccount } from '../../lib/api'
import {
  canKeepExistingHash as resolveCanKeepExistingHash,
  validateAccountApiCredentials,
} from '../../lib/api-credentials'
import { getAuthToken } from '../../lib/api/core'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import { useFormDirtyGuard } from '../../composables/useFormDirtyGuard'
import { devLog } from '../../lib/devLog'

const { t } = useI18n()
const toast = useToast()

const props = withDefaults(
  defineProps<{
    isOpen: boolean
    initialMethod?: 'code' | 'qr' | 'import'
    initialAccountName?: string
    /** 重新登录已有账号：展示并复用该账号已保存的 API 凭据 */
    reloginMode?: boolean
    initialApiId?: string
    initialApiHash?: string
    /** 已保存 Hash 所属的 API ID；留空 Hash 只在 ID 未变时表示沿用 */
    savedApiId?: string
    initialHasApiHash?: boolean
    initialApiHashMasked?: string | null
    initialHasCustomApi?: boolean
  }>(),
  {
    reloginMode: false,
    initialApiId: '',
    initialApiHash: '',
    savedApiId: '',
    initialHasApiHash: false,
    initialApiHashMasked: null,
    initialHasCustomApi: false,
  },
)
const emit = defineEmits<{ (e: 'close'): void; (e: 'success'): void }>()

const loginMethod = ref<'code' | 'qr' | 'import'>('code')

const form = ref({
  account_name: '',
  remark: '',
  password: '',
  proxy: '',
  tdata_password: '',
  api_id: '',
  api_hash: '',
})

const loading = ref(false)
const error = ref('')
const activeAuthSession = ref(false)
const showMoreOptions = ref(false)
const requires2FA = ref(false)
const twoFaInputRef = ref<HTMLInputElement | null>(null)

/** 高级设置（账号级 API 凭据）组件引用：提交前展开并展示校验错误 */
const apiCredentialsRef = ref<InstanceType<typeof AccountApiCredentials> | null>(null)
const codeStepRef = ref<InstanceType<typeof AddAccountCodeStep> | null>(null)
const importStepRef = ref<InstanceType<typeof AddAccountImportStep> | null>(null)
const qrStepRef = ref<InstanceType<typeof AddAccountQrStep> | null>(null)

// 只认后端已保存的 API ID；initialApiId 可能只是编辑弹窗里的草稿，
// 用它兜底会把「新 ID + 旧 Hash」误判为可沿用。
const savedApiId = computed(() => String(props.savedApiId || '').trim())

/** 重登时沿用已保存 Hash：仅当账号已有 Hash 且 API ID 未改动 */
const canKeepExistingHash = computed(() =>
  resolveCanKeepExistingHash({
    isExistingAccount: props.reloginMode,
    hasExistingHash: props.initialHasApiHash,
    apiId: form.value.api_id,
    savedApiId: savedApiId.value,
  }),
)

const ensureApiCredentialsValid = (): boolean => {
  const check = validateAccountApiCredentials(form.value.api_id, form.value.api_hash, {
    canKeepExistingHash: canKeepExistingHash.value,
  })
  if (check.valid) return true
  apiCredentialsRef.value?.expand()
  return false
}

/** 成对凭据统一序列化：两项都为空时不下发，由后端按账号配置或全局解析 */
const apiCredentialPayload = (): { api_id?: string; api_hash?: string } => {
  const apiId = form.value.api_id.trim()
  const apiHash = form.value.api_hash.trim()
  if (!apiId && !apiHash) return {}
  if (canKeepExistingHash.value && !apiHash) return {}
  return { api_id: apiId || undefined, api_hash: apiHash || undefined }
}

const reset = () => {
  codeStepRef.value?.reset()
  importStepRef.value?.reset()
  qrStepRef.value?.reset()
  form.value = {
    account_name: props.initialAccountName || '',
    remark: '',
    password: '',
    proxy: '',
    tdata_password: '',
    api_id: props.reloginMode ? String(props.initialApiId || '') : '',
    api_hash: props.reloginMode ? String(props.initialApiHash || '') : '',
  }
  error.value = ''
  loading.value = false
  activeAuthSession.value = false
  showMoreOptions.value = false
  requires2FA.value = false
}

watch(
  () => props.isOpen,
  (val) => {
    if (val) {
      if (props.initialMethod) loginMethod.value = props.initialMethod
      reset()
    } else {
      reset()
    }
  },
)

// 切换登录方式时保留共享字段，仅清除错误、加载状态与待验证状态
watch(loginMethod, () => {
  if (!props.isOpen) return
  error.value = ''
  loading.value = false
  activeAuthSession.value = false
  requires2FA.value = false
})

// 仅当存在进行中的验证码/扫码/已选导入文件会话时触发防丢拦截（不影响纯查看/重登取消）
const { requestClose } = useFormDirtyGuard({
  isDirty: activeAuthSession,
  active: toRef(props, 'isOpen'),
  guardBeforeUnload: false,
  guardRouteLeave: false,
  getPrompt: () => ({
    title: t('common.discardChanges'),
    message: t('addAccount.discardConfirm'),
    confirmText: t('common.discardChanges'),
    cancelText: t('common.cancel'),
    danger: true,
  }),
})

const handleRequestClose = () => {
  if (loading.value) return
  void requestClose(() => {
    reset()
    emit('close')
  })
}

const handleRequirePassword = async () => {
  requires2FA.value = true
  showMoreOptions.value = true
  await nextTick()
  twoFaInputRef.value?.focus()
}

/** 登录成功后保存备注：失败仅告警，不阻断登录流程 */
const saveRemarkIfPresent = async (token: string) => {
  if (!form.value.remark) return
  try {
    await updateAccount(token, form.value.account_name, { remark: form.value.remark })
  } catch (err) {
    devLog.warn('登录成功但备注保存失败', err)
  }
}

const finishWithToast = async (token: string, toastKey: 'addAccount.loginSuccess' | 'addAccount.importSuccess') => {
  await saveRemarkIfPresent(token)
  activeAuthSession.value = false
  loading.value = false
  toast.success(t(toastKey))
  reset()
  emit('success')
  emit('close')
}

const handleLoginSuccess = (token: string) => finishWithToast(token, 'addAccount.loginSuccess')
const handleImportSuccess = (token: string) => finishWithToast(token, 'addAccount.importSuccess')

const primaryCtaLabel = computed(() => {
  if (loading.value) return t('common.processing')
  if (loginMethod.value === 'qr') {
    if (!qrStepRef.value?.hasQrSession) return t('addAccount.getQr')
    return t('addAccount.confirmSave')
  }
  return t('addAccount.confirmSave')
})

const handleSave = async () => {
  const token = getAuthToken()
  if (!token) return

  loading.value = true
  error.value = ''

  if (loginMethod.value === 'import') {
    await importStepRef.value?.submit(token)
    return
  }
  if (loginMethod.value === 'code') {
    await codeStepRef.value?.submit(token)
    return
  }
  await qrStepRef.value?.submit(token)
}
</script>

<template>
  <Modal
    :isOpen="isOpen"
    :title="loginMethod === 'code' ? t('addAccount.codeTitle') : loginMethod === 'qr' ? t('addAccount.qrTitle') : t('addAccount.importTitle')"
    size="md"
    :busy="loading"
    :close-on-backdrop="!loading && !activeAuthSession"
    @close="handleRequestClose"
    @shortcut-submit="handleSave"
  >
    <div class="space-y-4 pb-2">
      <!-- 登录方式分段切换 -->
      <div class="ui-segment !grid-cols-3" role="group" :aria-label="t('addAccount.loginMethod')">
        <button
          type="button"
          class="ui-segment-btn cursor-pointer"
          :class="loginMethod === 'code' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="loginMethod === 'code'"
          @click="loginMethod = 'code'"
        >
          <Phone class="w-3.5 h-3.5" />
          {{ t('accounts.codeLogin') }}
        </button>
        <button
          type="button"
          class="ui-segment-btn cursor-pointer"
          :class="loginMethod === 'qr' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="loginMethod === 'qr'"
          @click="loginMethod = 'qr'"
        >
          <QrCode class="w-3.5 h-3.5" />
          {{ t('accounts.qrLogin') }}
        </button>
        <button
          type="button"
          class="ui-segment-btn cursor-pointer"
          :class="loginMethod === 'import' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="loginMethod === 'import'"
          @click="loginMethod = 'import'"
        >
          <FileDown class="w-3.5 h-3.5" />
          {{ t('accounts.importSession') }}
        </button>
      </div>

      <div v-if="error" class="ui-alert-error" role="alert">
        {{ error }}
      </div>

      <!-- 核心字段：账号名 + 对应登录方式主体 -->
      <div class="space-y-1.5">
        <label class="ui-label" for="add-account-name">
          {{ t('addAccount.accountName') }} <span class="text-[var(--sp-danger-text)]">*</span>
        </label>
        <input
          id="add-account-name"
          v-model="form.account_name"
          type="text"
          autocomplete="off"
          :placeholder="t('addAccount.accountNamePlaceholder')"
          class="ui-input"
        >
      </div>

      <AddAccountCodeStep
        v-if="loginMethod === 'code'"
        ref="codeStepRef"
        :account-name="form.account_name"
        :password="form.password"
        :proxy="form.proxy"
        :loading="loading"
        :ensure-api-credentials-valid="ensureApiCredentialsValid"
        :get-api-credential-payload="apiCredentialPayload"
        :on-login-success="handleLoginSuccess"
        @update:loading="loading = $event"
        @update:error="error = $event"
        @update:active-session="activeAuthSession = $event"
        @require-password="handleRequirePassword"
      />

      <AddAccountQrStep
        v-if="loginMethod === 'qr'"
        ref="qrStepRef"
        :account-name="form.account_name"
        :password="form.password"
        :proxy="form.proxy"
        :loading="loading"
        :ensure-api-credentials-valid="ensureApiCredentialsValid"
        :get-api-credential-payload="apiCredentialPayload"
        :on-login-success="handleLoginSuccess"
        @update:loading="loading = $event"
        @update:error="error = $event"
        @update:active-session="activeAuthSession = $event"
        @require-password="handleRequirePassword"
      />

      <AddAccountImportStep
        v-if="loginMethod === 'import'"
        ref="importStepRef"
        :account-name="form.account_name"
        :proxy="form.proxy"
        :tdata-password="form.tdata_password"
        :ensure-api-credentials-valid="ensureApiCredentialsValid"
        :get-api-credential-payload="apiCredentialPayload"
        :on-import-success="handleImportSuccess"
        @update:account-name="form.account_name = $event"
        @update:tdata-password="form.tdata_password = $event"
        @update:loading="loading = $event"
        @update:error="error = $event"
        @update:active-session="activeAuthSession = $event"
      />

      <!-- 按需出现的两步验证输入框（触发 SESSION_PASSWORD_NEEDED 时自动展开并聚焦） -->
      <div v-if="loginMethod !== 'import' && (requires2FA || form.password)" class="space-y-1.5">
        <label class="ui-label" for="add-account-2fa">{{ t('addAccount.cloudPassword') }}</label>
        <input
          id="add-account-2fa"
          ref="twoFaInputRef"
          v-model="form.password"
          type="password"
          autocomplete="new-password"
          :placeholder="t('addAccount.cloudPasswordPlaceholder')"
          class="ui-input"
        >
      </div>

      <!-- 折叠更多次要选项（备注 / 代理 / 未触发时的 2FA 密码） -->
      <div class="border border-[var(--sp-border)] rounded-[var(--sp-radius)] bg-[var(--sp-surface-subtle)]">
        <button
          type="button"
          class="w-full px-3 py-2 flex items-center justify-between text-xs font-medium text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)] cursor-pointer"
          :aria-expanded="showMoreOptions"
          @click="showMoreOptions = !showMoreOptions"
        >
          <span>{{ t('addAccount.moreOptions') }}</span>
          <ChevronDown v-if="showMoreOptions" class="w-3.5 h-3.5 text-[var(--sp-text-muted)]" />
          <ChevronRight v-else class="w-3.5 h-3.5 text-[var(--sp-text-muted)]" />
        </button>
        <div v-if="showMoreOptions" class="px-3 pb-3 pt-1 space-y-3 border-t border-[var(--sp-border-subtle)]">
          <div class="space-y-1.5">
            <label class="ui-label" for="add-account-remark">{{ t('addAccount.remark') }}</label>
            <input
              id="add-account-remark"
              v-model="form.remark"
              type="text"
              :placeholder="t('addAccount.remarkPlaceholder')"
              class="ui-input"
            >
          </div>
          <div v-if="loginMethod !== 'import' && !requires2FA && !form.password" class="space-y-1.5">
            <label class="ui-label" for="add-account-2fa-opt">{{ t('addAccount.cloudPassword') }}</label>
            <input
              id="add-account-2fa-opt"
              v-model="form.password"
              type="password"
              autocomplete="new-password"
              :placeholder="t('addAccount.cloudPasswordPlaceholder')"
              class="ui-input"
            >
          </div>
          <div class="space-y-1.5">
            <label class="ui-label" for="add-account-proxy">{{ t('addAccount.proxy') }}</label>
            <input
              id="add-account-proxy"
              v-model="form.proxy"
              type="text"
              :placeholder="t('addAccount.proxyPlaceholder')"
              class="ui-input"
            >
          </div>
        </div>
      </div>

      <!-- 账号级 API 凭据：保持直达入口（重登测试与用户高级设置共用） -->
      <AccountApiCredentials
        ref="apiCredentialsRef"
        v-model:api-id="form.api_id"
        v-model:api-hash="form.api_hash"
        :relogin-mode="reloginMode"
        :has-custom-api="initialHasCustomApi"
        :has-api-hash="initialHasApiHash"
        :api-hash-masked="initialApiHashMasked"
        :keep-api-id="savedApiId"
      />
    </div>

    <template #footer>
      <div class="w-full flex justify-end gap-2.5">
        <button
          type="button"
          :disabled="loading"
          @click="handleRequestClose"
          class="ui-btn-secondary !px-5 !py-2 cursor-pointer"
        >
          {{ t('common.cancel') }}
        </button>
        <button
          type="button"
          @click="handleSave"
          :disabled="loading"
          class="ui-btn-primary !px-5 !py-2 cursor-pointer inline-flex items-center gap-1.5"
        >
          <span v-if="loading" class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
          {{ primaryCtaLabel }}
        </button>
      </div>
    </template>
  </Modal>
</template>
