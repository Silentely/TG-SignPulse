<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import {
  listPasskeys, registerPasskey, registerPasskeyOptions, renamePasskey, revokePasskey,
  type PasskeyOut, type PasskeyStepUp,
} from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { formatDateTime } from '../../lib/datetime'
import { normalizeSecondFactor } from '../../lib/second-factor'
import { getErrorCode } from '../../lib/types'
import { decodeCreationOptions, getWebAuthnErrorKey, serializeRegistrationCredential } from '../../lib/webauthn'
import { useAuthStore } from '../../stores/auth'

const props = defineProps<{
  active: boolean
  totpEnabled: boolean
  totpStatus: 'loading' | 'ready' | 'failed'
  refreshTotp: () => Promise<unknown>
}>()
const { locale, t } = useI18n()
const toast = useToast()
const authStore = useAuthStore()
const router = useRouter()

type Action = { kind: 'register' } | { kind: 'rename' | 'revoke'; passkey: PasskeyOut }

const action = ref<Action | null>(null)
const name = ref('')
const password = ref('')
const code = ref('')
const actionForm = ref<HTMLFormElement | null>(null)
const busy = ref(false)
const error = ref('')
const rejectedWithTotp = ref<boolean | null>(null)
const success = ref('')
const passkeys = ref<PasskeyOut[] | null>(null)
const listLoading = ref(false)
const listFailed = ref(false)

const needsStepUp = computed(() => !!action.value && action.value.kind !== 'rename')
const stepUpError = computed(() => {
  if (rejectedWithTotp.value === null || props.totpStatus !== 'ready') return ''
  return t(props.totpEnabled && !rejectedWithTotp.value
    ? 'profile.passkeys.totpStatusChanged'
    : 'profile.passkeys.verificationFailed')
})
const normalizedCode = computed(() => normalizeSecondFactor(code.value))
const showCodeError = computed(() => Boolean(code.value.trim()) && !normalizedCode.value)
const canSubmit = computed(() => {
  if (!action.value || busy.value || listLoading.value) return false
  if (action.value.kind === 'rename') return Boolean(name.value.trim())
  return props.totpStatus === 'ready' && Boolean(password.value) &&
    (!props.totpEnabled || Boolean(normalizedCode.value))
})
const isDirty = computed(() => {
  const originalName = action.value?.kind === 'rename' ? action.value.passkey.name : ''
  return Boolean(name.value !== originalName || password.value || code.value)
})

let disposed = false
let registrationAbort: AbortController | undefined
onBeforeUnmount(() => {
  disposed = true
  registrationAbort?.abort()
})

const refresh = async () => {
  const token = getAuthToken()
  if (!token || listLoading.value) return

  listLoading.value = true
  listFailed.value = false
  try {
    const result = await listPasskeys(token)
    if (!disposed) passkeys.value = result
  } catch {
    if (!disposed) listFailed.value = true
  } finally {
    if (!disposed) listLoading.value = false
  }
}

watch(() => props.active, (active) => {
  if (active) void refresh()
}, { immediate: true })

const resetAction = () => {
  action.value = null
  name.value = ''
  password.value = ''
  code.value = ''
  error.value = ''
  rejectedWithTotp.value = null
}

const startAction = async (next: Action) => {
  resetAction()
  action.value = next
  if (next.kind === 'rename') name.value = next.passkey.name
  else void props.refreshTotp()
  success.value = ''
  await nextTick()
  actionForm.value?.querySelector<HTMLElement>('input, button:not(:disabled)')?.focus()
}

const actionErrorKey = (cause: unknown): string => {
  const reason = getErrorCode(cause)
  if (reason === 'PASSKEY_LIMIT_REACHED') return 'profile.passkeys.limitReached'
  if (reason === 'PASSKEY_NAME_INVALID') return 'profile.passkeys.invalidName'
  if (typeof cause === 'object' && cause && 'status' in cause && cause.status === 429) {
    return 'passkey.errors.rateLimited'
  }
  return getWebAuthnErrorKey(cause) ?? 'passkey.errors.failed'
}

