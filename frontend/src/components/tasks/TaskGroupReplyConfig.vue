<script setup lang="ts">
import { computed, inject, ref, useId, watch } from 'vue'
import { TriangleAlert } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import { groupReplyConfigKey, groupReplyConsent, resolveEffectiveGroupReplyConfig, useGroupReplyConfig } from '../../composables/useGroupReplyConfig'
import { confirmGroupReply, getGroupReplyStatus, previewGroupReply } from '../../lib/api/group-reply'
import { getLocalizedErrorMessage, type TaskActionItem } from '../../lib/types'

const props = defineProps<{
  action: TaskActionItem
  account?: string
  chatId?: number
  chatName?: string
  threadId?: number
  hasPrecedingMessageAction?: boolean
  multiTargetBlocked?: boolean
}>()

const { t, locale } = useI18n()
const { config, loading, refresh } = inject(groupReplyConfigKey, useGroupReplyConfig, true)
const fieldId = useId()
const busy = ref(false)
const sending = ref(false)
const error = ref('')
const preview = ref<Awaited<ReturnType<typeof previewGroupReply>>>()
const sendResult = ref<Awaited<ReturnType<typeof confirmGroupReply>>>()
const last = ref('')
const statusError = ref(false)
const daysBadInput = ref(false)

const effectiveConfig = computed(() => resolveEffectiveGroupReplyConfig(config.value))
const unavailableMessageKey = computed(() => {
  const eff = effectiveConfig.value
  if (!eff) return 'taskForm.groupConfigLoadFailed'
  if (eff.error_code === 'AI_CONFIG_CORRUPTED') return 'taskForm.groupAiConfigCorrupted'
  if (eff.source === 'reply') {
    if (eff.api_key_decrypt_failed) return 'taskForm.groupReplyAiDecryptFailed'
    return 'taskForm.groupReplyAiInvalid'
  }
  if (eff.api_key_decrypt_failed) return 'taskForm.groupKeyDecryptFailed'
  return 'taskForm.groupAiUnconfigured'
})
const consent = computed(() => groupReplyConsent(config.value, props.chatId))
const confirmed = computed(() => !!consent.value && Object.entries(consent.value)
  .every(([key, value]) => props.action[key as keyof TaskActionItem] === value))
// 首版不支持开启话题的群；配置了话题/主题 ID 时禁用确认与预览。
const unsupportedTopic = computed(() => props.threadId != null && props.threadId !== 0)
const chatDisplayLabel = computed(() => {
  if (!props.chatId) return '—'
  return props.chatName ? `${props.chatName} (${props.chatId})` : String(props.chatId)
})
const requirementLength = computed(() => props.action.replyRequirement?.length ?? 0)
const requirementInvalid = computed(() => requirementLength.value > 500)
const daysInvalid = computed(() => {
  if (daysBadInput.value) return true
  const days = props.action.remindAfterDays
  return days != null && (!Number.isInteger(days) || days < 1 || days > 365)
})
const previewBadgeClass = computed(() => {
  if (preview.value?.status === 'ready') return 'ui-badge-success'
  if (preview.value?.status === 'skipped') return 'ui-badge-warn'
  return 'ui-badge-error'
})
const previewTemperatureLabel = computed(() => {
  if (!preview.value) return ''
  const temp = preview.value.temperature
  return t('taskForm.groupPreviewTemperature', {
    value: temp != null ? String(temp) : t('taskForm.groupPreviewTemperatureDefault'),
  })
})

function setDays(input: HTMLInputElement) {
  daysBadInput.value = input.validity.badInput
  props.action.remindAfterDays = input.value === '' && !input.validity.badInput ? undefined : input.valueAsNumber
}

function toggle(enabled: boolean) {
  Object.assign(props.action, enabled ? consent.value : {
    confirmedProvider: undefined, confirmedModel: undefined,
    confirmedEndpointFingerprint: undefined, confirmedChatId: undefined,
  })
}

watch([loading, confirmed], ([pending, matches]) => {
  // 话题目标暂不支持该动作，保留已保存的确认字段，避免用户移除话题后无法直接复用。
  if (!pending && !matches && props.action.confirmedChatId != null && !unsupportedTopic.value) toggle(false)
}, { immediate: true })

