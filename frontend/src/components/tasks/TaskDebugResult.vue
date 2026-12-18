<script setup lang="ts">
import { useI18n } from '../../composables/useI18n'
import type { DebugButton, DebugMessage, DebugResult } from '../../lib/api/debug-sessions'
import type { DebugButtonSource } from '../../lib/types'
import { safeHttpUrl } from '../../lib/version-utils'

defineProps<{ result: DebugResult; canAdd: boolean }>()
const emit = defineEmits<{ 'add-button': [text: string, source: DebugButtonSource] }>()
const { t } = useI18n()

function selectionLabel(reply: DebugMessage, button: DebugButton) {
  const count = reply.buttons?.filter(item => item.text === button.text).length ?? 0
  if (count < 2 || button.index == null) return button.text
  return t('taskDebug.buttonPosition', { text: button.text, position: button.index + 1 })
}

function selectButton(reply: DebugMessage, button: DebugButton) {
  if (!reply.revision || button.index == null) return
  emit('add-button', button.text, {
    messageId: reply.message_id,
    messageRevision: reply.revision,
    buttonIndex: button.index,
  })
}
</script>

<template>
  <section class="space-y-2 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface)] p-3 text-sm" aria-live="polite">
    <h5 class="font-semibold">
      {{ t('taskDebug.stepResult', { step: result.index + 1, status: t(`taskDebug.result.${result.status}`) }) }}
    </h5>
    <p v-if="result.error_code === 'DEBUG_BUTTON_RESELECT_REQUIRED'" class="whitespace-pre-wrap break-words">
      {{ t('taskDebug.buttonReselectRequired') }}
    </p>
    <p v-else-if="result.message" class="whitespace-pre-wrap break-words">{{ result.message }}</p>
    <p v-if="result.manual_disposition" class="text-[var(--sp-text-muted)]">
      {{ t(`taskDebug.disposition.${result.manual_disposition}`) }}
    </p>
    <p v-if="result.retry_after_seconds" class="text-[var(--sp-warning-text)]">
      {{ t('taskDebug.cooldown', { seconds: result.retry_after_seconds }) }}
    </p>
    <div v-if="result.callback_text || result.callback_url" class="space-y-1 break-words">
      <span class="font-medium">{{ t('taskDebug.callback') }}</span>
      <p v-if="result.callback_text" class="whitespace-pre-wrap">{{ result.callback_text }}</p>
      <a
        v-if="safeHttpUrl(result.callback_url)"
        :href="safeHttpUrl(result.callback_url)!"
        target="_blank"
        rel="noopener noreferrer"
        class="break-all text-[var(--sp-link)] underline"
      >{{ result.callback_url }}</a>
      <span v-else-if="result.callback_url" class="break-all">{{ result.callback_url }}</span>
    </div>

    <h6 class="text-xs font-semibold text-[var(--sp-text-muted)]">{{ t('taskDebug.replies') }}</h6>
    <p v-if="!result.replies?.length" class="text-xs text-[var(--sp-text-muted)]">{{ t('taskDebug.noReplies') }}</p>
    <ul v-else class="max-h-72 space-y-2 overflow-y-auto">
      <li v-for="reply in result.replies" :key="reply.message_id" class="min-w-0 rounded-[var(--sp-radius)] bg-[var(--sp-surface-muted)] p-2">
        <p v-if="reply.text" class="whitespace-pre-wrap break-words">{{ reply.text }}</p>
        <ul v-if="reply.buttons?.length" class="mt-1 flex flex-wrap gap-1">
          <li
            v-for="(button, index) in reply.buttons"
            :key="index"
            class="min-w-0 max-w-full rounded-[var(--sp-radius)] border border-[var(--sp-border)] px-2 py-1 text-xs"
          >
            <a
              v-if="safeHttpUrl(button.url)"
              :href="safeHttpUrl(button.url)!"
              target="_blank"
              rel="noopener noreferrer"
              class="break-all text-[var(--sp-link)] underline"
            >{{ button.text || button.url }}<span v-if="button.text" class="block">{{ button.url }}</span></a>
            <span v-else-if="button.url || !canAdd || !button.text.trim() || !reply.revision || button.index == null" class="break-all">
              {{ [button.text, button.url].filter(Boolean).join(' · ') }}
            </span>
            <button
              v-else
              type="button"
              :aria-label="t('taskDebug.addButton', { text: selectionLabel(reply, button) })"
              class="max-w-full break-words text-left text-[var(--sp-link)] underline"
              @click="selectButton(reply, button)"
            >{{ selectionLabel(reply, button) }}</button>
          </li>
        </ul>
        <ul v-if="reply.links?.length" class="mt-1 space-y-0.5 text-xs">
          <li v-for="(link, index) in reply.links" :key="index" class="break-all">
            <a
              v-if="safeHttpUrl(link)"
              :href="safeHttpUrl(link)!"
              target="_blank"
              rel="noopener noreferrer"
              class="text-[var(--sp-link)] underline"
            >{{ link }}</a>
            <span v-else>{{ link }}</span>
          </li>
        </ul>
      </li>
    </ul>
  </section>
</template>
