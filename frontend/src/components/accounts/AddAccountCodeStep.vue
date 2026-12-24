<script setup lang="ts">
import { nextTick, onUnmounted, ref } from 'vue'
import { startAccountLogin, verifyAccountLogin } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import { getErrorCode, getLocalizedErrorMessage } from '../../lib/types'

const props = defineProps<{
  accountName: string
  password: string
  proxy: string
  loading: boolean
  ensureApiCredentialsValid: () => boolean
  getApiCredentialPayload: () => { api_id?: string; api_hash?: string }
  onLoginSuccess: (token: string) => Promise<void>
}>()

const emit = defineEmits<{
  (e: 'update:loading', value: boolean): void
  (e: 'update:error', value: string): void
  (e: 'update:activeSession', value: boolean): void
  (e: 'requirePassword'): void
}>()

const { t } = useI18n()
const toast = useToast()

const phoneNumber = ref('')
const phoneCode = ref('')
const phoneCodeHash = ref('')
const codeSent = ref(false)
const codeInputRef = ref<HTMLInputElement | null>(null)

// 验证码重发倒计时：防止重复点击触发 Telegram 限流
const codeCountdown = ref(0)
let codeTimer: number | undefined

const stopCodeCountdown = () => {
  if (codeTimer !== undefined) {
    window.clearInterval(codeTimer)
    codeTimer = undefined
  }
}

const startCodeCountdown = () => {
  stopCodeCountdown()
  codeCountdown.value = 60
  codeTimer = window.setInterval(() => {
    codeCountdown.value -= 1
    if (codeCountdown.value <= 0) stopCodeCountdown()
  }, 1000)
}

const reset = () => {
  phoneNumber.value = ''
  phoneCode.value = ''
  phoneCodeHash.value = ''
  codeSent.value = false
  emit('update:activeSession', false)
  stopCodeCountdown()
  codeCountdown.value = 0
}

const handleSendCode = async () => {
  if (!props.accountName || !phoneNumber.value) {
    emit('update:error', t('addAccount.namePhoneRequired'))
    return
  }
  if (!props.ensureApiCredentialsValid()) return
  const token = getAuthToken()
  if (!token) return

  emit('update:loading', true)
  emit('update:error', '')
  try {
    const res = await startAccountLogin(token, {
      account_name: props.accountName,
      phone_number: phoneNumber.value,
      proxy: props.proxy || undefined,
      ...props.getApiCredentialPayload(),
    })
    phoneCodeHash.value = res.phone_code_hash
    codeSent.value = true
    emit('update:activeSession', true)
    if (res.session_reset_notice) {
      toast.warning(res.session_reset_notice)
    } else {
      toast.info(t('addAccount.codeSent'))
    }
    startCodeCountdown()
    await nextTick()
    codeInputRef.value?.focus()
  } catch (e: unknown) {
    emit('update:error', getLocalizedErrorMessage(e, t, t('addAccount.sendCodeFailed')))
  } finally {
    emit('update:loading', false)
  }
}

const submit = async (token: string) => {
  if (!phoneCodeHash.value) {
    emit('update:error', t('addAccount.getCodeFirst'))
    emit('update:loading', false)
    return
  }
  if (!phoneCode.value) {
    emit('update:error', t('addAccount.enterCode'))
    emit('update:loading', false)
    return
  }
  if (!props.ensureApiCredentialsValid()) {
    emit('update:loading', false)
    return
  }

  try {
    await verifyAccountLogin(token, {
      account_name: props.accountName,
      phone_number: phoneNumber.value,
      phone_code: phoneCode.value,
      phone_code_hash: phoneCodeHash.value,
      password: props.password || undefined,
      proxy: props.proxy || undefined,
      ...props.getApiCredentialPayload(),
    })
    emit('update:activeSession', false)
    await props.onLoginSuccess(token)
  } catch (e: unknown) {
    const code = getErrorCode(e)
    if (code === 'SESSION_PASSWORD_NEEDED') {
      emit('update:error', t('addAccount.needPassword'))
      emit('requirePassword')
    } else if (code === 'PASSWORD_HASH_INVALID') {
      emit('update:error', t('addAccount.passwordFailed'))
      emit('requirePassword')
    } else {
      emit('update:error', getLocalizedErrorMessage(e, t) || t('addAccount.verifyFailed'))
    }
  } finally {
    emit('update:loading', false)
  }
}

onUnmounted(() => {
  stopCodeCountdown()
})

defineExpose({ submit, reset })
</script>

<template>
  <div class="space-y-1.5">
    <label class="ui-label" for="add-account-phone">
      {{ t('addAccount.phone') }} <span class="text-[var(--sp-danger-text)]">*</span>
    </label>
    <input
      id="add-account-phone"
      v-model="phoneNumber"
      type="tel"
      autocomplete="tel"
      :placeholder="t('addAccount.phonePlaceholder')"
      class="ui-input"
    >
  </div>
  <div class="space-y-1.5">
    <label class="ui-label" for="add-account-code">
      {{ t('addAccount.verifyCode') }} <span class="text-[var(--sp-danger-text)]">*</span>
    </label>
    <div class="flex gap-2">
      <input
        id="add-account-code"
        ref="codeInputRef"
        v-model="phoneCode"
        type="text"
        inputmode="numeric"
        autocomplete="one-time-code"
        :placeholder="t('addAccount.codePlaceholder')"
        class="ui-input flex-1 font-mono"
      >
      <button
        type="button"
        @click="handleSendCode"
        :disabled="loading || codeCountdown > 0"
        class="ui-btn-secondary !px-4 !py-2 whitespace-nowrap cursor-pointer"
      >
        {{ codeCountdown > 0 ? t('addAccount.resendIn', { s: codeCountdown }) : codeSent ? t('addAccount.resendCode') : t('addAccount.getCode') }}
      </button>
    </div>
  </div>
</template>
