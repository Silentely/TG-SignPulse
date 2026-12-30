<script setup lang="ts">
import { ref, computed, nextTick, onMounted, onBeforeUnmount, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Globe, Moon, Sun, Eye, EyeOff, Clock, Send, Sparkles, Check, KeyRound } from '@lucide/vue'
import Github from '../components/icons/GithubIcon.vue'
import SignPulseMark from '../components/icons/SignPulseMark.vue'
import PulseAmbientBackdrop from '../components/motion/PulseAmbientBackdrop.vue'
import MotionSplitText from '../components/motion/MotionSplitText.vue'
import MotionActionButton, { type ActionButtonState } from '../components/motion/MotionActionButton.vue'
import { login, loginPasskeyOptions, verifyPasskeyLogin } from '../lib/api'
import { peekPasskeyEnabled, refreshPasskeyStatus } from '../lib/passkey-status'
import { useAuthStore } from '../stores/auth'
import { useI18n } from '../composables/useI18n'
import { useTheme } from '../composables/useTheme'
import { getErrorCode, getLocalizedErrorMessage, type ApiError } from '../lib/types'
import { decodeRequestOptions, getWebAuthnErrorKey, isWebAuthnSupported, serializeAssertionCredential } from '../lib/webauthn'
import { normalizeSecondFactor } from '../lib/second-factor'

const router = useRouter()
const authStore = useAuthStore()
const { locale, toggleLanguage, t, te } = useI18n()
const { isDark, toggleTheme } = useTheme()

const username = ref('')
const password = ref('')
const totpCode = ref('')
const showTotp = ref(false)
const showPassword = ref(false)
const errorMsg = ref('')
const loading = ref(false)
const totpInput = ref<HTMLInputElement | null>(null)
const passkeyEnabled = ref(false)
const passkeyLoading = ref(false)
const passkeyMessage = ref('')
const passkeyError = ref('')
const passkeyAbort = new AbortController()
const submitState = ref<Exclude<ActionButtonState, 'loading'>>('idle')
let submitStateTimer: number | undefined
let disposed = false

const setTransientSubmitState = (next: 'success' | 'error') => {
  if (disposed) return
  submitState.value = next
  if (submitStateTimer !== undefined) window.clearTimeout(submitStateTimer)
  submitStateTimer = window.setTimeout(() => {
    if (!disposed && submitState.value === next) submitState.value = 'idle'
    submitStateTimer = undefined
  }, next === 'success' ? 900 : 650)
}

const usernameInput = ref<HTMLInputElement | null>(null)
const normalizedTotp = computed(() => normalizeSecondFactor(totpCode.value))

const handleTotpInput = () => {
  errorMsg.value = ''
}

const promptTotp = async () => {
  showTotp.value = true
  showPassword.value = false
  // 请求已完成，先解除禁用再聚焦验证码输入框。
  loading.value = false
  await nextTick()
  totpInput.value?.focus()
  totpInput.value?.select()
}

const backToCredentials = async () => {
  if (loading.value) return
  showTotp.value = false
  totpCode.value = ''
  errorMsg.value = ''
  await nextTick()
  usernameInput.value?.focus()
}

onMounted(() => {
  if (authStore.isAuthenticated && !authStore.isTokenExpired()) {
    router.replace('/dashboard').catch(() => {
      window.location.href = '/dashboard'
    })
    return
  }
  if (isWebAuthnSupported()) {
    const cached = peekPasskeyEnabled()
    if (cached !== null) passkeyEnabled.value = cached
    void refreshPasskeyStatus().then(enabled => {
      passkeyEnabled.value = enabled
    }).catch(() => {
      passkeyEnabled.value = false
    })
  }
})

onBeforeUnmount(() => {
  disposed = true
  passkeyAbort.abort()
  if (submitStateTimer !== undefined) {
    window.clearTimeout(submitStateTimer)
    submitStateTimer = undefined
  }
})

watch(
  () => authStore.isAuthenticated,
  (authed) => {
    if (authed && !authStore.isTokenExpired()) {
      router.replace('/dashboard').catch(() => {
        window.location.href = '/dashboard'
      })
    }
  },
)

