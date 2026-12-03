<script setup lang="ts">
/**
 * 任务表单：01 基础信息区块（任务名 / 关联账号 / 调度模式 / 时间范围 / 分类标签）。
 * 底部通过默认插槽承接高级选项折叠区块，保持与主表单一致的卡片边界。
 */
import { ref } from 'vue'
import CustomSelect from '../CustomSelect.vue'
import MultiSelect from '../MultiSelect.vue'
import { useI18n } from '../../composables/useI18n'

const MAX_TASK_TAGS = 20
const MAX_TASK_TAGS_TOTAL_LENGTH = 500

const props = defineProps<{
  accountOptions: { label: string; value: string }[]
  /** 锁定任务名（仅真实「编辑已有任务」时禁用编辑且跳过校验） */
  lockTaskName?: boolean
}>()

const taskName = defineModel<string>('taskName', { required: true })
const selectedAccounts = defineModel<string[]>('selectedAccounts', { required: true })
const allAccountsMode = defineModel<boolean>('allAccountsMode', { required: true })
const scheduleMode = defineModel<'scheduled' | 'listen'>('scheduleMode', { required: true })
const timeRange = defineModel<string>('timeRange', { required: true })
const taskTags = defineModel<string[]>('taskTags', { required: true })
const tagsInput = defineModel<string>('tagsInput', { required: true })

const { t } = useI18n()

const taskNameError = ref('')
const timeRangeError = ref('')
const tagsError = ref('')

const validateTaskName = () => {
  if (props.lockTaskName) {
    taskNameError.value = ''
    return
  }
  const name = taskName.value.trim()
  if (!name) {
    taskNameError.value = ''
    return
  }
  if (name.length > 80 || /[/\\]/.test(name)) {
    taskNameError.value = t('taskForm.taskNameInvalid')
    return
  }
  taskNameError.value = ''
}

/** 定时模式时间范围格式校验：HH:MM 或 HH:MM-HH:MM；监听模式不校验 */
const validateTimeRange = () => {
  if (scheduleMode.value === 'listen') {
    timeRangeError.value = ''
    return
  }
  const v = timeRange.value.trim()
  timeRangeError.value = /^\d{2}:\d{2}(-\d{2}:\d{2})?$/.test(v)
    ? ''
    : t('taskForm.timeRangeInvalid')
}

const syncTagsFromInput = () => {
  tagsError.value = ''
  const parts = tagsInput.value
    .split(/[,，\s]+/)
    .map((s) => s.trim().slice(0, 50))
    .filter(Boolean)
  if (parts.length === 0) return
  const merged = Array.from(new Set([...taskTags.value, ...parts]))
  if (merged.length > MAX_TASK_TAGS) {
    tagsError.value = t('taskForm.tagsTooMany', { n: MAX_TASK_TAGS })
    return
  }
  if (merged.reduce((sum, s) => sum + s.length, 0) > MAX_TASK_TAGS_TOTAL_LENGTH) {
    tagsError.value = t('taskForm.tagsTooLong', { n: MAX_TASK_TAGS_TOTAL_LENGTH })
    return
  }
  taskTags.value = merged
  tagsInput.value = ''
}

const removeTag = (idx: number) => {
  const next = [...taskTags.value]
  next.splice(idx, 1)
  taskTags.value = next
  tagsError.value = ''
}

const handleTagsKeydown = (e: KeyboardEvent) => {
  if (e.key === 'Enter' || e.key === ',') {
    e.preventDefault()
    syncTagsFromInput()
  }
}

const validate = (): boolean => {
  syncTagsFromInput()
  validateTaskName()
  validateTimeRange()
  return !taskNameError.value && !timeRangeError.value && !tagsError.value
}

defineExpose({ syncTagsFromInput, validate })
</script>