const submit = async () => {
  const current = action.value
  const token = getAuthToken()
  if (!current || !canSubmit.value || !token) return
  const desiredName = name.value.trim()
  if ([...desiredName].length > 100 || /[\p{C}\p{Z}]/u.test(desiredName.replaceAll(' ', ''))) {
    error.value = t('profile.passkeys.invalidName')
    return
  }

  busy.value = true
  error.value = ''
  rejectedWithTotp.value = null
  success.value = ''
  const requiresTotp = props.totpEnabled
  const stepUp: PasskeyStepUp = {
    password: password.value,
    ...(requiresTotp ? { totp_code: normalizedCode.value } : {}),
  }
  let verifyingIdentity = needsStepUp.value

  try {
    if (current.kind === 'revoke') {
      await revokePasskey(current.passkey.id, stepUp, token)
      if (getAuthToken() === token) {
        toast.success(t('profile.passkeys.revoked'))
        authStore.clearToken()
        try {
          await router.push('/login')
        } catch {
          window.location.assign('/login')
        }
      }
      if (!disposed) resetAction()
      return
    }

    let message: string
    if (current.kind === 'register') {
      const { ceremony_id, options } = await registerPasskeyOptions(stepUp, token)
      if (disposed || getAuthToken() !== token) return
      verifyingIdentity = false
      password.value = ''
      code.value = ''

      registrationAbort = new AbortController()
      const credential = await navigator.credentials.create({
        publicKey: decodeCreationOptions(options),
        signal: registrationAbort.signal,
      }) as PublicKeyCredential | null
      if (disposed || getAuthToken() !== token) return
      if (!credential) {
        success.value = t('passkey.errors.cancelled')
        return
      }
      const created = await registerPasskey({
        ceremony_id,
        credential: serializeRegistrationCredential(credential),
        ...(desiredName ? { name: desiredName } : {}),
      }, token)
      if (disposed) return
      passkeys.value = [...(passkeys.value ?? []), created]
      message = t('profile.passkeys.added')
    } else {
      const updated = await renamePasskey(current.passkey.id, desiredName, token)
      if (disposed) return
      passkeys.value = passkeys.value?.map((item) => item.id === updated.id ? updated : item) ?? [updated]
      message = t('profile.passkeys.renamed')
    }
    resetAction()
    success.value = message
    toast.success(message)
    await refresh()
  } catch (cause: unknown) {
    if (disposed) return
    if (verifyingIdentity && getErrorCode(cause) === 'PASSKEY_INVALID') {
      password.value = ''
      code.value = ''
      rejectedWithTotp.value = requiresTotp
      await props.refreshTotp()
      return
    }
    const key = actionErrorKey(cause)
    if (key === 'passkey.errors.cancelled') success.value = t(key)
    else error.value = t(key)
  } finally {
    registrationAbort = undefined
    if (!disposed) {
      password.value = ''
      code.value = ''
      busy.value = false
    }
  }
}

const dateLocale = computed(() => locale.value === 'en' ? 'en-US' : 'zh-CN')
// Passkey timestamps stored as naive UTC need an explicit zone in browsers.
const asUtcDateTime = (value: string) => /(?:Z|[+-]\d{2}:\d{2})$/i.test(value) ? value : value + 'Z'

defineExpose({ busy, isDirty, submit })
</script>

