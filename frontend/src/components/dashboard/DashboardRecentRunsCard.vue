<script setup lang="ts">
import { useRouter } from 'vue-router'
import { CheckCircle2, XCircle } from '@lucide/vue'
import type { ActiveRunSummary } from '../../lib/api'
import type { DashboardLog } from '../../lib/types'
import { formatPhaseDetail, phaseLabel } from '../../lib/run-status'
import ToneBadge from '../ToneBadge.vue'
import { useI18n } from '../../composables/useI18n'

defineProps<{
  activeRuns: ActiveRunSummary[]
  logs: DashboardLog[]
}>()

const emit = defineEmits<{
  'open-active-run': [run: ActiveRunSummary]
  'open-log': [log: DashboardLog]
}>()

const { t } = useI18n()
const router = useRouter()

/** 日志行稳定 key：SSE 前插/轮询替换时避免 index 复用错位 */
const logKey = (log: DashboardLog) =>
  `${log.created_at || log.time}|${log.account}|${log.task}|${log.status}|${log.text || ''}`
</script>

<template>
  <div class="ui-card p-5">
    <div class="ui-section-label mb-4 flex items-center justify-between gap-2">
      <span>{{ t('dashboard.runStatusAndRecent') }}</span>
      <button
        type="button"
        class="text-[11px] font-medium text-[var(--sp-info-text)] hover:underline cursor-pointer normal-case tracking-normal"
        @click="router.push({ name: 'tasks' })"
      >
        {{ t('dashboard.goTasks') }}
      </button>
    </div>

    <!-- 1. 有活跃任务时高亮展示 -->
    <div v-if="activeRuns.length > 0" class="space-y-1">
      <button
        v-for="(run, idx) in activeRuns"
        :key="`${run.task_name}-${run.account_name}-${run.run_id}-${idx}`"
        type="button"
        class="ui-list-row w-full flex items-center gap-2 text-xs px-2.5 py-2 rounded-[var(--sp-radius-sm)] text-left cursor-pointer"
        @click="emit('open-active-run', run)"
      >
        <ToneBadge :status="run" extra-class="!text-[10px]" pulse>
          {{ phaseLabel(run.phase, t) || formatPhaseDetail(run, t) || t('runStatus.inProgress') }}
        </ToneBadge>
        <span class="font-mono truncate text-[var(--sp-text)]" :title="run.task_name">{{ run.task_name || '-' }}</span>
        <span class="text-[var(--sp-text-muted)] truncate shrink-0 max-w-[6rem]" :title="run.account_name">{{ run.account_name || '-' }}</span>
        <span class="ml-auto text-[10px] text-[var(--sp-text-muted)] font-mono shrink-0 truncate max-w-[40%]" :title="formatPhaseDetail(run, t)">
          {{ formatPhaseDetail(run, t) }}
        </span>
      </button>
    </div>

    <!-- 2. 无活跃任务时展示待命指示 + 最近完成的签到记录 -->
    <div v-else class="space-y-2.5">
      <div class="flex items-center justify-between text-xs text-[var(--sp-text-muted)] pb-2 border-b border-[var(--sp-border)]">
        <div class="flex items-center gap-2">
          <span class="w-2 h-2 rounded-full bg-[var(--sp-success)]" />
          <span>{{ t('dashboard.noActiveRuns') }}</span>
        </div>
        <span class="text-[11px] font-medium">{{ t('dashboard.recentFinished') }}</span>
      </div>

      <div v-if="logs.length === 0" class="ui-empty !py-6">
        <p class="ui-empty-desc">{{ t('dashboard.noRecentFinished') }}</p>
      </div>
      <div v-else class="space-y-1">
        <button
          v-for="log in logs.slice(0, 3)"
          :key="logKey(log)"
          type="button"
          class="ui-list-row w-full flex items-center gap-2 text-xs px-2.5 py-1.5 rounded-[var(--sp-radius-sm)] text-left cursor-pointer"
          @click="emit('open-log', log)"
        >
          <span
            class="ui-badge shrink-0 !text-[10px] !px-1.5 !py-0.5"
            :class="log.status === 'success' ? 'ui-badge-success' : 'ui-badge-error'"
          >
            <CheckCircle2 v-if="log.status === 'success'" class="w-3 h-3 shrink-0" />
            <XCircle v-else class="w-3 h-3 shrink-0" />
            <span>{{ log.status === 'success' ? t('logs.success') : t('logs.failed') }}</span>
          </span>
          <span class="truncate font-medium text-[var(--sp-text)]" :title="log.task">{{ log.task || '-' }}</span>
          <span class="text-[var(--sp-text-muted)] truncate shrink-0 max-w-[5rem]" :title="log.account">{{ log.account || '-' }}</span>
          <span class="ml-auto text-[10px] text-[var(--sp-text-muted)] font-mono sp-tabular shrink-0">{{ log.time }}</span>
        </button>
      </div>
    </div>
  </div>
</template>
