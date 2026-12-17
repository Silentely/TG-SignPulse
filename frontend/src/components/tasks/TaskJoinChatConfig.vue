<script setup lang="ts">
import { computed, ref, useId } from 'vue'
import { ChevronDown, TriangleAlert } from '@lucide/vue'
import CustomSelect from '../CustomSelect.vue'
import { useI18n } from '../../composables/useI18n'
import { copyToClipboard } from '../../lib/clipboard'
import { activeJoinReply, DEFAULT_JOIN_COMMAND, joinReplyValidation } from '../../lib/task-join-chat-flow'
import { JOIN_CHAT_DAILY_LIMIT, JOIN_CHAT_MAX_INTERVAL_SECONDS, joinChatValidation } from '../../lib/task-form-utils'
import type { JoinReplySource, TaskActionItem } from '../../lib/types'

const props = defineProps<{ action: TaskActionItem; allowAutomatic: boolean }>()
const { t } = useI18n()
const joinChatId = useId()
const joinChatErrors = computed(() => joinChatValidation(props.action))
const reply = computed(() => activeJoinReply(props.action))
const replyErrors = computed(() => reply.value && joinReplyValidation(reply.value))

const sourceOptions = computed<{ label: string; value: JoinReplySource }[]>(() => [
  { label: t('taskForm.joinChatSourceAll'), value: 'linksAndButtons' },
  { label: t('taskForm.joinChatSourceText'), value: 'visibleLinks' },
  { label: t('taskForm.joinChatSourceButton'), value: 'firstButton' },
])
const sourceHints = {
  linksAndButtons: 'taskForm.joinChatSourceAllHint',
  visibleLinks: 'taskForm.joinChatSourceTextHint',
  firstButton: 'taskForm.joinChatSourceButtonHint',
} as const
const steps = ['joinChatStepSend', 'joinChatStepWait', 'joinChatStepExtract', 'joinChatStepJoin'] as const
const copyStatus = ref('')

function setAutomatic(enabled: boolean) {
  props.action.joinReply = {
    command: DEFAULT_JOIN_COMMAND,
    senderId: '',
    source: 'linksAndButtons',
    ...props.action.joinReply,
    enabled,
  }
}

function setSource(value: string | number) {
  const source = sourceOptions.value.find(option => option.value === value)?.value
  if (reply.value && source) reply.value.source = source
}

function updateJoinLimit(key: 'dailyLimit' | 'minIntervalSeconds', event: Event) {
  const input = event.target as HTMLInputElement
  props.action[key] = input.value === '' && !input.validity.badInput ? undefined : input.valueAsNumber
}

async function copyExample() {
  const copied = await copyToClipboard(DEFAULT_JOIN_COMMAND)
  copyStatus.value = t(copied ? 'taskForm.joinChatExampleCopied' : 'taskForm.joinChatExampleCopyFailed')
}
</script>