<template>
  <section id="profile-passkey-panel" role="tabpanel" :aria-label="t('profile.passkeys.tab')" class="space-y-4">
    <div v-if="error || stepUpError" role="alert" class="ui-alert-error">{{ error || stepUpError }}</div>
    <div v-if="success" role="status" class="rounded-[var(--sp-radius)] border border-[var(--sp-border)] p-2.5 text-sm text-[var(--sp-text)]">
      {{ success }}
    </div>

    <div v-if="listFailed" role="alert" class="ui-alert-error flex items-center justify-between gap-3">
      {{ t('profile.passkeys.listFailed') }}
      <button type="button" class="ui-btn-secondary" :disabled="busy" @click="refresh">{{ t('common.retry') }}</button>
    </div>
    <p v-if="listLoading && passkeys === null" role="status" class="text-sm text-[var(--sp-text-muted)]">
      {{ t('common.loading') }}
    </p>
    <p v-if="passkeys?.length === 0" class="text-sm text-[var(--sp-text-muted)]">
      {{ t('profile.passkeys.empty') }}
    </p>
    <ul v-if="passkeys?.length" data-testid="passkey-list" class="space-y-2">
      <li
        v-for="passkey in passkeys"
        :key="passkey.id"
        class="space-y-2 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] p-3"
      >
        <p class="break-words text-sm font-medium text-[var(--sp-text)]">{{ passkey.name }}</p>
        <dl class="grid grid-cols-[auto_1fr] gap-x-2 gap-y-1 text-xs text-[var(--sp-text-muted)]">
          <dt>{{ t('profile.passkeys.createdAt') }}</dt>
          <dd>
            <time :datetime="asUtcDateTime(passkey.created_at)">
              {{ formatDateTime(asUtcDateTime(passkey.created_at), dateLocale) }}
            </time>
          </dd>
          <dt>{{ t('profile.passkeys.lastUsedAt') }}</dt>
          <dd>
            <time v-if="passkey.last_used_at" :datetime="asUtcDateTime(passkey.last_used_at)">
              {{ formatDateTime(asUtcDateTime(passkey.last_used_at), dateLocale) }}
            </time>
            <span v-else>{{ t('profile.passkeys.neverUsed') }}</span>
          </dd>
          <dt>{{ t('profile.passkeys.backupStatus') }}</dt>
          <dd v-if="passkey.backup_state">{{ t('profile.passkeys.backedUp') }}</dd>
          <dd v-else-if="passkey.backup_eligible">{{ t('profile.passkeys.backupEligible') }}</dd>
          <dd v-else>{{ t('profile.passkeys.syncUnavailable') }}</dd>
        </dl>
        <div class="flex flex-wrap gap-2">
          <button
            type="button"
            data-testid="rename-passkey"
            class="ui-btn-secondary !px-2.5 !py-1.5 !text-xs"
            :disabled="busy || listLoading || !!action"
            @click="startAction({ kind: 'rename', passkey })"
          >{{ t('profile.passkeys.rename') }}</button>
          <button
            type="button"
            data-testid="revoke-passkey"
            class="ui-btn-danger !px-2.5 !py-1.5 !text-xs"
            :disabled="busy || listLoading || !!action"
            @click="startAction({ kind: 'revoke', passkey })"
          >{{ t('profile.passkeys.revoke') }}</button>
        </div>
      </li>
    </ul>

    <button
      v-if="!action"
      type="button"
      data-testid="add-passkey"
      class="ui-btn-primary w-full !py-2.5"
      :disabled="busy || listLoading"
      @click="startAction({ kind: 'register' })"
    >{{ t('profile.passkeys.add') }}</button>

    <form
      v-else
      ref="actionForm"
      class="space-y-3 rounded-[var(--sp-radius)] border border-[var(--sp-border)] p-3"
      @submit.prevent="submit"
    >
      <p v-if="action.kind === 'revoke'" class="text-sm text-[var(--sp-text)]">
        {{ t('profile.passkeys.revokeConfirm', { name: action.passkey.name }) }}
      </p>
      <div v-else class="space-y-1.5">
        <label v-if="action.kind === 'register'" for="profile-passkey-name" class="ui-label">
          {{ t('profile.passkeys.optionalName') }}
        </label>
        <label v-else for="profile-passkey-name" class="ui-label">{{ t('profile.passkeys.name') }}</label>
        <input id="profile-passkey-name" v-model="name" type="text" class="ui-input" :disabled="busy">
      </div>

      <template v-if="needsStepUp">
        <p v-if="totpStatus === 'loading'" role="status" class="text-sm text-[var(--sp-text-muted)]">
          {{ t('common.loading') }}
        </p>
        <div v-else-if="totpStatus === 'failed'" role="alert" class="ui-alert-error flex items-center justify-between gap-3">
          {{ t('profile.totpStatusFailed') }}
          <button type="button" class="ui-btn-secondary" @click="refreshTotp()">{{ t('common.retry') }}</button>
        </div>
        <template v-else>
          <div class="space-y-1.5">
            <label for="profile-passkey-password" class="ui-label">{{ t('profile.currentPassword') }}</label>
            <input
              id="profile-passkey-password"
              v-model="password"
              type="password"
              class="ui-input"
              autocomplete="current-password"
              :disabled="busy"
              required
            >
          </div>
          <div v-if="totpEnabled" class="space-y-1.5">
            <label for="profile-passkey-code" class="ui-label">{{ t('profile.passkeys.verificationCode') }}</label>
            <input
              id="profile-passkey-code"
              v-model="code"
              type="text"
              class="ui-input"
              autocomplete="one-time-code"
              autocapitalize="characters"
              spellcheck="false"
              :aria-describedby="showCodeError ? 'profile-passkey-code-hint profile-passkey-code-error' : 'profile-passkey-code-hint'"
              :aria-invalid="showCodeError"
              :disabled="busy"
              :placeholder="t('login.totpPlaceholder')"
              required
            >
            <p id="profile-passkey-code-hint" class="text-xs text-[var(--sp-text-muted)]">
              {{ t('profile.passkeys.verificationHint') }}
            </p>
            <p v-if="showCodeError" id="profile-passkey-code-error" class="text-xs text-[var(--sp-danger-text)]">
              {{ t('login.totpInvalid') }}
            </p>
          </div>
        </template>
      </template>

      <div class="flex gap-2">
        <button
          type="submit"
          data-testid="submit-passkey-action"
          class="flex-1"
          :class="action.kind === 'revoke' ? 'ui-btn-danger' : 'ui-btn-primary'"
          :disabled="!canSubmit"
        >
          <template v-if="busy">{{ t('common.processing') }}</template>
          <template v-else-if="action.kind === 'revoke'">{{ t('profile.passkeys.confirmRevoke') }}</template>
          <template v-else-if="action.kind === 'rename'">{{ t('common.save') }}</template>
          <template v-else>{{ t('profile.passkeys.add') }}</template>
        </button>
        <button type="button" class="ui-btn-secondary" :disabled="busy" @click="resetAction">
          {{ t('common.cancel') }}
        </button>
      </div>
    </form>
  </section>
</template>
