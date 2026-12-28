<script setup lang="ts">
import { computed, inject, ref, watch } from 'vue'
import { useI18n } from '../../composables/useI18n'
import { groupReplyConfigKey, groupReplyConsent, useGroupReplyConfig } from '../../composables/useGroupReplyConfig'
import { getGroupReplyStatus, previewGroupReply } from '../../lib/api/group-reply'
import type { TaskActionItem } from '../../lib/types'

const props = defineProps<{ action: TaskActionItem, account?: string, chatId?: number }>()
const { t, locale } = useI18n()
const { config, loading, refresh } = inject(groupReplyConfigKey, useGroupReplyConfig, true)
const busy = ref(false)
const error = ref('')
const preview = ref<Awaited<ReturnType<typeof previewGroupReply>>>()
const last = ref('')
const statusError = ref(false)
const consent = computed(() => groupReplyConsent(config.value, props.chatId))
const confirmed = computed(() => !!consent.value && Object.entries(consent.value)
  .every(([key, value]) => props.action[key as keyof TaskActionItem] === value))

function setDays(input: HTMLInputElement) {
  props.action.remindAfterDays = input.value === '' ? undefined : input.valueAsNumber
}

function toggle(enabled: boolean) {
  Object.assign(props.action, enabled ? consent.value : {
    confirmedProvider: undefined, confirmedModel: undefined,
    confirmedEndpointFingerprint: undefined, confirmedChatId: undefined,
  })
}

watch([loading, confirmed], ([pending, matches]) => {
  if (!pending && !matches && props.action.confirmedChatId != null) toggle(false)
}, { immediate: true })

watch([() => props.account, () => props.chatId], ([account, chat], [previousAccount]) => {
  if (props.action.confirmedChatId != null &&
      (props.action.confirmedChatId !== chat || previousAccount !== account)) {
    toggle(false)
  }
})

watch([() => props.account, () => props.chatId], async ([account, chat], _, cleanup) => {
  last.value = ''
  statusError.value = false
  if (!account || !chat) return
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
watch([() => props.account, () => props.chatId, () => props.action.replyRequirement, confirmed], () => {
  revision++
  preview.value = undefined
  error.value = ''
  busy.value = false
}, { flush: 'sync' })

async function generate() {
  if (!confirmed.value || !props.account || !props.chatId || busy.value) return
  const id = revision
  busy.value = true
  error.value = ''
  preview.value = undefined
  const action = props.action
  try {
    const result = await previewGroupReply({
      account_name: props.account,
      chat_id: props.chatId,
      reply_requirement: action.replyRequirement,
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
    } else error.value = t('taskForm.groupError')
  } finally {
    if (id === revision) busy.value = false
  }
}
</script>

<template>
  <div class="grid min-w-0 gap-3 text-xs leading-relaxed break-words">
    <p>{{ t('taskForm.groupScope') }}</p>
    <label class="grid gap-1">
      {{ t('taskForm.groupRequirement') }}
      <textarea v-model="action.replyRequirement" maxlength="500" rows="2" class="ui-input !h-auto w-full" :placeholder="t('taskForm.groupExample')" />
    </label>
    <p>{{ t('taskForm.groupLast') }} · {{ sentAt }}</p>
    <label class="flex flex-wrap items-center gap-2">
      {{ t('taskForm.groupReminder') }}
      <input type="number" class="ui-input !w-24" min="1" max="365" :value="action.remindAfterDays"
        @input="setDays($event.target as HTMLInputElement)">
      {{ t('taskForm.groupDays') }}
    </label>
    <p v-if="loading">{{ t('taskForm.groupLoading') }}</p>
    <button v-else-if="!config" type="button" class="ui-btn-secondary" @click="refresh">{{ t('taskForm.groupRetry') }}</button>
    <RouterLink v-else-if="!config.has_config || config.api_key_decrypt_failed" class="underline" :to="{ name: 'settings', query: { section: 'ai' } }">
      {{ t('taskForm.groupSettings') }}
    </RouterLink>
    <label v-else class="flex items-start gap-2 rounded-lg border border-[var(--sp-border)] p-2">
      <input type="checkbox" class="ui-checkbox mt-1 shrink-0" :disabled="!consent" :checked="confirmed" @change="toggle(($event.target as HTMLInputElement).checked)">
      <span class="min-w-0 break-all">{{ t('taskForm.groupConsent', { provider: config.provider, model: config.model, chat: chatId || '—' }) }}</span>
    </label>
    <div class="flex flex-wrap items-center gap-2">
      <button type="button" class="ui-btn-secondary" :disabled="!confirmed || !account || busy" @click="generate">
        {{ t(busy ? 'taskForm.groupLoading' : 'taskForm.groupPreview') }}
      </button>
      <span>{{ t(confirmed && account ? 'taskForm.groupNoSend' : 'taskForm.groupConfirmAgain') }}</span>
    </div>
    <div aria-live="polite" class="min-w-0 whitespace-pre-wrap break-words">
      <p v-if="error" role="alert">{{ error }}</p>
      <template v-if="preview">
        <strong>{{ t('taskForm.groupResult', { count: preview.candidates_count }) }} · {{ t(`taskForm.group_${preview.status}`) }}</strong>
        <p>{{ preview.reason }}</p>
        <blockquote v-if="preview.quote_message_id || preview.quote_text" class="my-2 border-l-2 pl-2">#{{ preview.quote_message_id }} {{ preview.quote_text }}</blockquote>
        <p>{{ preview.reply_text }}</p>
      </template>
    </div>
  </div>
</template>
