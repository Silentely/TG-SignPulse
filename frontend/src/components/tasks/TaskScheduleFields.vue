<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import CustomSelect from '../CustomSelect.vue'
import { useI18n } from '../../composables/useI18n'
import { previewTaskSchedule } from '../../lib/api'
import { buildScheduleCron, monthDays, parseTaskSchedule, scheduleFields, scheduleFrequencies, weekdays } from '../../lib/task-schedule'
import type { TaskSchedule } from '../../lib/task-schedule'
import { getLocalizedErrorMessage } from '../../lib/types'

const schedule = defineModel<TaskSchedule>({ required: true })
const { t, locale } = useI18n()
const frequency = computed(() => schedule.value.frequency)
const selectionLabel = computed(() => t(frequency.value === 'monthly'
  ? 'taskForm.schedule.monthDays'
  : 'taskForm.schedule.weekDays'))
const trigger = computed(() => {
  const cron = buildScheduleCron(schedule.value)
  return cron === null ? null : scheduleFields('scheduled', cron)
})
const showValidation = ref(false)
const validationError = computed(() => {
  if (!showValidation.value || trigger.value) return ''
  if (frequency.value === 'daily') return t('taskForm.timeRangeInvalid')
  if (frequency.value === 'custom') return t('taskForm.schedule.cronFormat')
  if (!schedule.value.time) return t('taskForm.schedule.timeRequired')
  return t('taskForm.schedule.daysRequired')
})

function validate() {
  showValidation.value = true
  return trigger.value !== null
}
defineExpose({ validate })

function updateSchedule(patch: Partial<TaskSchedule>) {
  schedule.value = { ...schedule.value, ...patch }
}

function setFrequency(value: TaskSchedule['frequency']) {
  if (value === frequency.value) return
  const current = schedule.value
  const time = current.frequency === 'daily'
    ? parseTaskSchedule(current.dailyTime ?? current.time).time
    : current.time
  showValidation.value = false
  updateSchedule({
    frequency: value,
    time,
    days: [],
    expression: current.expression ?? (value === 'custom' && current.frequency !== 'daily'
      ? buildScheduleCron(current) ?? undefined
      : undefined),
  })
}

function toggleDay(day: string, selected: boolean) {
  updateSchedule({ days: selected ? [...schedule.value.days, day] : schedule.value.days.filter(value => value !== day) })
}

const preview = ref<Awaited<ReturnType<typeof previewTaskSchedule>> | null>(null)
const previewError = ref('')
const previewLoading = ref(false)
let pending: AbortController | undefined

function clearPreview() {
  pending?.abort()
  pending = undefined
  preview.value = null
  previewError.value = ''
  previewLoading.value = false
}
watch(schedule, clearPreview)
onUnmounted(clearPreview)

async function loadPreview() {
  if (!validate() || !trigger.value) return
  clearPreview()
  const request = new AbortController()
  pending = request
  previewLoading.value = true
  try {
    const result = await previewTaskSchedule(trigger.value.sign_at, request.signal)
    if (!request.signal.aborted) preview.value = result
  } catch (error) {
    if (!request.signal.aborted) {
      previewError.value = getLocalizedErrorMessage(error, t, t('taskForm.schedule.previewError'))
    }
  } finally {
    if (pending === request) {
      pending = undefined
      previewLoading.value = false
    }
  }
}

const previewTime = computed(() => {
  if (!preview.value?.next_fire_time) return ''
  const { next_fire_time, timezone } = preview.value
  const date = new Date(next_fire_time)
  try {
    return new Intl.DateTimeFormat(locale.value === 'zh' ? 'zh-CN' : 'en-US', {
      timeZone: timezone,
      dateStyle: 'full',
      timeStyle: 'medium',
    }).format(date)
  } catch {
    return next_fire_time
  }
})
</script>