// 确认只对「目标群 + AI 端点」生效，不绑定账号；更换目标群时清除旧确认。
watch(() => props.chatId, (chat) => {
  if (props.action.confirmedChatId != null && props.action.confirmedChatId !== chat) {
    toggle(false)
  }
})

watch([() => props.account, () => props.chatId, () => props.threadId], async ([account, chat], _, cleanup) => {
  last.value = ''
  statusError.value = false
  if (!account || !chat || unsupportedTopic.value) return
  let current = true
  cleanup(() => { current = false })
  try {
    const status = await getGroupReplyStatus(account, chat)
    if (current && status.last_success_at) last.value = status.last_success_at
  } catch {
    if (current) statusError.value = true
  }
}, { immediate: true })

const sentAt = computed(() => {
  if (statusError.value) return t('taskForm.groupError')
  return last.value ? new Date(last.value).toLocaleString(locale.value) : t('taskForm.groupNever')
})
let revision = 0
watch([() => props.account, () => props.chatId, () => props.threadId, () => props.action.replyRequirement, () => props.action.remindAfterDays, () => props.multiTargetBlocked, confirmed], () => {
  revision++
  preview.value = undefined
  sendResult.value = undefined
  error.value = ''
  busy.value = false
  sending.value = false
}, { flush: 'sync' })

async function generate() {
  if (!confirmed.value || !props.account || !props.chatId || busy.value || sending.value || unsupportedTopic.value || daysInvalid.value) return
  const id = revision
  busy.value = true
  error.value = ''
  preview.value = undefined
  sendResult.value = undefined
  const action = props.action
  try {
    const result = await previewGroupReply({
      account_name: props.account,
      chat_id: props.chatId,
      reply_requirement: action.replyRequirement,
      remind_after_days: action.remindAfterDays ?? null,
      confirmed_provider: action.confirmedProvider,
      confirmed_model: action.confirmedModel,
      confirmed_endpoint_fingerprint: action.confirmedEndpointFingerprint,
      confirmed_chat_id: action.confirmedChatId,
    })
    if (id === revision) preview.value = result
  } catch (e) {
    if (id !== revision) return
    if ((e as { status?: number }).status === 400) {
      toggle(false)
      await refresh()
      error.value = t('taskForm.groupConfirmAgain')
    } else {
      error.value = getLocalizedErrorMessage(e, t, t('taskForm.groupError'))
    }
  } finally {
    if (id === revision) busy.value = false
  }
}

async function sendDraft() {
  const draft = preview.value
  const account = props.account
  const chat = props.chatId
  if (draft?.status !== 'ready' || !draft.draft_token || !account || !chat || !confirmed.value || sending.value || unsupportedTopic.value || props.multiTargetBlocked || daysInvalid.value) return

  const id = revision
  const token = draft.draft_token
  sending.value = true
  error.value = ''
  draft.draft_token = undefined
  try {
    const result = await confirmGroupReply({ account_name: account, chat_id: chat, draft_token: token })
    if (id !== revision) return
    sendResult.value = result
    if (result.status === 'sent') {
      try {
        const status = await getGroupReplyStatus(account, chat)
        if (id === revision) {
          last.value = status.last_success_at ?? ''
          statusError.value = false
        }
      } catch {
        if (id === revision) statusError.value = true
      }
    }
  } catch (e) {
    if (id !== revision) return
    const status = (e as { status?: number }).status
    if (status === 400) {
      toggle(false)
      const confirmationRevision = revision
      await refresh()
      if (confirmationRevision === revision) error.value = t('taskForm.groupConfirmAgain')
    } else if (status === 409) {
      error.value = t('taskForm.groupDraftUnavailable')
    } else {
      error.value = getLocalizedErrorMessage(e, t, t('taskForm.groupError'))
    }
  } finally {
    if (id === revision) sending.value = false
  }
}
</script>

