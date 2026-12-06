<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { Check, ChevronLeft, ChevronRight, CircleHelp, Minus, X } from '@lucide/vue'
import FlowLogViewer from '../FlowLogViewer.vue'
import CustomSelect from '../CustomSelect.vue'
import { getSignTaskCalendar, getTaskHistoryLogDetail } from '../../lib/api'
import type { ApiSchema, TaskHistoryLogDetail } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { useI18n } from '../../composables/useI18n'

const props = defineProps<{
  taskName: string
  accounts: string[]
  preferredAccount: string
}>()

type Calendar = ApiSchema<'SignTaskCalendar'>
type Day = ApiSchema<'SignTaskCalendarDay'>
type Run = ApiSchema<'SignTaskCalendarRun'>

const { locale, t } = useI18n()
const account = ref(props.accounts.includes(props.preferredAccount) ? props.preferredAccount : props.accounts[0] || '')
const month = ref('')
const calendar = ref<Calendar>()
const loadFailed = ref(false)
const retry = ref(0)
const selectedDay = ref<Day>()
const dayDetails = ref<HTMLElement>()
const selectedRun = ref<Run>()
const detail = ref<TaskHistoryLogDetail>()
const detailFailed = ref(false)

const statuses = {
  confirmed: { icon: Check, tone: 'ui-badge-success' },
  failed: { icon: X, tone: 'ui-badge-error' },
  pending: { icon: CircleHelp, tone: 'ui-badge-warn' },
  no_record: {
    icon: Minus,
    tone: 'bg-[var(--sp-surface-subtle)] text-[var(--sp-text-muted)] border-[var(--sp-border-subtle)]',
  },
} as const

const language = computed(() => locale.value === 'zh' ? 'zh-CN' : 'en-US')
const visibleMonth = computed(() => calendar.value?.month || month.value)
const monthLabel = computed(() => visibleMonth.value && new Intl.DateTimeFormat(language.value, {
  month: 'long', year: 'numeric', timeZone: 'UTC',
}).format(new Date(visibleMonth.value)))
const weekdays = computed(() => {
  const formatter = new Intl.DateTimeFormat(language.value, { weekday: 'short', timeZone: 'UTC' })
  return Array.from({ length: 7 }, (_, i) => formatter.format(Date.UTC(2024, 0, 1 + i)))
})
const leadingDays = computed(() => visibleMonth.value
  ? (new Date(visibleMonth.value).getUTCDay() + 6) % 7
  : 0)

watch(() => props.accounts, (accounts) => {
  if (!accounts.includes(account.value)) {
    account.value = accounts.includes(props.preferredAccount) ? props.preferredAccount : accounts[0] || ''
  }
})

watch([() => props.taskName, account, month, retry], async ([name, selectedAccount, selectedMonth], _, onCleanup) => {
  calendar.value = undefined
  selectedDay.value = undefined
  selectedRun.value = undefined
  loadFailed.value = false
  if (!selectedAccount) return
  let current = true
  onCleanup(() => { current = false })
  try {
    const result = await getSignTaskCalendar(getAuthToken(), name, selectedAccount, selectedMonth || undefined)
    if (current) calendar.value = result
  } catch {
    if (current) loadFailed.value = true
  }
}, { immediate: true })

watch(selectedRun, async (run, _, onCleanup) => {
  detail.value = undefined
  detailFailed.value = false
  if (!run) return
  let current = true
  onCleanup(() => { current = false })
  try {
    const result = await getTaskHistoryLogDetail(getAuthToken(), {
      account_name: account.value,
      task_name: props.taskName,
      created_at: run.time,
    })
    if (current) detail.value = result
  } catch {
    if (current) detailFailed.value = true
  }
})

function moveMonth(offset: number) {
  if (!visibleMonth.value) return
  const next = new Date(visibleMonth.value)
  next.setUTCMonth(next.getUTCMonth() + offset)
  if (next.getUTCFullYear() >= 1 && next.getUTCFullYear() <= 9999) {
    month.value = next.toISOString().slice(0, 10)
  }
}

async function selectDay(day: Day) {
  selectedDay.value = day
  selectedRun.value = undefined
  await nextTick()
  dayDetails.value?.scrollIntoView({ block: 'nearest' })
}
</script>