const mapLoginError = (detail: string): string => {
  const code = detail.trim()
  const key = `login.errors.${code}`
  if (te && te(key)) return t(key)
  if (code.includes('TOTP') || code === 'TOTP_REQUIRED_OR_INVALID') {
    return totpCode.value ? t('login.totpInvalid') : t('login.totpRequired')
  }
  if (code.includes('INVALID_USERNAME') || code.includes('password')) {
    return t('login.errors.INVALID_USERNAME_OR_PASSWORD')
  }
  if (code.includes('RATE_LIMIT')) {
    return t('login.errors.RATE_LIMITED')
  }
  return detail || t('login.failed')
}

const completeLogin = async (token: string) => {
  authStore.setToken(token)
  try {
    await router.replace('/dashboard')
  } catch {
    window.location.href = '/dashboard'
  }
}

const handlePasskeyLogin = async () => {
  if (!passkeyEnabled.value || passkeyLoading.value || loading.value || showTotp.value) return
  passkeyLoading.value = true
  errorMsg.value = ''
  passkeyError.value = ''
  passkeyMessage.value = ''
  const { signal } = passkeyAbort
  try {
    const { ceremony_id, options } = await loginPasskeyOptions(signal)
    if (signal.aborted) return
    const credential = await navigator.credentials.get({
      publicKey: decodeRequestOptions(options),
      signal,
    }) as PublicKeyCredential | null
    if (signal.aborted) return
    if (!credential) {
      passkeyMessage.value = t('passkey.errors.cancelled')
      return
    }
    const result = await verifyPasskeyLogin({
      ceremony_id,
      credential: serializeAssertionCredential(credential),
    }, signal)
    if (!signal.aborted) await completeLogin(result.access_token)
  } catch (e: unknown) {
    if (signal.aborted) return
    const browserError = getWebAuthnErrorKey(e)
    if (browserError === 'passkey.errors.cancelled') {
      passkeyMessage.value = t(browserError)
    } else if ((e as ApiError | undefined)?.status === 429) {
      passkeyError.value = t('passkey.errors.rateLimited')
    } else if (getErrorCode(e) === 'PASSKEY_INVALID') {
      passkeyError.value = t('login.passkey.invalid')
    } else {
      passkeyError.value = t(browserError ?? 'passkey.errors.failed')
    }
  } finally {
    passkeyLoading.value = false
  }
}

const handleLogin = async () => {
  if (loading.value || passkeyLoading.value) return
  if (!username.value.trim() || !password.value) return
  if (showTotp.value && !normalizedTotp.value) return
  try {
    loading.value = true
    submitState.value = 'idle'
    errorMsg.value = ''
    passkeyError.value = ''
    passkeyMessage.value = ''
    const payload: { username: string; password: string; totp_code?: string } = {
      username: username.value.trim(),
      password: password.value,
    }
    if (normalizedTotp.value) {
      payload.totp_code = normalizedTotp.value
    }
    const res = await login(payload)
    if (disposed) return
    if ('requires_totp' in res && res.requires_totp) {
      submitState.value = 'idle'
      await promptTotp()
      return
    }
    if ('access_token' in res && res.access_token) {
      submitState.value = 'success'
      await completeLogin(res.access_token)
      return
    }
    submitState.value = 'idle'
  } catch (e: unknown) {
    if (disposed) return
    const code = getErrorCode(e) || ''
    const detail = getLocalizedErrorMessage(e, t)
    // 兼容旧版后端的挑战错误码；新版缺少验证码走正常响应分支。
    if (code === 'TOTP_INVALID' || code === 'TOTP_REQUIRED_OR_INVALID') {
      errorMsg.value = totpCode.value ? t('login.totpInvalid') : ''
      if (totpCode.value) setTransientSubmitState('error')
      else submitState.value = 'idle'
      await promptTotp()
    } else {
      errorMsg.value = mapLoginError(code || detail)
      setTransientSubmitState('error')
    }
  } finally {
    if (!disposed) loading.value = false
  }
}

