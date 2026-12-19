<script setup lang="ts">
import { computed, ref, toRef, watch, onUnmounted } from 'vue'
import { Copy, Download, RefreshCw } from '@lucide/vue'
import { useRouter } from 'vue-router'
import Modal from '../Modal.vue'
import ProfilePasskeys from './ProfilePasskeys.vue'
import { changePassword, changeUsername, getTOTPStatus, setupTOTP, fetchTOTPQRCode, enableTOTP, disableTOTP, regenerateRecoveryCodes } from '../../lib/api'
import { peekPasskeyEnabled, refreshPasskeyStatus } from '../../lib/passkey-status'
import { getAuthToken } from '../../lib/api/core'
import { copyToClipboard } from '../../lib/clipboard'
import { downloadBlob } from '../../lib/download'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import { useFormDirtyGuard } from '../../composables/useFormDirtyGuard'
import { useAuthStore } from '../../stores/auth'
import { getLocalizedErrorMessage } from '../../lib/types'
import { useLatestResponseGuard } from '../../lib/latest-response'
import { devLog } from '../../lib/devLog'
import { isWebAuthnSupported } from '../../lib/webauthn'

const { t } = useI18n()
const toast = useToast()
const authStore = useAuthStore()

const props = defineProps<{ isOpen: boolean }>()
const emit = defineEmits<{ (e: 'close'): void }>()
const router = useRouter()

const activeTab = ref<'username' | 'password' | 'totp' | 'passkeys'>('username')
const form = ref({
  old_password: '',
  new_password: ''
})

const usernameForm = ref({
  new_username: '',
  password: ''
})

const loading = ref(false)
const error = ref('')
const successMessage = ref('')
type PasskeyState = 'loading' | 'enabled' | 'disabled' | 'unsupported' | 'failed'
const passkeyState = ref<PasskeyState>('loading')
const passkeyPanel = ref<InstanceType<typeof ProfilePasskeys> | null>(null)
const busy = computed(() => loading.value || Boolean(passkeyPanel.value?.busy))
const passkeyStatusGuard = useLatestResponseGuard()

const checkPasskeyStatus = async () => {
  const seq = passkeyStatusGuard.next()
  if (!isWebAuthnSupported()) {
    passkeyState.value = 'unsupported'
    return
  }
  const cached = peekPasskeyEnabled()
  if (cached !== null) passkeyState.value = cached ? 'enabled' : 'disabled'
  try {
    const enabled = await refreshPasskeyStatus()
    if (passkeyStatusGuard.isCurrent(seq)) passkeyState.value = enabled ? 'enabled' : 'disabled'
  } catch {
    // 刷新失败时保留已缓存的可用状态，仅无缓存时展示失败态与重试。
    if (passkeyStatusGuard.isCurrent(seq) && cached === null) passkeyState.value = 'failed'
  }
}

const handleUsernameChange = async () => {
  const token = getAuthToken()
  if (!token) return

  loading.value = true
  error.value = ''
  successMessage.value = ''
  try {
    const res = await changeUsername(token, usernameForm.value.new_username, usernameForm.value.password)
    successMessage.value = t('profile.usernameChanged')
    toast.success(t('profile.usernameChanged'))
    usernameForm.value.new_username = ''
    usernameForm.value.password = ''
    // If a new token is returned, update it via authStore to keep state in sync
    if (res.access_token) {
      authStore.setToken(res.access_token)
    }
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('profile.changeFailed'))
  } finally {
    loading.value = false
  }
}

const handlePasswordChange = async () => {
  const token = getAuthToken()
  if (!token) return

  loading.value = true
  error.value = ''
  successMessage.value = ''
  try {
    await changePassword(token, form.value.old_password, form.value.new_password)
    successMessage.value = t('profile.passwordChanged')
    toast.success(t('profile.passwordChanged'))
    form.value.old_password = ''
    form.value.new_password = ''
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('profile.changeFailed'))
  } finally {
    loading.value = false
  }
}