<template>
  <section class="space-y-3" :aria-label="t('signCalendar.title')">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div v-if="accounts.length" class="flex min-w-0 items-center gap-2 text-xs text-[var(--sp-text-secondary)]">
        <span class="shrink-0 whitespace-nowrap font-medium">{{ t('signCalendar.account') }}</span>
        <CustomSelect
          v-model="account"
          :aria-label="t('signCalendar.account')"
          :options="accounts.map(name => ({ value: name, label: name }))"
          class="w-44 max-w-[12rem]"
        />
      </div>
      <div v-if="visibleMonth" class="ml-auto flex items-center gap-2">
        <button type="button" class="ui-icon-btn" :aria-label="t('signCalendar.previousMonth')" @click="moveMonth(-1)">
          <ChevronLeft class="h-4 w-4" aria-hidden="true" />
        </button>
        <span class="min-w-24 text-center text-sm font-semibold tabular-nums">{{ monthLabel }}</span>
        <button type="button" class="ui-icon-btn" :aria-label="t('signCalendar.nextMonth')" @click="moveMonth(1)">
          <ChevronRight class="h-4 w-4" aria-hidden="true" />
        </button>
      </div>
    </div>

    <p v-if="!account" class="ui-empty-desc py-4">{{ t('signCalendar.noAccount') }}</p>
    <div v-else-if="loadFailed" class="flex flex-wrap items-center gap-3 py-4 text-sm" role="alert">
      <span>{{ t('signCalendar.loadFailed') }}</span>
      <button type="button" class="text-[var(--sp-accent-text)] underline" @click="retry++">{{ t('common.retry') }}</button>
    </div>
    <p v-else-if="!calendar" class="ui-empty-desc py-4" role="status">{{ t('common.loading') }}</p>
    <template v-else>
      <p class="text-xs text-[var(--sp-text-muted)]">
        {{ t('signCalendar.timezone', { timezone: calendar.timezone }) }}
      </p>
      <div class="grid grid-cols-7 gap-1 text-center">
        <span v-for="weekday in weekdays" :key="weekday" class="pb-1 text-xs text-[var(--sp-text-muted)]">{{ weekday }}</span>
        <span v-for="offset in leadingDays" :key="offset" aria-hidden="true" />
        <button
          v-for="day in calendar.days"
          :key="day.date"
          type="button"
          class="ui-badge min-h-9 w-full justify-center gap-1 !rounded-[var(--sp-radius-sm)] !px-0 font-mono tabular-nums hover:brightness-95"
          :class="[statuses[day.status].tone, selectedDay?.date === day.date && 'outline-2 outline-offset-1 outline-[var(--sp-accent)]']"
          :aria-label="`${day.date} · ${t('signCalendar.' + day.status)}`"
          :aria-pressed="selectedDay?.date === day.date"
          @click="selectDay(day)"
        >
          {{ Number(day.date.slice(-2)) }}
          <component :is="statuses[day.status].icon" class="h-3 w-3 shrink-0" aria-hidden="true" />
        </button>
      </div>
      <ul class="flex flex-wrap gap-2" :aria-label="t('signCalendar.legend')">
        <li v-for="(style, status) in statuses" :key="status" class="ui-badge" :class="style.tone">
          <component :is="style.icon" class="h-3 w-3 shrink-0" aria-hidden="true" />
          {{ t('signCalendar.' + status) }}
        </li>
      </ul>

      <section
        v-if="selectedDay"
        ref="dayDetails"
        class="rounded-[var(--sp-radius-md)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] space-y-2 p-3"
        :aria-label="selectedDay.date"
      >
        <div class="flex flex-wrap items-center gap-2 border-b border-[var(--sp-border)] pb-2">
          <h3 class="text-sm font-semibold tabular-nums">{{ selectedDay.date }}</h3>
          <span class="ui-badge" :class="statuses[selectedDay.status].tone">{{ t('signCalendar.' + selectedDay.status) }}</span>
        </div>
        <p v-if="!selectedDay.runs.length" class="ui-empty-desc py-2">{{ t('signCalendar.emptyDay') }}</p>
        <ul v-else class="divide-y divide-[var(--sp-border)]">
          <li v-for="run in selectedDay.runs" :key="run.time" class="py-2">
            <div class="flex flex-wrap items-center gap-2">
              <time :datetime="run.time" class="font-mono text-xs">{{ run.local_time }}</time>
              <span class="ui-badge" :class="statuses[run.status].tone">{{ t('signCalendar.' + run.status) }}</span>
              <button
                type="button"
                class="ml-auto text-xs text-[var(--sp-accent-text)] hover:underline"
                :aria-expanded="selectedRun === run"
                @click="selectedRun = selectedRun === run ? undefined : run"
              >
                {{ t(selectedRun === run ? 'signCalendar.collapseRun' : 'signCalendar.openRun') }}
              </button>
            </div>
            <div v-if="selectedRun === run" class="mt-2">
              <p v-if="detailFailed" class="text-sm" role="alert">{{ t('signCalendar.detailFailed') }}</p>
              <p v-else-if="!detail" class="ui-empty-desc" role="status">{{ t('common.loading') }}</p>
              <FlowLogViewer
                v-else
                :lines="detail.flow_logs.length ? detail.flow_logs : [detail.message].filter(Boolean)"
                :last-target-message="detail.last_target_message || undefined"
                :truncated="detail.flow_truncated"
                compact
              />
            </div>
          </li>
        </ul>
      </section>
      <p v-else-if="calendar.days.every(day => !day.runs.length)" class="ui-empty-desc py-2">
        {{ t('signCalendar.emptyMonth') }}
      </p>
    </template>
  </section>
</template>