<template>
  <div class="space-y-3 text-xs">
    <fieldset class="space-y-1.5">
      <legend class="font-medium">{{ t('taskForm.joinChatTarget') }}</legend>
      <div class="flex flex-wrap gap-x-4 gap-y-2">
        <label class="flex items-center gap-1.5 cursor-pointer">
          <input
            type="radio"
            :name="joinChatId"
            :checked="!reply"
            class="accent-[var(--sp-accent)]"
            @change="setAutomatic(false)"
          />
          {{ t('taskForm.joinChatModeManual') }}
        </label>
        <label class="flex items-center gap-1.5 cursor-pointer">
          <input
            type="radio"
            :name="joinChatId"
            :checked="Boolean(reply)"
            :disabled="!allowAutomatic"
            class="accent-[var(--sp-accent)]"
            @change="setAutomatic(true)"
          />
          {{ t('taskForm.joinChatModeAutomatic') }}
        </label>
      </div>
    </fieldset>

    <div v-if="reply" class="space-y-2.5">
      <p class="text-[var(--sp-text-muted)]">{{ t('taskForm.joinChatBotTargetHint') }}</p>
      <div class="grid gap-2 sm:grid-cols-2">
        <label class="flex flex-col gap-1">
          <span>{{ t('taskForm.joinChatCommand') }}</span>
          <input
            v-model="reply.command"
            :aria-label="t('taskForm.joinChatCommand')"
            :placeholder="DEFAULT_JOIN_COMMAND"
            :aria-invalid="replyErrors?.command"
            :aria-describedby="replyErrors?.command ? `${joinChatId}-command-error` : undefined"
            autocomplete="off"
            spellcheck="false"
            class="ui-input !h-9 !text-xs !px-2 w-full"
          />
          <span v-if="replyErrors?.command" :id="`${joinChatId}-command-error`" class="text-[var(--sp-danger-text)]">
            {{ t('taskForm.joinChatCommandRequired') }}
          </span>
        </label>
        <label class="flex flex-col gap-1">
          <span>{{ t('taskForm.joinChatSenderId') }}</span>
          <input
            v-model="reply.senderId"
            :aria-label="t('taskForm.joinChatSenderId')"
            inputmode="numeric"
            autocomplete="off"
            :aria-invalid="replyErrors?.senderId"
            :aria-describedby="`${joinChatId}-sender-hint`"
            class="ui-input !h-9 !text-xs !px-2 w-full"
          />
          <span :id="`${joinChatId}-sender-hint`" :class="replyErrors?.senderId ? 'text-[var(--sp-danger-text)]' : 'text-[var(--sp-text-muted)]'">
            {{ t(replyErrors?.senderId ? 'taskForm.joinChatSenderInvalid' : 'taskForm.joinChatSenderHint') }}
          </span>
        </label>
      </div>
      <div class="space-y-1">
        <label :for="`${joinChatId}-source`">{{ t('taskForm.joinChatSource') }}</label>
        <CustomSelect
          :id="`${joinChatId}-source`"
          :model-value="reply.source"
          :options="sourceOptions"
          :aria-label="t('taskForm.joinChatSource')"
          className="w-full"
          @update:model-value="setSource"
        />
        <p class="text-[var(--sp-text-muted)]">{{ t(sourceHints[reply.source]) }}</p>
      </div>
      <ol class="grid grid-cols-2 gap-1.5 sm:grid-cols-4" :aria-label="t('taskForm.joinChatFlowPreview')">
        <li
          v-for="(step, index) in steps"
          :key="step"
          class="flex items-center gap-1.5 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface)] px-2 py-1.5"
        >
          <span class="font-semibold text-[var(--sp-info-text)]" aria-hidden="true">{{ index + 1 }}</span>
          {{ t(`taskForm.${step}`) }}
        </li>
      </ol>
    </div>

    <div v-else class="space-y-1">
      <label class="flex flex-col gap-1">
        <span>{{ t('taskForm.joinChatTarget') }}</span>
        <input
          v-model="action.value"
          :aria-label="t('taskForm.joinChatTarget')"
          :aria-invalid="joinChatErrors.target"
          :aria-describedby="`${joinChatId}-hint`"
          :placeholder="t('taskForm.joinChatPlaceholder')"
          autocomplete="off"
          spellcheck="false"
          class="ui-input !h-9 !text-xs !px-2 w-full"
        />
      </label>
      <p
        :id="`${joinChatId}-hint`"
        :class="joinChatErrors.target && action.value ? 'text-[var(--sp-danger-text)]' : 'text-[var(--sp-text-muted)]'"
      >
        {{ t(joinChatErrors.target && action.value ? 'taskForm.joinChatTargetInvalid' : 'taskForm.joinChatTargetHint') }}
      </p>
    </div>

    <div class="grid grid-cols-2 gap-2">
      <label class="flex flex-col gap-1">
        <span>{{ t('taskForm.joinChatDailyLimit') }}</span>
        <input
          type="number"
          min="1"
          :max="JOIN_CHAT_DAILY_LIMIT"
          step="1"
          :value="action.dailyLimit ?? ''"
          :placeholder="String(JOIN_CHAT_DAILY_LIMIT)"
          :aria-label="t('taskForm.joinChatDailyLimit')"
          :aria-invalid="joinChatErrors.dailyLimit"
          class="ui-input !h-9 !text-xs !px-2 w-full"
          @input="updateJoinLimit('dailyLimit', $event)"
        />
        <span v-if="joinChatErrors.dailyLimit" class="text-[var(--sp-danger-text)]">
          {{ t('taskForm.joinChatDailyLimitInvalid', { max: JOIN_CHAT_DAILY_LIMIT }) }}
        </span>
      </label>
      <label class="flex flex-col gap-1">
        <span>{{ t('taskForm.joinChatMinInterval') }}</span>
        <input
          type="number"
          min="1"
          :max="JOIN_CHAT_MAX_INTERVAL_SECONDS"
          step="1"
          :value="action.minIntervalSeconds ?? ''"
          placeholder="1"
          :aria-label="t('taskForm.joinChatMinInterval')"
          :aria-invalid="joinChatErrors.interval"
          class="ui-input !h-9 !text-xs !px-2 w-full"
          @input="updateJoinLimit('minIntervalSeconds', $event)"
        />
        <span v-if="joinChatErrors.interval" class="text-[var(--sp-danger-text)]">
          {{ t('taskForm.joinChatMinIntervalInvalid', { max: JOIN_CHAT_MAX_INTERVAL_SECONDS }) }}
        </span>
      </label>
    </div>
    <p class="text-[var(--sp-text-muted)]">{{ t('taskForm.joinChatSafeguardsHint') }}</p>

    <details class="group rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface)]">
      <summary class="flex cursor-pointer list-none flex-wrap items-center gap-2 px-2.5 py-2 font-medium [&::-webkit-details-marker]:hidden">
        <ChevronDown aria-hidden="true" class="h-3.5 w-3.5 shrink-0 -rotate-90 group-open:rotate-0" />
        {{ t('taskForm.joinChatHelp') }}
        <span class="ml-auto flex items-center gap-1 text-[var(--sp-warning-text)]">
          <TriangleAlert aria-hidden="true" class="h-3.5 w-3.5 shrink-0" />
          {{ t('taskForm.joinChatRiskLabel') }}
        </span>
      </summary>
      <div class="space-y-2 border-t border-[var(--sp-border)] px-2.5 py-2.5">
        <p class="rounded-[var(--sp-radius)] bg-[var(--sp-warning-soft)] px-2 py-1.5 leading-relaxed text-[var(--sp-warning-text)]">
          {{ t('taskForm.joinChatRisk') }}
        </p>
        <ol class="list-decimal space-y-1 pl-5 leading-relaxed">
          <li>{{ t('taskForm.joinChatHelpSend') }}</li>
          <li>{{ t('taskForm.joinChatHelpWait') }}</li>
          <li>{{ t('taskForm.joinChatHelpExtract') }}</li>
          <li>{{ t('taskForm.joinChatHelpJoin') }}</li>
        </ol>
        <div class="flex flex-wrap items-center gap-2">
          <span>{{ t('taskForm.joinChatExample') }}</span>
          <code class="rounded bg-[var(--sp-surface-muted)] px-2 py-1">{{ DEFAULT_JOIN_COMMAND }}</code>
          <button type="button" class="ui-btn ui-btn-secondary !px-2 !py-1 !text-xs" @click="copyExample">
            {{ t('taskForm.joinChatCopyExample') }}
          </button>
          <span role="status" class="text-[var(--sp-text-muted)]">{{ copyStatus }}</span>
        </div>
        <a
          href="https://tg.cosr.eu.org/reference/join-chat"
          target="_blank"
          rel="noopener noreferrer"
          class="font-medium text-[var(--sp-info-text)] underline"
        >{{ t('taskForm.joinChatDocs') }}</a>
      </div>
    </details>
  </div>
</template>