// TOTP logic
const totpEnabled = ref(false)
const totpStatus = ref<'loading' | 'ready' | 'failed'>('loading')
const qrUrl = ref('')
/** TOTP 二维码加载失败标记：失败时展示错误态与重试，而非永久「加载中」 */
const qrLoadFailed = ref(false)
const totpCode = ref('')
const totpSecret = ref('')
const recoveryCodes = ref<string[]>([])
const recoveryRemaining = ref(0)
const recoveryCopied = ref(false)
const showRegenerate = ref(false)
const regeneratePassword = ref('')

const resetRecoveryState = () => {
  recoveryCodes.value = []
  recoveryRemaining.value = 0
  recoveryCopied.value = false
  showRegenerate.value = false
  regeneratePassword.value = ''
}

/** 回收二维码 blob URL：关闭/重新获取/卸载时调用，防止会话内累积泄漏 */
const revokeQrUrl = () => {
  if (qrUrl.value) {
    try {
      URL.revokeObjectURL(qrUrl.value)
    } catch {
      /* ignore */
    }
    qrUrl.value = ''
  }
}

/** TOTP 检查响应守卫：快速关开弹窗时丢弃先发的过期响应，
 * 避免旧二维码/旧 pending secret 覆盖最新状态（扫旧码启用必失败） */
const totpGuard = useLatestResponseGuard()
const totpStatusGuard = useLatestResponseGuard()
const recoveryGuard = useLatestResponseGuard()

const refreshTOTPStatus = async (token = getAuthToken()) => {
  const seq = totpStatusGuard.next()
  totpStatus.value = 'loading'
  if (!token) {
    totpStatus.value = 'failed'
    return
  }
  try {
    const res = await getTOTPStatus(token)
    if (!totpStatusGuard.isCurrent(seq)) return
    if (!res.enabled && totpEnabled.value) {
      resetRecoveryState()
      totpCode.value = ''
    }
    totpEnabled.value = res.enabled
    recoveryRemaining.value = res.recovery_codes_remaining ?? 0
    totpStatus.value = 'ready'
    return res
  } catch (e) {
    if (!totpStatusGuard.isCurrent(seq)) return
    totpStatus.value = 'failed'
    devLog.error('Failed to get TOTP status', e)
  }
}

const checkTOTP = async () => {
  const seq = totpGuard.next()
  revokeQrUrl()
  totpSecret.value = ''
  qrLoadFailed.value = false
  const token = getAuthToken()
  const res = await refreshTOTPStatus(token)
  if (!totpGuard.isCurrent(seq) || !res || res.enabled) return
  try {
    // Must call setup first to generate a pending secret, then fetch QR
    const setupRes = await setupTOTP(token)
    if (!totpGuard.isCurrent(seq) || totpEnabled.value) return
    totpSecret.value = setupRes.secret || ''
    const url = await fetchTOTPQRCode(token)
    if (!totpGuard.isCurrent(seq) || totpEnabled.value) {
      // 过期响应的 blob URL 立即回收，防泄漏
      try {
        URL.revokeObjectURL(url)
      } catch {
        /* ignore */
      }
      return
    }
    qrUrl.value = url
  } catch (e) {
    if (!totpGuard.isCurrent(seq)) return
    devLog.error('Failed to prepare TOTP QR code', e)
    qrLoadFailed.value = true
  }
}

watch(() => props.isOpen, (val) => {
  if (val) {
    checkPasskeyStatus()
  } else {
    // 关闭时使在途 TOTP 响应失效，并重置状态（恢复码仅展示一次，关闭即清除）
    totpGuard.invalidate()
    totpStatusGuard.invalidate()
    recoveryGuard.invalidate()
    passkeyStatusGuard.invalidate()
    passkeyState.value = 'loading'
    revokeQrUrl()
    totpCode.value = ''
    totpSecret.value = ''
    resetRecoveryState()
    activeTab.value = 'username'
    error.value = ''
    successMessage.value = ''
  }
}, { immediate: true })

watch(activeTab, (tab) => {
  if (!props.isOpen) return
  if (tab === 'totp') void checkTOTP()
})

