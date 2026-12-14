<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import { Check, RefreshCw } from '@lucide/vue'
import {
  startQrLogin,
  getQrLoginStatus,
  submitQrPassword,
  cancelQrLogin,
} from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { useI18n } from '../../composables/useI18n'
import { startChainPoll, type ChainPollHandle } from '../../lib/chain-poll'
import { getLocalizedErrorMessage } from '../../lib/types'
import { devLog } from '../../lib/devLog'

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

const qrImage = ref('')
const loginId = ref('')
const needs2FA = ref(false)
/** 二维码加载失败/已过期：清空图片后展示错误占位与重新获取入口 */
const qrLoadFailed = ref(false)
let pollHandle: ChainPollHandle | null = null
let qrRequestSeq = 0
let unmounted = false

const stepIndex = computed(() => {
  if (needs2FA.value) return 3
  if (qrImage.value && loginId.value) return 2
  return 1
})

const hasQrSession = computed(() => Boolean(loginId.value || qrImage.value))

const handleQrImageError = () => {
  qrImage.value = ''
  qrLoadFailed.value = true
}

const cancelPendingLogin = () => {
  qrRequestSeq += 1
  pollHandle?.stop()
  pollHandle = null
  emit('update:activeSession', false)
  if (loginId.value) {
    const token = getAuthToken()
    const pendingLoginId = loginId.value
    loginId.value = ''
    if (token) {
      void cancelQrLogin(token, pendingLoginId).catch((e: unknown) => {
        devLog.warn('cancelQrLogin failed:', getLocalizedErrorMessage(e, t))
      })
    }
  }
}

const reset = () => {
  cancelPendingLogin()
  qrImage.value = ''
  qrLoadFailed.value = false
  needs2FA.value = false
  loginId.value = ''
}

const pollStatus = async (token: string, lid: string) => {
  try {
    const res = await getQrLoginStatus(token, lid)
    if (unmounted || lid !== loginId.value) return
    if (res.status === 'success') {
      pollHandle?.stop()
      pollHandle = null
      loginId.value = ''
      needs2FA.value = false
      emit('update:activeSession', false)
      await props.onLoginSuccess(token)
    } else if (res.status === 'waiting_for_password' || res.status === 'password_required') {
      if (props.password) {
        pollHandle?.stop()
        pollHandle = null
        await handleQrPasswordSubmit(token, lid)
      } else {
        needs2FA.value = true
        emit('update:error', t('addAccount.needPassword'))
        emit('requirePassword')
        pollHandle?.stop()
        pollHandle = null
        emit('update:loading', false)
      }
    } else if (res.status === 'failed' || res.status === 'expired') {
      pollHandle?.stop()
      pollHandle = null
      qrImage.value = ''
      needs2FA.value = false
      emit('update:activeSession', false)
      emit(
        'update:error',
        res.status === 'expired'
          ? t('addAccount.qrExpired')
          : (res.message || t('addAccount.qrFailed')),
      )
      emit('update:loading', false)
    }
  } catch (e) {
    devLog.error('QR Poll error', e)
  }
}

const handleQrPasswordSubmit = async (token: string, lid: string) => {
  emit('update:loading', true)
  emit('update:error', '')
  try {
    const res = await submitQrPassword(token, {
      login_id: lid,
      password: props.password,
    })
    if (res.success) {
      loginId.value = ''
      needs2FA.value = false
      emit('update:activeSession', false)
      await props.onLoginSuccess(token)
      return
    }
    pollHandle?.stop()
    pollHandle = startChainPoll(() => pollStatus(token, lid), { intervalMs: 3000 })
  } catch (e: unknown) {
    emit('update:error', getLocalizedErrorMessage(e, t, t('addAccount.passwordFailed')))
    emit('requirePassword')
    emit('update:loading', false)
  }
}

