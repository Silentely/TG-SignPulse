<script setup lang="ts">
/**
 * 动作步骤子表单：等待机器人回复确认（成功/失败匹配规则、超时与重试策略）。
 */
import type { TaskActionItem } from '../../lib/types'
import { useI18n } from '../../composables/useI18n'
import {
  DEFAULT_REPLY_SUCCESS_PATTERNS,
  DEFAULT_REPLY_FAILURE_PATTERNS,
  DEFAULT_REPLY_RETRY_KEYWORDS,
} from '../../lib/task-form-utils'

const props = defineProps<{
  action: TaskActionItem
}>()

const { t } = useI18n()

const getPatternsText = (patterns?: string[]) => (Array.isArray(patterns) ? patterns.join('\n') : '')

const setSuccessPatterns = (val: string) => {
  props.action.reply_success_patterns = val.split('\n')
}

const cleanSuccessPatterns = () => {
  if (props.action.reply_success_patterns) {
    props.action.reply_success_patterns = props.action.reply_success_patterns.map((s) => s.trim()).filter(Boolean)
  }
}

const setFailurePatterns = (val: string) => {
  props.action.reply_failure_patterns = val.split('\n')
}

const cleanFailurePatterns = () => {
  if (props.action.reply_failure_patterns) {
    props.action.reply_failure_patterns = props.action.reply_failure_patterns.map((s) => s.trim()).filter(Boolean)
  }
}

const setRetryKeywords = (val: string) => {
  props.action.reply_retry_keywords = val.split('\n')
}

const cleanRetryKeywords = () => {
  if (props.action.reply_retry_keywords) {
    props.action.reply_retry_keywords = props.action.reply_retry_keywords.map((s) => s.trim()).filter(Boolean)
  }
}

const hasValidPatterns = (arr?: string[]) => Array.isArray(arr) && arr.some((s) => s.trim().length > 0)

function setReplyTimeout(event: Event) {
  const input = event.target as HTMLInputElement
  if (!input.validity.valid) {
    input.value = props.action.reply_timeout_seconds?.toString() ?? ''
    return
  }
  props.action.reply_timeout_seconds = input.value === '' ? undefined : input.valueAsNumber
}

const onToggleWaitForReply = (checked: boolean) => {
  props.action.wait_for_reply = checked
  if (checked) {
    if (!hasValidPatterns(props.action.reply_success_patterns)) {
      props.action.reply_success_patterns = [...DEFAULT_REPLY_SUCCESS_PATTERNS]
    }
    if (!hasValidPatterns(props.action.reply_failure_patterns)) {
      props.action.reply_failure_patterns = [...DEFAULT_REPLY_FAILURE_PATTERNS]
    }
    if (!hasValidPatterns(props.action.reply_retry_keywords)) {
      props.action.reply_retry_keywords = [...DEFAULT_REPLY_RETRY_KEYWORDS]
    }
    if (props.action.reply_retry_interval === undefined) {
      props.action.reply_retry_interval = 10
    }
    if (props.action.reply_retry_max_attempts === undefined) {
      props.action.reply_retry_max_attempts = 3
    }
  }
}
</script>

<template>
  <div class="pt-2 border-t border-[var(--sp-border)] flex flex-col gap-2.5">
    <label class="flex items-start gap-2 cursor-pointer">
      <input
        type="checkbox"
        :checked="Boolean(action.wait_for_reply)"
        class="ui-checkbox h-3.5 w-3.5 mt-0.5"
        @change="onToggleWaitForReply(($event.target as HTMLInputElement).checked)"
      />
      <div class="flex flex-col">
        <span class="font-medium text-[var(--sp-text)]">
          {{ t('taskForm.waitForReply') }}
        </span>
        <span class="text-[11px] text-[var(--sp-text-muted)] leading-snug">
          {{ t('taskForm.waitForReplyDesc') }}
        </span>
      </div>
    </label>

    <!-- 展开回复确认规则设置 -->
    <div
      v-if="action.wait_for_reply"
      class="ml-5 p-2.5 rounded bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] flex flex-col gap-2.5"
    >
      <div class="flex flex-col gap-1">
        <span class="font-medium text-[var(--sp-text)]">
          {{ t('taskForm.replySuccessPatterns') }}
        </span>
        <textarea
          :value="getPatternsText(action.reply_success_patterns)"
          :placeholder="t('taskForm.replySuccessPatternsPlaceholder')"
          rows="2"
          class="ui-input !h-auto !py-1 !text-xs !px-2 w-full font-mono"
          @input="setSuccessPatterns(($event.target as HTMLTextAreaElement).value)"
          @blur="cleanSuccessPatterns"
        />
      </div>

      <div class="flex flex-col gap-1">
        <span class="font-medium text-[var(--sp-text)]">
          {{ t('taskForm.replyFailurePatterns') }}
        </span>
        <textarea
          :value="getPatternsText(action.reply_failure_patterns)"
          :placeholder="t('taskForm.replyFailurePatternsPlaceholder')"
          rows="3"
          class="ui-input !h-auto !py-1 !text-xs !px-2 w-full font-mono"
          @input="setFailurePatterns(($event.target as HTMLTextAreaElement).value)"
          @blur="cleanFailurePatterns"
        />
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
        <label class="flex flex-col gap-1">
          <span class="font-medium text-[var(--sp-text)]">
            {{ t('taskForm.replyTimeout') }}
          </span>
          <input
            :value="action.reply_timeout_seconds ?? ''"
            type="number"
            min="30"
            max="3600"
            step="any"
            :placeholder="t('taskForm.replyTimeoutPlaceholder')"
            class="ui-input !h-7 !text-xs !px-2 w-full"
            @change="setReplyTimeout"
          />
        </label>
        <div class="flex flex-col gap-1">
          <span class="font-medium text-[var(--sp-text)]">
            {{ t('taskForm.replyRetryInterval') }}
          </span>
          <input
            v-model.number="action.reply_retry_interval"
            type="number"
            min="1"
            max="300"
            :placeholder="t('taskForm.replyRetryIntervalPlaceholder')"
            class="ui-input !h-7 !text-xs !px-2 w-full"
          />
        </div>
        <div class="flex flex-col gap-1">
          <span class="font-medium text-[var(--sp-text)]">
            {{ t('taskForm.replyRetryMaxAttempts') }}
          </span>
          <input
            v-model.number="action.reply_retry_max_attempts"
            type="number"
            min="0"
            max="10"
            :placeholder="t('taskForm.replyRetryMaxAttemptsPlaceholder')"
            class="ui-input !h-7 !text-xs !px-2 w-full"
          />
        </div>
      </div>

      <div class="flex flex-col gap-1">
        <span class="font-medium text-[var(--sp-text)]">
          {{ t('taskForm.replyRetryKeywords') }}
        </span>
        <textarea
          :value="getPatternsText(action.reply_retry_keywords)"
          :placeholder="t('taskForm.replyRetryKeywordsPlaceholder')"
          rows="2"
          class="ui-input !h-auto !py-1 !text-xs !px-2 w-full font-mono"
          @input="setRetryKeywords(($event.target as HTMLTextAreaElement).value)"
          @blur="cleanRetryKeywords"
        />
      </div>
    </div>
  </div>
</template>