const handleEnableTOTP = async () => {
  if (!totpCode.value || loading.value || totpStatus.value !== 'ready') return
  const token = getAuthToken()
  if (!token) return

  const seq = recoveryGuard.next()
  loading.value = true
  error.value = ''
  try {
    const res = await enableTOTP(token, totpCode.value)
    if (!recoveryGuard.isCurrent(seq)) return
    totpEnabled.value = true
    recoveryCodes.value = Array.isArray(res.recovery_codes) ? res.recovery_codes : []
    recoveryRemaining.value = recoveryCodes.value.length
    recoveryCopied.value = false
    successMessage.value = t('profile.totpEnableSuccess')
    toast.success(t('profile.totpEnableSuccess'))
    totpCode.value = ''
    await checkTOTP()
  } catch (e: unknown) {
    if (!recoveryGuard.isCurrent(seq)) return
    error.value = getLocalizedErrorMessage(e, t, t('profile.verifyFailed'))
  } finally {
    loading.value = false
  }
}

const handleDisableTOTP = async () => {
  if (!totpCode.value || loading.value || totpStatus.value !== 'ready') return
  const token = getAuthToken()
  if (!token) return

  loading.value = true
  error.value = ''
  try {
    await disableTOTP(token, totpCode.value)
    totpEnabled.value = false
    successMessage.value = t('profile.totpDisableSuccess')
    toast.success(t('profile.totpDisableSuccess'))
    totpCode.value = ''
    resetRecoveryState()
    await checkTOTP()
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('profile.disableFailed'))
  } finally {
    loading.value = false
  }
}

const handleCopyRecoveryCodes = async () => {
  if (!recoveryCodes.value.length) return
  const copied = await copyToClipboard(recoveryCodes.value.join('\n'))
  recoveryCopied.value = copied
  if (copied) toast.success(t('profile.recoveryCodesCopied'))
  else toast.error(t('profile.recoveryCodesCopyFailed'))
}

const handleDownloadRecoveryCodes = () => {
  if (!recoveryCodes.value.length) return
  const content = [
    t('profile.recoveryCodesDownloadTitle'),
    '',
    ...recoveryCodes.value,
    '',
    t('profile.recoveryCodesDownloadHint'),
  ].join('\n') + '\n'
  downloadBlob(
    new Blob([content], { type: 'text/plain;charset=utf-8' }),
    'tg-signpulse-recovery-codes.txt',
  )
}

const dismissRecoveryCodes = () => {
  recoveryCodes.value = []
  recoveryCopied.value = false
}

const handleRegenerateRecoveryCodes = async () => {
  if (!regeneratePassword.value || loading.value) return
  const token = getAuthToken()
  if (!token) return

  const seq = recoveryGuard.next()
  loading.value = true
  error.value = ''
  try {
    const res = await regenerateRecoveryCodes(token, regeneratePassword.value)
    if (!recoveryGuard.isCurrent(seq)) return
    recoveryCodes.value = Array.isArray(res.recovery_codes) ? res.recovery_codes : []
    recoveryRemaining.value = res.recovery_codes_remaining ?? recoveryCodes.value.length
    recoveryCopied.value = false
    showRegenerate.value = false
    regeneratePassword.value = ''
    successMessage.value = t('profile.recoveryCodesRegenerated')
    toast.success(t('profile.recoveryCodesRegenerated'))
  } catch (e: unknown) {
    if (!recoveryGuard.isCurrent(seq)) return
    error.value = getLocalizedErrorMessage(e, t, t('profile.regenerateRecoveryFailed'))
  } finally {
    loading.value = false
  }
}

const handleLogout = () => {
  authStore.clearToken()
  router.push('/login')
}

const isDirty = computed(() =>
  Boolean(
    usernameForm.value.new_username.trim() ||
    usernameForm.value.password.trim() ||
    form.value.old_password.trim() ||
    form.value.new_password.trim() ||
    totpCode.value.trim() ||
    regeneratePassword.value.trim() ||
    passkeyPanel.value?.isDirty,
  ),
)

const { requestClose } = useFormDirtyGuard({
  isDirty,
  active: toRef(props, 'isOpen'),
  guardBeforeUnload: false,
  guardRouteLeave: false,
  getPrompt: () => ({
    title: t('common.discardChanges'),
    message: t('settings.profileDiscardConfirm'),
    confirmText: t('common.discardChanges'),
    cancelText: t('common.cancel'),
    danger: true,
  }),
})

const handleClose = () => {
  void requestClose(() => emit('close'), busy.value)
}