const openGithub = () => {
  window.open('https://github.com/Silentely/TG-SignPulse', '_blank', 'noopener,noreferrer')
}
</script>

<template>
  <div class="relative min-h-screen flex flex-col items-center justify-center bg-[var(--sp-bg)] text-[var(--sp-text)] font-sans px-4 py-8 sm:py-10 overflow-x-clip">
    <!-- 低速信号青遥测底图（React Bits 风格，极克制不抢戏） -->
    <PulseAmbientBackdrop intensity="login" />

    <div class="relative w-full max-w-[420px] md:max-w-[840px] ui-card shadow-[var(--sp-shadow-md)] overflow-hidden grid grid-cols-1 md:grid-cols-12">
      <!-- 桌面端左侧：TG-SignPulse 自动签到流水线与节拍微预览（移动端隐藏以保持 390×844 聚焦） -->
      <section
        class="hidden md:flex md:col-span-5 flex-col justify-between p-7 bg-[var(--sp-surface-subtle)] border-r border-[var(--sp-border)] sp-dot-grid relative"
      >
        <div>
          <div class="flex items-center gap-2.5">
            <SignPulseMark size="md" />
            <div class="min-w-0">
              <MotionSplitText text="TG-SignPulse" as="h1" :stagger-ms="18" :max-total-delay-ms="220" class="font-mono font-semibold text-sm tracking-wide text-[var(--sp-text)]" />
              <div class="text-[11px] text-[var(--sp-accent-text)] font-medium mt-0.5 truncate">
                {{ t('login.brandTagline') }}
              </div>
            </div>
          </div>

          <!-- 自动签到动作流微缩卡片 -->
          <div class="mt-6 rounded-[var(--sp-radius-md)] border border-[var(--sp-border)] bg-[var(--sp-surface)]/95 p-3.5 space-y-3">
            <div class="flex items-center justify-between gap-2 pb-2.5 border-b border-[var(--sp-border-subtle)]">
              <span class="text-xs font-semibold text-[var(--sp-text)] truncate">
                {{ t('login.previewTask') }}
              </span>
              <span class="font-mono text-[10px] px-1.5 py-0.5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-accent-soft)] text-[var(--sp-accent-text)] sp-tabular shrink-0">
                08:00–09:30
              </span>
            </div>

            <ol class="space-y-2.5 text-[11px] text-[var(--sp-text-secondary)]">
              <li class="sp-login-step flex items-center gap-2.5" style="animation-delay: 80ms">
                <span class="w-5 h-5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] flex items-center justify-center shrink-0">
                  <Clock class="w-3 h-3 text-[var(--sp-accent-text)]" />
                </span>
                <span class="truncate">{{ t('login.previewStepSchedule') }}</span>
              </li>
              <li class="sp-login-step flex items-center gap-2.5" style="animation-delay: 140ms">
                <span class="w-5 h-5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] flex items-center justify-center shrink-0">
                  <Send class="w-3 h-3 text-[var(--sp-link)]" />
                </span>
                <span class="truncate">{{ t('login.previewStepCommand') }}</span>
              </li>
              <li class="sp-login-step flex items-center gap-2.5" style="animation-delay: 200ms">
                <span class="w-5 h-5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] flex items-center justify-center shrink-0">
                  <Sparkles class="w-3 h-3 text-[var(--sp-success-text)]" />
                </span>
                <span class="truncate">{{ t('login.previewStepVerify') }}</span>
              </li>
            </ol>

            <!-- 近 7 日签到节拍条 -->
            <div class="pt-2.5 border-t border-[var(--sp-border-subtle)]">
              <div class="flex items-center justify-between text-[10px] text-[var(--sp-text-muted)] mb-1.5">
                <span>{{ t('login.previewCalendar') }}</span>
                <span class="font-mono text-[var(--sp-success-text)] sp-tabular">6/7 · {{ t('login.previewDone') }}</span>
              </div>
              <div class="grid grid-cols-7 gap-1">
                <span
                  v-for="day in 6"
                  :key="day"
                  class="h-6 rounded-[var(--sp-radius-sm)] bg-[var(--sp-success-soft)] border border-[var(--sp-success)]/25 text-[var(--sp-success-text)] flex items-center justify-center"
                >
                  <Check class="w-3 h-3" />
                </span>
                <span class="h-6 rounded-[var(--sp-radius-sm)] bg-[var(--sp-accent-soft)] border border-[var(--sp-accent)]/40 flex items-center justify-center">
                  <span class="ui-pulse-dot" />
                </span>
              </div>
            </div>
          </div>
        </div>

        <div class="pt-5 border-t border-[var(--sp-border)] flex items-center justify-between gap-2 text-[11px] text-[var(--sp-text-muted)]">
          <span class="inline-flex items-center gap-1.5 min-w-0 truncate">
            <span class="ui-pulse-dot shrink-0" />
            <span class="truncate">{{ t('login.footerStatus') }}</span>
          </span>
          <span class="font-mono text-[10px] shrink-0">{{ t('login.footerSecurity') }}</span>
        </div>
      </section>

      <!-- 右侧（移动端全宽）：认证表单 -->
      <div class="md:col-span-7 px-6 sm:px-8 py-8 flex flex-col justify-between">
        <div>
          <div class="mb-6 md:mb-7 text-center md:text-left">
            <div class="flex items-center justify-center md:hidden gap-2.5 mb-3">
              <SignPulseMark size="md" />
            </div>
            <h1 class="text-lg font-semibold text-[var(--sp-text)] tracking-tight md:hidden font-mono">
              TG-SignPulse
            </h1>
            <MotionSplitText
              :text="t('login.formTitle')"
              as="h2"
              :stagger-ms="16"
              :max-total-delay-ms="200"
              :blur="false"
              class="hidden md:block text-lg font-semibold text-[var(--sp-text)] tracking-tight"
            />
            <p class="text-xs text-[var(--sp-text-muted)] mt-1.5 leading-relaxed md:hidden">
              {{ t('login.subtitle') }}
            </p>
          </div>

          <form class="space-y-4" @submit.prevent="handleLogin">
            <div v-show="!showTotp">
              <label class="ui-label mb-1.5" for="login-username">{{ t('login.username') }}</label>
              <input
                id="login-username"
                ref="usernameInput"
                :disabled="loading"
                v-model="username"
                type="text"
                required
                autocomplete="username"
                autofocus
                :placeholder="t('login.usernamePlaceholder')"
                class="ui-input"
              >
            </div>
            <div v-show="!showTotp">
              <label class="ui-label mb-1.5" for="login-password">{{ t('login.password') }}</label>
              <div class="relative">
                <input
                  id="login-password"
                  :disabled="loading"
                  v-model="password"
                  :type="showPassword ? 'text' : 'password'"
                  required
                  autocomplete="current-password"
                  :placeholder="t('login.passwordPlaceholder')"
                  class="ui-input pr-10"
                >
                <button
                  type="button"
                  class="absolute right-2 top-1/2 -translate-y-1/2 p-1 text-[var(--sp-text-muted)] hover:text-[var(--sp-text)] rounded-[var(--sp-radius-sm)] transition-colors cursor-pointer"
                  :aria-label="showPassword ? t('login.hidePassword') : t('login.showPassword')"
                  @click="showPassword = !showPassword"
                >
                  <EyeOff v-if="showPassword" class="w-4 h-4" />
                  <Eye v-else class="w-4 h-4" />
                </button>
              </div>
            </div>

            <p v-if="showTotp" id="login-totp-hint" role="status" class="ui-alert-info leading-relaxed">
              {{ t('login.totpRequired') }}
            </p>

            <div v-if="showTotp">
              <label class="ui-label mb-1.5" for="login-totp">{{ t('login.totpCode') }}</label>
              <input
                id="login-totp"
                ref="totpInput"
                v-model="totpCode"
                type="text"
                autocomplete="one-time-code"
                autocapitalize="characters"
                spellcheck="false"
                maxlength="16"
                :disabled="loading"
                aria-describedby="login-totp-hint"
                :aria-invalid="Boolean(errorMsg)"
                required
                aria-required="true"
                :placeholder="t('login.totpPlaceholder')"
                class="ui-input tracking-[0.2em] text-center font-mono text-base sp-tabular"
                @input="handleTotpInput"
              >
            </div>

            <div
              v-if="errorMsg"
              role="alert"
              class="ui-alert-error"
            >
              {{ errorMsg }}
            </div>

            <MotionActionButton
              type="submit"
              variant="primary"
              :state="loading ? 'loading' : submitState"
              :disabled="loading || passkeyLoading || !username.trim() || !password || (showTotp && !normalizedTotp)"
              class="w-full mt-2 py-2.5"
            >
              {{ loading ? t('login.authenticating') : showTotp ? t('login.verifyAndSignIn') : t('login.nextStep') }}
            </MotionActionButton>
            <button
              v-if="showTotp"
              type="button"
              data-testid="login-back"
              :disabled="loading"
              class="ui-btn-secondary w-full cursor-pointer"
              @click="backToCredentials"
            >
              {{ t('login.backToCredentials') }}
            </button>
          </form>

          <div v-if="passkeyEnabled && !showTotp" class="mt-5 pt-5 border-t border-[var(--sp-border-subtle)] space-y-2">
            <button
              type="button"
              data-testid="login-passkey"
              :disabled="loading || passkeyLoading"
              :aria-busy="passkeyLoading"
              :title="t('login.passkey.hint')"
              aria-describedby="login-passkey-hint"
              class="ui-btn-secondary w-full py-2.5 cursor-pointer"
              @click="handlePasskeyLogin"
            >
              <span v-if="passkeyLoading" class="ui-spinner !w-4 !h-4 !border-2" />
              <KeyRound v-else class="w-4 h-4" aria-hidden="true" />
              {{ passkeyLoading ? t('login.passkey.waiting') : t('login.passkey.action') }}
            </button>
            <p id="login-passkey-hint" class="sr-only">
              {{ t('login.passkey.hint') }}
            </p>
            <p v-if="passkeyMessage" role="status" class="ui-alert-info">{{ passkeyMessage }}</p>
            <p v-if="passkeyError" role="alert" class="ui-alert-error">{{ passkeyError }}</p>
          </div>
        </div>

        <div class="flex items-center justify-center md:justify-end mt-7 pt-5 border-t border-[var(--sp-border-subtle)]">
          <div class="inline-flex items-center gap-1 p-0.5 rounded-[var(--sp-radius-md)] border border-[var(--sp-border-subtle)] bg-[var(--sp-surface-subtle)]">
            <button
              type="button"
              class="ui-icon-btn cursor-pointer"
              :title="t('common.github')"
              :aria-label="t('common.github')"
              @click="openGithub"
            >
              <Github class="w-4 h-4" />
            </button>
            <button
              type="button"
              class="ui-icon-btn cursor-pointer"
              :title="locale === 'zh' ? t('language.switchToEn') : t('language.switchToZh')"
              :aria-label="t('common.changeLanguage')"
              @click="toggleLanguage"
            >
              <Globe class="w-4 h-4" />
            </button>
            <button
              type="button"
              class="ui-icon-btn cursor-pointer"
              :title="isDark ? t('common.lightMode') : t('common.darkMode')"
              :aria-label="isDark ? t('common.lightMode') : t('common.darkMode')"
              @click="toggleTheme($event)"
            >
              <Moon v-if="!isDark" class="w-4 h-4" />
              <Sun v-else class="w-4 h-4" />
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.sp-login-step {
  opacity: 0;
  transform: translate3d(0, 6px, 0);
  animation: sp-login-step-in 320ms var(--sp-ease-out) forwards;
}
@keyframes sp-login-step-in {
  to {
    opacity: 1;
    transform: translate3d(0, 0, 0);
  }
}
@media (prefers-reduced-motion: reduce) {
  .sp-login-step {
    opacity: 1;
    transform: none;
    animation: none;
  }
}
</style>