<template>
  <div class="space-y-1.5">
    <label class="ui-label-strong">{{ t('taskForm.schedule.frequency') }}</label>
    <CustomSelect
      :model-value="frequency"
      :aria-label="t('taskForm.schedule.frequency')"
      :options="scheduleFrequencies.map(value => ({ value, label: t('taskForm.schedule.' + value) }))"
      @update:model-value="setFrequency($event as TaskSchedule['frequency'])"
    />
  </div>

  <div class="space-y-3 md:col-span-2">
    <div v-if="frequency === 'daily'" class="space-y-1.5">
      <label class="ui-label-strong" for="task-form-time-range">{{ t('taskForm.timeRange') }}</label>
      <input
        id="task-form-time-range"
        :value="schedule.dailyTime ?? schedule.time"
        :placeholder="t('taskForm.timeRangePlaceholder')"
        :aria-invalid="!!validationError"
        class="ui-input"
        @input="updateSchedule({ dailyTime: ($event.target as HTMLInputElement).value })"
        @blur="validate"
      />
    </div>

    <div v-else-if="frequency === 'custom'" class="space-y-1.5">
      <label class="ui-label-strong" for="task-form-cron">{{ t('taskForm.schedule.cron') }}</label>
      <textarea
        id="task-form-cron"
        :value="schedule.expression"
        rows="2"
        spellcheck="false"
        :aria-invalid="!!validationError"
        aria-describedby="task-form-cron-hint"
        class="ui-input font-mono !h-auto py-2"
        @input="updateSchedule({ expression: ($event.target as HTMLTextAreaElement).value })"
      />
      <p id="task-form-cron-hint" class="text-xs text-[var(--sp-text-secondary)]">{{ t('taskForm.schedule.cronHint') }}</p>
    </div>

    <template v-else>
      <div class="space-y-1.5 md:max-w-xs">
        <label class="ui-label-strong" for="task-form-schedule-time">{{ t('taskForm.schedule.time') }}</label>
        <input
          id="task-form-schedule-time"
          type="time"
          :value="schedule.time"
          class="ui-input"
          @input="updateSchedule({ time: ($event.target as HTMLInputElement).value })"
        />
      </div>
      <fieldset v-if="frequency === 'weekly' || frequency === 'monthly'">
        <legend class="ui-label-strong mb-2">{{ selectionLabel }}</legend>
        <div class="grid grid-cols-4 gap-2 sm:grid-cols-7">
          <label
            v-for="day in frequency === 'weekly' ? weekdays : monthDays"
            :key="day"
            class="flex cursor-pointer items-center gap-1.5 text-sm"
          >
            <input
              type="checkbox"
              class="ui-checkbox"
              :checked="schedule.days.includes(day)"
              @change="toggleDay(day, ($event.target as HTMLInputElement).checked)"
            />
            <span>{{ frequency === 'weekly' ? t('taskForm.schedule.' + day) : day }}</span>
          </label>
        </div>
      </fieldset>
    </template>

    <p v-if="validationError" class="text-xs text-[var(--sp-danger-text)]" role="alert">{{ validationError }}</p>
    <div class="flex flex-wrap items-center gap-x-3 gap-y-2">
      <button type="button" class="ui-btn-secondary !h-9 !px-3 !text-xs" :disabled="previewLoading" @click="loadPreview">
        {{ t('taskForm.schedule.preview') }}
      </button>
      <div class="text-xs text-[var(--sp-text-secondary)]" role="status">
        <span v-if="previewLoading">{{ t('taskForm.schedule.previewLoading') }}</span>
        <span v-else-if="previewError" class="text-[var(--sp-danger-text)]">{{ previewError }}</span>
        <span v-else-if="preview && previewTime">
          {{ t(trigger?.execution_mode === 'range' ? 'taskForm.schedule.nextWindow' : 'taskForm.schedule.nextFire', {
            time: previewTime, timezone: preview.timezone,
          }) }}
        </span>
        <span v-else-if="preview">{{ t('taskForm.schedule.noNextFire', { timezone: preview.timezone }) }}</span>
      </div>
    </div>
  </div>
</template>