const handleGetQr = async () => {
  if (!props.accountName) {
    emit('update:error', t('addAccount.nameRequired'))
    return
  }
  if (!props.ensureApiCredentialsValid()) return
  const token = getAuthToken()
  if (!token) return

  const seq = ++qrRequestSeq
  emit('update:loading', true)
  emit('update:error', '')
  needs2FA.value = false
  try {
    const res = await startQrLogin(token, {
      account_name: props.accountName,
      proxy: props.proxy || undefined,
      ...props.getApiCredentialPayload(),
    })
    if (unmounted || seq !== qrRequestSeq) {
      if (res.login_id) {
        void cancelQrLogin(token, res.login_id).catch((e: unknown) => {
          devLog.warn('cancelQrLogin failed:', getLocalizedErrorMessage(e, t))
        })
      }
      return
    }
    loginId.value = res.login_id
    qrImage.value = res.qr_image || ''
    qrLoadFailed.value = false
    emit('update:activeSession', true)

    pollHandle?.stop()
    pollHandle = startChainPoll(() => pollStatus(token, res.login_id), { intervalMs: 3000 })
  } catch (e: unknown) {
    if (!unmounted && seq === qrRequestSeq) {
      emit('update:error', getLocalizedErrorMessage(e, t, t('addAccount.getQrFailed')))
    }
  } finally {
    if (!unmounted && seq === qrRequestSeq) {
      emit('update:loading', false)
    }
  }
}

const submit = async (token: string) => {
  if (!loginId.value) {
    await handleGetQr()
    return
  }
  if (props.password) {
    await handleQrPasswordSubmit(token, loginId.value)
  } else if (pollHandle?.active) {
    emit('update:loading', false)
    emit('update:error', t('addAccount.waitScan'))
  } else {
    pollHandle = null
    emit('update:error', t('addAccount.enterPasswordOrWait'))
    emit('update:loading', false)
  }
}

onUnmounted(() => {
  unmounted = true
  cancelPendingLogin()
})

defineExpose({ submit, reset, generateQr: handleGetQr, hasQrSession, needs2FA })
</script>

<template>
  <div class="ui-form-section mt-2 space-y-3">
    <!-- 3 步扫码进度指示 -->
    <div class="grid grid-cols-3 gap-1.5 text-[11px]" role="status">
      <div
        v-for="(label, idx) in [t('addAccount.qrStepReady'), t('addAccount.qrStepScan'), t('addAccount.qrStepPassword')]"
        :key="idx"
        class="flex items-center gap-1.5 px-2 py-1 rounded-[var(--sp-radius-sm)] border"
        :class="
          stepIndex > idx + 1
            ? 'border-[var(--sp-success)]/35 bg-[var(--sp-success-soft)] text-[var(--sp-success-text)]'
            : stepIndex === idx + 1
              ? 'border-[var(--sp-accent)]/40 bg-[var(--sp-accent-soft)] text-[var(--sp-accent-text)] font-medium'
              : 'border-[var(--sp-border)] bg-[var(--sp-surface)] text-[var(--sp-text-muted)]'
        "
      >
        <Check v-if="stepIndex > idx + 1" class="w-3 h-3 shrink-0" />
        <span v-else class="font-mono text-[10px] shrink-0">{{ idx + 1 }}.</span>
        <span class="truncate">{{ label }}</span>
      </div>
    </div>

    <div class="flex justify-between items-center gap-2">
      <span class="text-xs text-[var(--sp-text-secondary)] font-medium">{{ t('addAccount.qrHint') }}</span>
      <button
        type="button"
        @click="handleGetQr"
        :disabled="loading"
        class="ui-btn-secondary !px-3 !py-1.5 !text-xs cursor-pointer inline-flex items-center gap-1.5 shrink-0"
      >
        <RefreshCw class="w-3 h-3" :class="loading ? 'animate-spin' : ''" />
        {{ qrImage ? t('addAccount.qrRefresh') : t('addAccount.getQr') }}
      </button>
    </div>

    <div class="flex justify-center items-center h-48 w-full bg-[var(--sp-surface)] rounded-[var(--sp-radius)] border border-[var(--sp-border)]">
      <img v-if="qrImage" :src="qrImage" class="w-40 h-40" alt="" @error="handleQrImageError" />
      <div v-else class="flex flex-col items-center gap-2">
        <span class="text-sm text-[var(--sp-text-muted)]">{{ qrLoadFailed ? t('addAccount.qrLoadFailed') : t('addAccount.qrArea') }}</span>
        <button
          v-if="qrLoadFailed"
          type="button"
          class="text-xs text-[var(--sp-info-text)] hover:underline cursor-pointer"
          :disabled="loading"
          @click="handleGetQr"
        >
          {{ t('addAccount.retry') }}
        </button>
      </div>
    </div>
  </div>
</template>