<template>
  <div class="grid min-w-0 gap-3 text-xs leading-relaxed break-words">
    <p class="text-[var(--sp-text-muted)]">{{ t('taskForm.groupScope') }}</p>

    <div
      v-if="unsupportedTopic"
      role="alert"
      class="flex items-start gap-2 rounded-[var(--sp-radius)] border border-[var(--sp-warning)]/35 bg-[var(--sp-warning-soft)] px-2.5 py-2 text-[var(--sp-warning-text)]"
    >
      <TriangleAlert class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span>{{ t('taskForm.groupTopicUnavailable') }}</span>
    </div>

    <div
      v-if="multiTargetBlocked"
      role="alert"
      class="flex items-start gap-2 rounded-[var(--sp-radius)] border border-[var(--sp-warning)]/35 bg-[var(--sp-warning-soft)] px-2.5 py-2 text-[var(--sp-warning-text)]"
    >
      <TriangleAlert class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span>{{ t('taskForm.groupSingleTarget') }}</span>
    </div>

    <div
      v-if="hasPrecedingMessageAction && !unsupportedTopic"
      role="status"
      class="flex items-start gap-2 rounded-[var(--sp-radius)] border border-[var(--sp-warning)]/35 bg-[var(--sp-warning-soft)] px-2.5 py-2 text-[var(--sp-warning-text)]"
    >
      <TriangleAlert class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span>{{ t('taskForm.groupOrderWarning') }}</span>
    </div>

    <label class="grid gap-1">
      <span class="flex items-center justify-between gap-2">
        <span class="font-medium text-[var(--sp-text)]">{{ t('taskForm.groupRequirement') }}</span>
        <span
          class="font-mono text-[10px] tabular-nums"
          :class="requirementInvalid ? 'text-[var(--sp-danger-text)]' : 'text-[var(--sp-text-muted)]'"
        >
          {{ requirementLength }} / 500
        </span>
      </span>
      <textarea
        v-model="action.replyRequirement"
        maxlength="500"
        rows="2"
        :disabled="unsupportedTopic"
        :aria-invalid="requirementInvalid"
        class="ui-input !min-h-[3.75rem] !h-auto !py-1.5 !px-2 !text-xs w-full"
        :placeholder="t('taskForm.groupExample')"
      />
    </label>

    <p class="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[11px] text-[var(--sp-text-muted)]">
      <span>{{ t('taskForm.groupLast') }}</span>
      <span aria-hidden="true">·</span>
      <span
        class="font-mono tabular-nums"
        :class="statusError ? 'text-[var(--sp-danger-text)]' : 'text-[var(--sp-text-secondary)]'"
      >
        {{ sentAt }}
      </span>
    </p>

    <div class="grid gap-1">
      <label class="flex flex-wrap items-center gap-2 text-[var(--sp-text-secondary)]">
        <span>{{ t('taskForm.groupReminder') }}</span>
        <input
          type="number"
          min="1"
          max="365"
          step="1"
          :value="action.remindAfterDays ?? ''"
          :disabled="unsupportedTopic"
          :aria-invalid="daysInvalid"
          :aria-describedby="daysInvalid ? `${fieldId}-days-error` : undefined"
          class="ui-input !h-8 !w-20 !px-2 !text-xs font-mono tabular-nums"
          @input="setDays($event.target as HTMLInputElement)"
        />
        <span>{{ t('taskForm.groupDays') }}</span>
      </label>
      <p v-if="daysInvalid" :id="`${fieldId}-days-error`" role="alert" class="text-[11px] text-[var(--sp-danger-text)]">
        {{ t('taskForm.groupDaysInvalid') }}
      </p>
      <p class="text-[11px] text-[var(--sp-text-muted)]">
        {{ t('taskForm.groupReminderHint') }}
      </p>
    </div>

    <template v-if="!unsupportedTopic">
      <div
        v-if="loading"
        class="flex items-center gap-2 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface)] px-2.5 py-2 text-[var(--sp-text-muted)]"
      >
        <span class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
        <span>{{ t('taskForm.groupLoading') }}</span>
      </div>

      <div v-else-if="!config" class="ui-alert-error flex flex-wrap items-center justify-between gap-2" role="alert">
        <span>{{ t('taskForm.groupConfigLoadFailed') }}</span>
        <button type="button" class="ui-btn-secondary !px-2.5 !py-1 !text-xs cursor-pointer shrink-0" @click="refresh">
          {{ t('taskForm.groupRetry') }}
        </button>
      </div>

      <div
        v-else-if="!effectiveConfig?.has_config || effectiveConfig.api_key_decrypt_failed"
        class="space-y-2 rounded-[var(--sp-radius)] border border-[var(--sp-warning)]/35 bg-[var(--sp-warning-soft)] px-2.5 py-2 text-[var(--sp-warning-text)]"
      >
        <div class="flex items-start gap-2">
          <TriangleAlert class="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span>{{ t(unavailableMessageKey) }}</span>
        </div>
        <div class="flex flex-wrap items-center gap-3 pl-5">
          <RouterLink
            class="font-medium text-[var(--sp-accent-text)] hover:underline"
            :to="{ name: 'settings', query: { section: 'ai' } }"
            target="_blank"
            rel="noopener noreferrer"
          >
            {{ t('taskForm.groupSettings') }}
          </RouterLink>
          <button type="button" class="text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)] hover:underline cursor-pointer" @click="refresh">
            {{ t('taskForm.groupRetry') }}
          </button>
        </div>
      </div>

      <template v-else>
        <div class="space-y-1">
          <div class="flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--sp-text-muted)]">
            <span class="ui-badge ui-badge-neutral !text-[10px] !py-0">
              {{ t(effectiveConfig.source === 'reply' ? 'taskForm.groupSourceReply' : 'taskForm.groupSourcePrimary') }}
            </span>
            <span v-if="effectiveConfig.base_url" class="font-mono break-all">
              {{ effectiveConfig.base_url }}
            </span>
          </div>
          <label
            class="flex items-start gap-2 rounded-[var(--sp-radius)] border p-2.5 transition-colors"
            :class="!consent
              ? 'border-[var(--sp-border)] bg-[var(--sp-surface)] opacity-75 cursor-not-allowed'
              : confirmed
                ? 'border-[var(--sp-accent)]/45 bg-[var(--sp-accent-soft)]/50 cursor-pointer'
                : 'border-[var(--sp-border)] bg-[var(--sp-surface)] hover:border-[var(--sp-border-strong)] cursor-pointer'"
          >
            <input
              type="checkbox"
              class="ui-checkbox mt-0.5 shrink-0"
              :disabled="!consent"
              :checked="confirmed"
              @change="toggle(($event.target as HTMLInputElement).checked)"
            />
            <span class="min-w-0 break-words text-[var(--sp-text-secondary)]">
              {{ t('taskForm.groupConsent', { provider: effectiveConfig.provider, model: effectiveConfig.model, chat: chatDisplayLabel }) }}
            </span>
          </label>
          <p v-if="!chatId" class="text-[11px] text-[var(--sp-text-muted)]">
            {{ t('taskForm.groupSelectTargetFirst') }}
          </p>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="ui-btn-secondary !px-3 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
            :disabled="!confirmed || !account || busy || sending || daysInvalid"
            @click="generate"
          >
            <span v-if="busy" class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
            <span>{{ t(busy ? 'taskForm.groupLoading' : 'taskForm.groupPreview') }}</span>
          </button>
          <span class="text-[11px] text-[var(--sp-text-muted)]">
            {{ t(confirmed && account ? 'taskForm.groupNoSend' : 'taskForm.groupConfirmAgain') }}
          </span>
        </div>
      </template>
    </template>

    <div aria-live="polite" class="min-w-0 break-words space-y-2">
      <div v-if="error" role="alert" class="ui-alert-error whitespace-pre-wrap">{{ error }}</div>
      <div
        v-if="preview"
        class="rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface)] p-3 space-y-2"
      >
        <div class="flex flex-wrap items-center gap-2">
          <span class="ui-badge" :class="previewBadgeClass">{{ t(`taskForm.group_${preview.status}`) }}</span>
          <span class="font-mono text-[11px] tabular-nums text-[var(--sp-text-muted)]">
            {{ t('taskForm.groupResult', { count: preview.candidates_count }) }}
          </span>
          <span
            v-if="preview.candidates_count > 0 || preview.temperature != null"
            class="ui-badge ui-badge-neutral !text-[10px] !py-0 font-mono tabular-nums"
          >
            {{ previewTemperatureLabel }}
          </span>
        </div>
        <p
          v-if="preview.reason"
          class="whitespace-pre-wrap"
          :class="preview.status === 'failed' ? 'text-[var(--sp-danger-text)]' : 'text-[var(--sp-text-secondary)]'"
        >
          {{ preview.reason }}
        </p>
        <blockquote
          v-if="preview.quote_message_id || preview.quote_text"
          class="border-l-2 border-[var(--sp-accent)] bg-[var(--sp-surface-subtle)] px-2.5 py-1.5 rounded-r-[var(--sp-radius-sm)] text-[var(--sp-text-secondary)] whitespace-pre-wrap"
        >
          #{{ preview.quote_message_id }} {{ preview.quote_text }}
        </blockquote>
        <div v-if="preview.reply_text" class="space-y-1 border-t border-[var(--sp-border-subtle)] pt-2">
          <span class="text-[10px] font-medium uppercase tracking-wider text-[var(--sp-text-muted)]">
            {{ t('taskForm.groupPreviewReplyLabel') }}
          </span>
          <p class="text-[var(--sp-text)] whitespace-pre-wrap">{{ preview.reply_text }}</p>
        </div>
        <div v-if="preview.draft_token || sending || sendResult" class="flex flex-wrap items-center gap-2">
          <button
            v-if="preview.draft_token || (sending && !sendResult)"
            type="button"
            class="ui-btn-primary !px-3 !py-1.5 !text-xs"
            :disabled="sending || !confirmed || multiTargetBlocked || daysInvalid"
            @click="sendDraft"
          >
            {{ t(sending ? 'taskForm.groupSending' : 'taskForm.groupConfirmSend', { chat: chatDisplayLabel }) }}
          </button>
          <div v-if="sendResult" role="status" class="flex flex-wrap items-center gap-2">
            <span
              class="ui-badge"
              :class="sendResult.status === 'sent' ? 'ui-badge-success' : sendResult.status === 'skipped' ? 'ui-badge-warn' : 'ui-badge-error'"
            >{{ t(`taskForm.group_${sendResult.status}`) }}</span>
            <span v-if="sendResult.reason" class="text-[var(--sp-text-secondary)]">{{ sendResult.reason }}</span>
          </div>
        </div>
        <details
          v-if="preview.candidates?.length"
          class="border-t border-[var(--sp-border-subtle)] pt-2 text-[11px]"
        >
          <summary class="cursor-pointer select-none font-medium text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]">
            {{ t('taskForm.groupPreviewCandidatesSummary', { count: preview.candidates.length }) }}
          </summary>
          <ol class="mt-2 max-h-56 space-y-1.5 overflow-y-auto pr-1">
            <li
              v-for="item in preview.candidates"
              :key="item.index"
              class="rounded-[var(--sp-radius-sm)] border px-2 py-1.5"
              :class="item.message_id === preview.quote_message_id
                ? 'border-[var(--sp-accent)]/45 bg-[var(--sp-accent-soft)]/40'
                : 'border-[var(--sp-border-subtle)] bg-[var(--sp-surface-subtle)]'"
            >
              <div class="flex flex-wrap items-center gap-1.5 font-mono text-[10px] tabular-nums text-[var(--sp-text-muted)]">
                <span>[{{ item.index }}]</span>
                <span>#{{ item.message_id }}</span>
                <span v-if="item.speaker" class="ui-badge ui-badge-neutral !text-[10px] !py-0">{{ item.speaker }}</span>
                <span v-if="item.reply_to_index != null" class="ui-badge ui-badge-neutral !text-[10px] !py-0">
                  {{ t('taskForm.groupPreviewReplyTo', { index: item.reply_to_index }) }}
                </span>
                <span
                  v-if="item.message_id === preview.quote_message_id"
                  class="ui-badge ui-badge-success !text-[10px] !py-0"
                >
                  {{ t('taskForm.groupPreviewCandidateSelected') }}
                </span>
              </div>
              <p class="mt-1 whitespace-pre-wrap break-words text-[var(--sp-text-secondary)]">
                {{ item.text }}
              </p>
            </li>
          </ol>
        </details>
      </div>
    </div>
  </div>
</template>