const handleShortcutSubmit = () => {
  if (busy.value) return
  if (activeTab.value === 'username' && usernameForm.value.new_username && usernameForm.value.password) {
    void handleUsernameChange()
  } else if (activeTab.value === 'password' && form.value.old_password && form.value.new_password) {
    void handlePasswordChange()
  } else if (activeTab.value === 'totp' && totpCode.value) {
    if (totpEnabled.value) void handleDisableTOTP()
    else void handleEnableTOTP()
  } else if (activeTab.value === 'passkeys') {
    void passkeyPanel.value?.submit()
  }
}

onUnmounted(() => {
  totpGuard.invalidate()
  totpStatusGuard.invalidate()
  recoveryGuard.invalidate()
  passkeyStatusGuard.invalidate()
  revokeQrUrl()
})
</script>

<template>
  <Modal
    :isOpen="isOpen"
    :title="t('profile.title')"
    size="md"
    :busy="busy"
    :close-on-backdrop="!busy && !isDirty"
    @close="handleClose"
    @shortcut-submit="handleShortcutSubmit"
  >
    <div class="flex gap-1 mb-6 border-b border-[var(--sp-border)] overflow-x-auto" role="tablist">
      <button 
        @click="activeTab = 'username'; error = ''; successMessage = ''"
        type="button"
        role="tab"
        :disabled="passkeyPanel?.busy"
        :aria-selected="activeTab === 'username'"
        class="text-sm font-medium transition-colors whitespace-nowrap px-2.5 pb-2.5 border-b-2 -mb-px"
        :class="activeTab === 'username' ? 'border-[var(--sp-accent)] text-[var(--sp-text)] font-semibold' : 'border-transparent text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
      >{{ t('profile.changeUsername') }}</button>
      <button 
        @click="activeTab = 'password'; error = ''; successMessage = ''"
        type="button"
        role="tab"
        :disabled="passkeyPanel?.busy"
        :aria-selected="activeTab === 'password'"
        class="text-sm font-medium transition-colors whitespace-nowrap px-2.5 pb-2.5 border-b-2 -mb-px"
        :class="activeTab === 'password' ? 'border-[var(--sp-accent)] text-[var(--sp-text)] font-semibold' : 'border-transparent text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
      >{{ t('profile.changePassword') }}</button>
      <button 
        @click="activeTab = 'totp'; error = ''; successMessage = ''"
        type="button"
        role="tab"
        :disabled="passkeyPanel?.busy"
        :aria-selected="activeTab === 'totp'"
        class="text-sm font-medium transition-colors whitespace-nowrap px-2.5 pb-2.5 border-b-2 -mb-px"
        :class="activeTab === 'totp' ? 'border-[var(--sp-accent)] text-[var(--sp-text)] font-semibold' : 'border-transparent text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
      >{{ t('profile.totp') }}</button>
      <button
        type="button"
        role="tab"
        data-testid="profile-passkey-tab"
        aria-controls="profile-passkey-panel"
        :disabled="busy"
        :aria-selected="activeTab === 'passkeys'"
        class="text-sm font-medium transition-colors whitespace-nowrap px-2.5 pb-2.5 border-b-2 -mb-px"
        :class="activeTab === 'passkeys' ? 'border-[var(--sp-accent)] text-[var(--sp-text)] font-semibold' : 'border-transparent text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
        @click="activeTab = 'passkeys'; error = ''; successMessage = ''"
      >{{ t('profile.passkeys.tab') }}</button>
    </div>

    <!-- Messages -->
    <div v-if="error" class="ui-alert-error mb-4">
      {{ error }}
    </div>
    <div v-if="successMessage" class="mb-4 text-xs text-[var(--sp-success-text)] bg-[var(--sp-success-soft)] p-2.5 rounded-[var(--sp-radius)] border border-[var(--sp-success)]/30">
      {{ successMessage }}
    </div>

    <!-- Username Tab -->
    <form v-if="activeTab === 'username'" class="space-y-4" @submit.prevent="handleUsernameChange">
      <div class="space-y-1.5">
        <label class="ui-label" for="profile-new-username">{{ t('profile.newUsername') }}</label>
        <input id="profile-new-username" v-model="usernameForm.new_username" type="text" :placeholder="t('profile.newUsernamePlaceholder')" class="ui-input">
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="profile-username-password">{{ t('profile.currentPassword') }}</label>
        <input id="profile-username-password" v-model="usernameForm.password" type="password" :placeholder="t('profile.currentPasswordPlaceholder')" class="ui-input">
      </div>
      <button
        type="submit"
        :disabled="loading || !usernameForm.new_username || !usernameForm.password"
        class="ui-btn-primary w-full mt-2 !py-2.5 cursor-pointer"
      >
        {{ loading ? t('profile.changing') : t('profile.confirmChangeUsername') }}
      </button>
    </form>

    <!-- Password Tab -->
    <form v-else-if="activeTab === 'password'" class="space-y-4" @submit.prevent="handlePasswordChange">
      <div class="space-y-1.5">
        <label class="ui-label" for="profile-old-password">{{ t('profile.oldPassword') }}</label>
        <input id="profile-old-password" v-model="form.old_password" type="password" class="ui-input">
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="profile-new-password">{{ t('profile.newPassword') }}</label>
        <input id="profile-new-password" v-model="form.new_password" type="password" class="ui-input">
      </div>
      <button
        type="submit"
        :disabled="loading || !form.old_password || !form.new_password"
        class="ui-btn-primary w-full mt-2 !py-2.5 cursor-pointer"
      >
        {{ loading ? t('profile.changing') : t('profile.confirmChangePassword') }}
      </button>
    </form>

    <!-- TOTP Tab -->
    <div v-else-if="activeTab === 'totp'" class="space-y-4">
      <p v-if="totpStatus === 'loading'" role="status">{{ t('common.loading') }}</p>
      <div v-else-if="totpStatus === 'failed'" role="alert" class="ui-alert-error flex items-center justify-between gap-3">
        {{ t('profile.totpStatusFailed') }}
        <button type="button" class="ui-btn-secondary" @click="checkTOTP">{{ t('common.retry') }}</button>
      </div>
      <div v-else-if="totpEnabled" class="space-y-4">
        <div class="flex items-center gap-2 p-3 rounded-[var(--sp-radius)] bg-[var(--sp-success-soft)] border border-[var(--sp-success)]/35">
          <div class="w-2 h-2 rounded-full bg-[var(--sp-success)] shrink-0"></div>
          <p class="text-sm text-[var(--sp-success-text)] font-medium">{{ t('profile.totpEnabled') }}</p>
        </div>

        <div
          v-if="recoveryCodes.length"
          data-testid="recovery-codes-panel"
          class="space-y-2.5 p-3 rounded-[var(--sp-radius)] border border-[var(--sp-warning)]/40 bg-[var(--sp-warning-soft)]"
        >
          <div class="flex items-center justify-between gap-2">
            <p class="text-xs font-semibold text-[var(--sp-warning-text)]">{{ t('profile.recoveryCodesTitle') }}</p>
            <span class="text-[10px] font-mono text-[var(--sp-warning-text)]">{{ recoveryCodes.length }}</span>
          </div>
          <p class="text-[11px] leading-relaxed text-[var(--sp-text-muted)]">{{ t('profile.recoveryCodesHint') }}</p>
          <div class="grid grid-cols-2 gap-1.5">
            <code
              v-for="code in recoveryCodes"
              :key="code"
              class="rounded-[var(--sp-radius-sm)] border border-[var(--sp-border)] bg-[var(--sp-surface)] px-2 py-1.5 text-center text-xs font-mono font-semibold text-[var(--sp-text)] select-all"
            >{{ code }}</code>
          </div>
          <div class="flex flex-wrap gap-1.5 pt-0.5">
            <button
              type="button"
              data-testid="copy-recovery-codes"
              class="ui-btn-secondary !px-2.5 !py-1.5 !text-xs cursor-pointer inline-flex items-center gap-1"
              @click="handleCopyRecoveryCodes"
            >
              <Copy class="w-3 h-3" />
              {{ recoveryCopied ? t('profile.recoveryCodesCopied') : t('profile.copyRecoveryCodes') }}
            </button>
            <button
              type="button"
              data-testid="download-recovery-codes"
              class="ui-btn-secondary !px-2.5 !py-1.5 !text-xs cursor-pointer inline-flex items-center gap-1"
              @click="handleDownloadRecoveryCodes"
            >
              <Download class="w-3 h-3" />
              {{ t('profile.downloadRecoveryCodes') }}
            </button>
            <button
              type="button"
              data-testid="recovery-codes-dismiss"
              class="ui-btn-secondary !px-2.5 !py-1.5 !text-xs cursor-pointer"
              @click="dismissRecoveryCodes"
            >
              {{ t('profile.recoveryCodesSaved') }}
            </button>
          </div>
        </div>

        <div
          data-testid="recovery-codes-status"
          class="space-y-2.5 p-3 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)]"
        >
          <div class="flex items-center justify-between gap-2">
            <p class="text-xs text-[var(--sp-text-muted)]">{{ t('profile.recoveryCodesRemaining') }}</p>
            <span data-testid="recovery-codes-remaining" class="text-xs font-mono font-semibold text-[var(--sp-text)]">{{ recoveryRemaining }}</span>
          </div>
          <button
            v-if="!showRegenerate"
            type="button"
            data-testid="regenerate-recovery-toggle"
            class="ui-btn-secondary w-full !py-2 !text-xs cursor-pointer"
            @click="showRegenerate = true; error = ''"
          >
            {{ t('profile.regenerateRecoveryCodes') }}
          </button>
          <div v-else class="space-y-2">
            <p class="text-[11px] leading-relaxed text-[var(--sp-text-muted)]">{{ t('profile.regenerateRecoveryHint') }}</p>
            <label class="ui-label" for="profile-regenerate-password">{{ t('profile.currentPassword') }}</label>
            <input
              id="profile-regenerate-password"
              v-model="regeneratePassword"
              type="password"
              autocomplete="current-password"
              :placeholder="t('profile.currentPasswordPlaceholder')"
              :disabled="loading"
              class="ui-input"
              @keyup.enter="handleRegenerateRecoveryCodes"
            >
            <div class="flex gap-2">
              <button
                type="button"
                data-testid="regenerate-recovery-confirm"
                :disabled="loading || !regeneratePassword"
                class="ui-btn-primary flex-1 !py-2 !text-xs cursor-pointer"
                @click="handleRegenerateRecoveryCodes"
              >
                {{ loading ? t('common.processing') : t('profile.confirmRegenerateRecovery') }}
              </button>
              <button
                type="button"
                :disabled="loading"
                class="ui-btn-secondary !px-3 !py-2 !text-xs cursor-pointer"
                @click="showRegenerate = false; regeneratePassword = ''"
              >
                {{ t('common.cancel') }}
              </button>
            </div>
          </div>
        </div>

        <p class="text-xs text-[var(--sp-text-muted)]">{{ t('profile.totpDisableHint') }}</p>
        <label class="ui-label" for="profile-totp-code">{{ t('profile.totpCode') }}</label>
        <input id="profile-totp-code" v-model="totpCode" type="text" inputmode="numeric" autocomplete="one-time-code" :placeholder="t('profile.totpCodePlaceholder')" maxlength="6" class="ui-input text-center font-mono tracking-widest">
        <button 
          type="button"
          @click="handleDisableTOTP"
          :disabled="loading || !totpCode"
          class="ui-btn-danger w-full cursor-pointer"
        >
          {{ loading ? t('common.processing') : t('profile.disableTotp') }}
        </button>
      </div>

      <div v-else class="space-y-4">
        <div class="flex items-center gap-2 p-3 rounded-[var(--sp-radius)] bg-[var(--sp-warning-soft)] border border-[var(--sp-warning)]/35">
          <div class="w-2 h-2 rounded-full bg-[var(--sp-warning)] shrink-0"></div>
          <p class="text-sm text-[var(--sp-warning-text)] font-medium">{{ t('profile.totpDisabled') }}</p>
        </div>
        <p class="text-xs text-[var(--sp-text-muted)]">{{ t('profile.totpScanHint') }}</p>
        <div v-if="qrUrl" class="flex justify-center p-4 bg-white mx-auto w-max rounded-[var(--sp-radius)] border border-[var(--sp-border)]">
          <img :src="qrUrl" :alt="t('profile.totpQrAlt')" class="w-36 h-36" />
        </div>
        <div v-else-if="qrLoadFailed" class="flex flex-col items-center gap-2 py-4">
          <p class="text-xs text-[var(--sp-danger-text)]" role="alert">{{ t('profile.qrLoadFailed') }}</p>
          <button type="button" class="ui-btn-secondary !px-3 !py-1.5 !text-xs cursor-pointer" @click="checkTOTP">
            <RefreshCw class="w-3 h-3" /> {{ t('common.retry') }}
          </button>
        </div>
        <p v-else class="text-xs text-[var(--sp-text-muted)] text-center py-4">{{ t('profile.loadingQr') }}</p>
        <div v-if="totpSecret" class="mt-2 p-2 bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] text-center">
          <p class="text-[10px] text-[var(--sp-text-muted)] mb-1">{{ t('profile.manualEntry') }}</p>
          <code class="text-xs font-mono text-[var(--sp-text)] font-semibold select-all break-all">{{ totpSecret }}</code>
        </div>
        <p class="text-xs text-[var(--sp-text-muted)]">{{ t('profile.totpVerifyHint') }}</p>
        <label class="ui-label" for="profile-totp-code-enable">{{ t('profile.totpCode') }}</label>
        <input id="profile-totp-code-enable" v-model="totpCode" type="text" inputmode="numeric" autocomplete="one-time-code" :placeholder="t('profile.totpCodePlaceholder')" maxlength="6" class="ui-input text-center font-mono tracking-widest">
        <button
          data-testid="enable-totp-button"
          @click="handleEnableTOTP"
          :disabled="loading || !totpCode"
          class="ui-btn-primary w-full !py-2.5"
        >
          {{ loading ? t('profile.verifying') : t('profile.enableTotp') }}
        </button>
      </div>
    </div>

    <div v-if="activeTab === 'passkeys' && passkeyState !== 'enabled'" class="space-y-4">
      <p v-if="passkeyState === 'loading'" role="status" class="text-sm text-[var(--sp-text-muted)]">
        {{ t('common.loading') }}
      </p>
      <div
        v-else-if="passkeyState === 'failed'"
        role="alert"
        class="ui-alert-error flex items-center justify-between gap-3"
      >
        {{ t('profile.passkeys.statusFailed') }}
        <button type="button" class="ui-btn-secondary" @click="checkPasskeyStatus">{{ t('common.retry') }}</button>
      </div>
      <div
        v-else-if="passkeyState === 'unsupported'"
        data-testid="passkey-unsupported-notice"
        role="status"
        class="ui-alert-info text-xs leading-relaxed"
      >
        {{ t('profile.passkeys.unsupported') }}
      </div>
      <div
        v-else
        data-testid="passkey-disabled-notice"
        role="status"
        class="ui-alert-info space-y-2 text-xs leading-relaxed"
      >
        <p>{{ t('profile.passkeys.disabledHint') }}</p>
        <ul class="space-y-1 font-mono">
          <li><code>APP_PASSKEY_ENABLED=1</code></li>
          <li><code>APP_PASSKEY_RP_ID=&lt;域名&gt;</code></li>
          <li><code>APP_PASSKEY_ORIGINS=&lt;https://域名&gt;</code></li>
        </ul>
        <p>{{ t('profile.passkeys.disabledRestart') }}</p>
      </div>
    </div>

    <ProfilePasskeys
      v-if="isOpen && passkeyState === 'enabled'"
      v-show="activeTab === 'passkeys'"
      ref="passkeyPanel"
      :active="activeTab === 'passkeys'"
      :totp-enabled="totpEnabled"
      :totp-status="totpStatus"
      :refresh-totp="refreshTOTPStatus"
    />

    <template #footer>
      <div class="flex items-center justify-between w-full">
        <button
          type="button"
          class="ui-btn-danger !px-4 !py-2 cursor-pointer"
          :disabled="busy"
          @click="handleLogout"
        >
          {{ t('profile.logout') }}
        </button>
        <button
          type="button"
          class="ui-btn-secondary !px-4 !py-2 cursor-pointer"
          :disabled="busy"
          @click="handleClose"
        >
          {{ t('profile.close') }}
        </button>
      </div>
    </template>
  </Modal>
</template>
