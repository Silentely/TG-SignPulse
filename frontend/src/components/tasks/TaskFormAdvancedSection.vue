<script lang="ts">
import type { SignTask } from '../../lib/api'

/** 编辑时若已有非默认高级字段，自动展开高级选项 */
export function shouldAutoExpandAdvanced(task?: SignTask): boolean {
  if (!task) return false
  if (task.next_task_on_success) return true
  const retry = task.retry_count
  if (retry != null && retry !== 3) return true
  for (const chat of task.chats || []) {
    if (chat.message_thread_id) return true
    if (chat.sender_filter) return true
  }
  return false
}
</script>

<script setup lang="ts">
/**
 * 任务表单：高级选项折叠区块（失败重试 / 任务链下一跳 / 延迟秒数）。
 */
import { ChevronDown } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'

const showAdvanced = defineModel<boolean>('showAdvanced', { required: true })
const retryCount = defineModel<number>('retryCount', { required: true })
const nextTaskOnSuccess = defineModel<string>('nextTaskOnSuccess', { required: true })
const nextTaskDelaySeconds = defineModel<number | undefined>('nextTaskDelaySeconds')

const { t } = useI18n()
</script>

<template>
  <div class="mt-4 border-t border-[var(--sp-border)] pt-3">
    <button
      type="button"
      class="inline-flex items-center gap-1 text-xs text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
      :aria-expanded="showAdvanced"
      :aria-controls="'task-form-advanced'"
      @click="showAdvanced = !showAdvanced"
    >
      <ChevronDown class="w-3.5 h-3.5 transition-transform" :class="showAdvanced ? 'rotate-180' : ''" />
      {{ t('taskForm.advancedOptions') }}
    </button>

    <div v-if="showAdvanced" id="task-form-advanced" class="mt-3 grid grid-cols-1 md:grid-cols-2 gap-5">
      <div class="space-y-1.5">
        <label class="ui-label-strong" for="task-form-retry">{{ t('taskForm.retryCount') }}</label>
        <input id="task-form-retry" v-model.number="retryCount" type="number" min="0" max="99" class="ui-input" />
        <p class="text-[10px] text-[var(--sp-text-muted)] mt-1 leading-relaxed">{{ t('taskForm.retryCountHint') }}</p>
      </div>

      <div class="space-y-1.5">
        <label class="ui-label-strong" for="task-form-next-task">{{ t('taskForm.nextTaskOnSuccess') }}</label>
        <input
          id="task-form-next-task"
          v-model="nextTaskOnSuccess"
          type="text"
          class="ui-input"
          :placeholder="t('taskForm.nextTaskOnSuccessPlaceholder')"
        />
        <p class="text-[10px] text-[var(--sp-text-muted)] mt-1 leading-relaxed">{{ t('taskForm.nextTaskOnSuccessHint') }}</p>
      </div>

      <div class="space-y-1.5">
        <label class="ui-label-strong" for="task-form-next-task-delay">{{ t('taskForm.nextTaskDelaySeconds') }}</label>
        <input
          id="task-form-next-task-delay"
          v-model.number="nextTaskDelaySeconds"
          type="number"
          min="0"
          max="3600"
          step="1"
          class="ui-input"
          placeholder="2"
        />
        <p class="text-[10px] text-[var(--sp-text-muted)] mt-1 leading-relaxed">{{ t('taskForm.nextTaskDelaySecondsHint') }}</p>
      </div>
    </div>
  </div>
</template>