<template>
  <div class="ui-form-section">
    <div class="ui-form-step mb-4">
      <span class="ui-form-step-num">01</span>
      <h4 class="ui-form-step-title">{{ t('taskForm.taskName') }} / {{ t('taskForm.linkedAccounts') }}</h4>
    </div>
    <div class="grid grid-cols-1 md:grid-cols-2 gap-5">
      <div class="space-y-1.5">
        <label class="ui-label-strong" for="task-form-name">{{ t('taskForm.taskName') }}</label>
        <input
          id="task-form-name"
          v-model="taskName"
          :placeholder="t('taskForm.taskNamePlaceholder')"
          :disabled="!!props.lockTaskName"
          class="ui-input disabled:opacity-50"
          :class="taskNameError ? '!border-[var(--sp-danger)]' : ''"
          :aria-invalid="!!taskNameError"
          @blur="validateTaskName"
        />
        <p v-if="taskNameError" class="text-[11px] text-[var(--sp-danger-text)]">{{ taskNameError }}</p>
      </div>

      <div class="space-y-1.5">
        <label class="ui-label-strong">{{ t('taskForm.linkedAccounts') }}</label>
        <MultiSelect
          v-model="selectedAccounts"
          :options="accountOptions"
          :placeholder="t('taskForm.linkedAccountsPlaceholder')"
          :aria-label="t('taskForm.linkedAccounts')"
          :allMode="allAccountsMode"
          @update:allMode="allAccountsMode = $event"
        />
      </div>

      <div class="space-y-1.5">
        <label class="ui-label-strong">{{ t('taskForm.scheduleMode') }}</label>
        <CustomSelect
          v-model="scheduleMode"
          :aria-label="t('taskForm.scheduleMode')"
          :options="[
            { label: t('taskForm.scheduled'), value: 'scheduled' },
            { label: t('taskForm.listen'), value: 'listen' },
          ]"
        />
      </div>

      <div class="space-y-1.5">
        <label class="ui-label-strong" for="task-form-time-range">{{ t('taskForm.timeRange') }}</label>
        <input
          id="task-form-time-range"
          v-model="timeRange"
          :disabled="scheduleMode === 'listen'"
          :placeholder="scheduleMode === 'listen' ? t('taskForm.timeRangeListenPlaceholder') : t('taskForm.timeRangePlaceholder')"
          class="ui-input disabled:opacity-50 disabled:bg-[var(--sp-surface-subtle)]"
          :class="timeRangeError ? '!border-[var(--sp-danger)]' : ''"
          :aria-invalid="!!timeRangeError"
          @blur="validateTimeRange"
        />
        <p v-if="timeRangeError" class="text-[10px] text-[var(--sp-danger-text)]" role="alert">{{ timeRangeError }}</p>
      </div>

      <div class="space-y-1.5 md:col-span-2">
        <label class="ui-label-strong" for="task-form-tags">{{ t('taskForm.tags') || '分类标签' }}</label>
        <div class="flex items-center gap-2">
          <input
            id="task-form-tags"
            v-model="tagsInput"
            :placeholder="t('taskForm.tagsPlaceholder') || '输入标签后按回车或逗号添加（如：签到, 抽奖, daily）'"
            class="ui-input !h-9 !text-xs"
            @keydown="handleTagsKeydown"
            @blur="syncTagsFromInput"
          />
          <button
            type="button"
            class="ui-btn-secondary !h-9 !px-3 !text-xs shrink-0 cursor-pointer"
            @click="syncTagsFromInput"
          >
            {{ t('common.add') || '添加' }}
          </button>
        </div>
        <p v-if="tagsError" class="text-[10px] text-[var(--sp-danger-text)]" role="alert">{{ tagsError }}</p>
        <div v-if="taskTags.length > 0" class="flex flex-wrap gap-1.5 pt-1">
          <span
            v-for="(tag, idx) in taskTags"
            :key="tag"
            class="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--sp-radius-sm)] text-xs font-mono bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] border border-[var(--sp-border)]"
          >
            #{{ tag }}
            <button
              type="button"
              class="hover:text-[var(--sp-danger-text)] font-bold ml-0.5 cursor-pointer"
              @click="removeTag(idx)"
            >&times;</button>
          </span>
        </div>
      </div>
    </div>
    <slot />
  </div>
</template>
