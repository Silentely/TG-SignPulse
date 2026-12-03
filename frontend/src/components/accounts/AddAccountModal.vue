<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Phone, QrCode, FileDown } from '@lucide/vue'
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
  // 错误文案由面板内联展示：避免用户补齐后顶部仍残留过期提示
  apiCredentialsRef.value?.expand()
  return false
}

/** 成对凭据统一序列化：两项都为空时不下发，由后端按账号配置或全局解析 */
const apiCredentialPayload = (): { api_id?: string; api_hash?: string } => {
  const apiId = form.value.api_id.trim()
  const apiHash = form.value.api_hash.trim()
  if (!apiId && !apiHash) return {}
  // 重登沿用已保存凭据：两项都不下发，避免只传 api_id 触发成对校验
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

// 切换登录方式时保留共享字段（账号名、备注、密码、代理、TData 密码、API 凭据），仅清除错误与加载状态
watch(loginMethod, () => {
  if (!props.isOpen) return
  error.value = ''
  loading.value = false
})

const handleClose = () => {
  reset()
  emit('close')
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
  loading.value = false
  toast.success(t(toastKey))
  emit('success')
  handleClose()
}

const handleLoginSuccess = (token: string) => finishWithToast(token, 'addAccount.loginSuccess')
const handleImportSuccess = (token: string) => finishWithToast(token, 'addAccount.importSuccess')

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
    @close="handleClose"
    :title="loginMethod === 'code' ? t('addAccount.codeTitle') : loginMethod === 'qr' ? t('addAccount.qrTitle') : t('addAccount.importTitle')"
  >
    <div class="space-y-4 pb-2">
      <!-- 登录方式分段切换：普通开关按钮组（aria-pressed），
           不用 tablist/tab 角色——tabs 语义承诺方向键漫游与 tabpanel 关联，本组件未实现 -->
      <div class="ui-segment !grid-cols-3" role="group" :aria-label="t('addAccount.loginMethod')">
        <button
          type="button"
          class="ui-segment-btn"
          :class="loginMethod === 'code' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="loginMethod === 'code'"
          @click="loginMethod = 'code'"
        >
          <Phone class="w-3.5 h-3.5" />
          {{ t('accounts.codeLogin') }}
        </button>
        <button
          type="button"
          class="ui-segment-btn"
          :class="loginMethod === 'qr' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="loginMethod === 'qr'"
          @click="loginMethod = 'qr'"
        >
          <QrCode class="w-3.5 h-3.5" />
          {{ t('accounts.qrLogin') }}
        </button>
        <button
          type="button"
          class="ui-segment-btn"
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

      <!-- Common Fields -->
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

      <!-- Code specific fields -->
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
      />

      <!-- Import specific fields -->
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
      />

      <!-- Cloud Password (only for Code & QR) -->
      <div v-if="loginMethod !== 'import'" class="space-y-1.5">
        <label class="ui-label" for="add-account-2fa">{{ t('addAccount.cloudPassword') }}</label>
        <input
          id="add-account-2fa"
          v-model="form.password"
          type="password"
          autocomplete="new-password"
          :placeholder="t('addAccount.cloudPasswordPlaceholder')"
          class="ui-input"
        >
      </div>

      <!-- Proxy for ALL -->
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

      <!-- 账号级 API 凭据：默认收起，成对填写或均留空 -->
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

      <!-- QR specific block -->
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
      />
    </div>

    <template #footer>
      <div class="w-full flex justify-end gap-2.5">
        <button
          type="button"
          @click="handleClose"
          class="ui-btn-secondary !px-5 !py-2 cursor-pointer"
        >
          {{ t('common.cancel') }}
        </button>
        <button
          type="button"
          @click="handleSave"
          :disabled="loading"
          class="ui-btn-primary !px-5 !py-2 cursor-pointer"
        >
          {{ loading ? t('common.processing') : t('addAccount.confirmSave') }}
        </button>
      </div>
    </template>
  </Modal>
</template>
