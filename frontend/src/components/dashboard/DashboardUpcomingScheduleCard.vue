<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { Clock } from '@lucide/vue'
import type { ScheduledJob, ScheduledJobsVisibilityState } from '../../lib/api'
import { formatShortDateTime } from '../../lib/datetime'
import { useI18n } from '../../composables/useI18n'

const props = defineProps<{
  upcomingJobs: ScheduledJob[]
  scheduleMeta?: {
    role?: string
    authoritative: boolean
    visibilityState: ScheduledJobsVisibilityState
  }
}>()

const { t } = useI18n()
const router = useRouter()

const visibilityState = computed<ScheduledJobsVisibilityState>(
  () => props.scheduleMeta?.visibilityState ?? 'authoritative',
)

const roleBadge = computed(() => {
  const role = props.scheduleMeta?.role
  if (role === 'replica') {
    return { label: t('dashboard.schedulerRoleReplica'), cls: 'ui-badge-warn' }
  }
  if (role === 'primary') {
    return { label: t('dashboard.schedulerRolePrimary'), cls: 'ui-badge-neutral' }
  }
  return null
})

const emptyMessage = computed(() => {
  if (visibilityState.value === 'replica_unavailable') {
    return t('dashboard.upcomingReplicaUnavailable')
  }
  if (visibilityState.value === 'uninitialized') {
    return t('dashboard.upcomingSchedulerUninitialized')
  }
  return t('dashboard.noUpcoming')
})

const formatJobTime = (iso?: string | null) => formatShortDateTime(iso, true)

const formatJobScheduleDisplay = (job: ScheduledJob) => {
  const formatted = formatShortDateTime(job.next_run_time, true)
  if (job.execution_mode === 'range' && job.range_start && job.range_end) {
    const parts = formatted.split(' ')
    const datePart = parts[0] || ''
    return datePart ? `${datePart} ${job.range_start}~${job.range_end}` : `${job.range_start}~${job.range_end}`
  }
  return formatted
}

const jobKindLabel = (kind: string) => {
  if (kind === 'sign') return t('dashboard.jobKindSign')
  if (kind === 'system') return t('dashboard.jobKindSystem')
  if (kind === 'legacy_db') return t('dashboard.jobKindLegacy')
  return kind
}
</script>

<template>
  <!-- 即将执行签到 -->
  <div class="ui-card p-5">
    <div class="ui-section-label mb-4 flex items-center justify-between gap-2">
      <span class="inline-flex items-center gap-2">
        <span>{{ t('dashboard.upcomingRuns') }}</span>
        <span
          v-if="roleBadge"
          class="ui-badge !text-[10px] normal-case tracking-normal"
          :class="roleBadge.cls"
        >
          {{ roleBadge.label }}
        </span>
      </span>
      <button
        type="button"
        class="text-[11px] font-medium text-[var(--sp-info-text)] hover:underline cursor-pointer normal-case tracking-normal"
        @click="router.push({ name: 'tasks' })"
      >
        {{ t('dashboard.viewTasks') }}
      </button>
    </div>
    <div v-if="upcomingJobs.length === 0" class="ui-empty !py-8">
      <p class="ui-empty-desc">{{ emptyMessage }}</p>
    </div>
    <div v-else class="space-y-1">
      <div
        v-for="job in upcomingJobs.slice(0, 4)"
        :key="job.id"
        role="button"
        tabindex="0"
        class="ui-list-row flex items-center gap-2.5 text-xs px-2.5 py-2 rounded-[var(--sp-radius-sm)] cursor-pointer"
        :title="job.execution_mode === 'range' && job.range_start && job.range_end
          ? `${t('dashboard.modeRangeHint', { start: job.range_start, end: job.range_end })} · ${job.id}`
          : `${t('dashboard.nextRun')}: ${formatJobTime(job.next_run_time)} · ${jobKindLabel(job.kind)} · ${job.id}`"
        @click="router.push({ name: 'tasks' })"
        @keydown.enter="router.push({ name: 'tasks' })"
        @keydown.space.prevent="router.push({ name: 'tasks' })"
      >
        <Clock class="w-3.5 h-3.5 text-[var(--sp-text-muted)] shrink-0" />
        <span class="font-mono sp-tabular text-[var(--sp-text-muted)] text-[11px] shrink-0 whitespace-nowrap">
          {{ formatJobScheduleDisplay(job) }}
        </span>
        <span
          class="ui-badge shrink-0 !text-[10px]"
          :class="job.kind === 'sign' ? 'ui-chip-sky' : 'ui-badge-neutral'"
        >
          {{ jobKindLabel(job.kind) }}
        </span>
        <span
          v-if="job.execution_mode === 'range'"
          class="ui-badge ui-badge-warn shrink-0 !text-[9px]"
        >
          {{ t('dashboard.modeRange') }}
        </span>
        <span class="truncate min-w-0 text-[var(--sp-text)] font-mono ml-auto" :title="job.id">{{ job.id }}</span>
      </div>
    </div>
  </div>
</template>
