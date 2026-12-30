<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  Users,
  Zap,
  Terminal,
  Settings,
  ShieldAlert,
  Stethoscope,
  CheckCircle2,
} from '@lucide/vue'
import type { ActiveRunSummary } from '../../lib/api'
import type { DashboardLog } from '../../lib/types'
import type { JevDashboardStatus } from '../../lib/api/semantic'
import { getRunbookDiagnosis, type RunbookDiagnosis } from '../../lib/api/ops'
import { getAuthToken } from '../../lib/api/core'
import { failureCategoryLabel, formatPhaseDetail, stateLabel } from '../../lib/run-status'
import { useLatestResponseGuard } from '../../lib/latest-response'
import { useI18n } from '../../composables/useI18n'
import ToneBadge from '../ToneBadge.vue'
import MotionActionButton, { type ActionButtonState } from '../motion/MotionActionButton.vue'

const props = defineProps<{
  jevStatus: JevDashboardStatus
  activeRuns: ActiveRunSummary[]
  logs: DashboardLog[]
}>()

const quickLinks = [
  { name: 'accounts', icon: Users, titleKey: 'dashboard.goAccounts', descKey: 'dashboard.goAccountsDesc' },
  { name: 'tasks', icon: Zap, titleKey: 'dashboard.goTasks', descKey: 'dashboard.goTasksDesc' },
  { name: 'logs', icon: Terminal, titleKey: 'dashboard.goLogs', descKey: 'dashboard.goLogsDesc' },
  { name: 'settings', icon: Settings, titleKey: 'dashboard.goSettings', descKey: 'dashboard.goSettingsDesc' },
]

const { t } = useI18n()
const router = useRouter()

const runbookResult = ref<{ diagnosis: RunbookDiagnosis; recentLog: DashboardLog | null } | null>(null)
const runbookLoading = ref(false)
const runbookError = ref('')
const runbookBtnState = ref<Exclude<ActionButtonState, 'loading'>>('idle')
const runbookGuard = useLatestResponseGuard()
let runbookStateTimer: number | undefined

const setTransientRunbookState = (next: 'success' | 'error') => {
  runbookBtnState.value = next
  if (runbookStateTimer !== undefined) window.clearTimeout(runbookStateTimer)
  runbookStateTimer = window.setTimeout(() => {
    runbookBtnState.value = 'idle'
    runbookStateTimer = undefined
  }, next === 'success' ? 1200 : 750)
}

onUnmounted(() => {
  runbookGuard.invalidate()
  if (runbookStateTimer !== undefined) {
    window.clearTimeout(runbookStateTimer)
    runbookStateTimer = undefined
  }
})

const runbookDetails = computed(() => {
  if (!runbookResult.value) return null
  const { diagnosis, recentLog } = runbookResult.value
  const useRecentLog = diagnosis.status.state === 'idle' && recentLog
  const status = useRecentLog
    ? {
        state: 'finished',
        success: recentLog.status === 'success',
        error: recentLog.error,
        failure_category: recentLog.failure_category,
      }
    : diagnosis.status
  const finishedWithResult = status.state === 'finished' && typeof status.success === 'boolean'
  const failed = status.state === 'timeout' || (finishedWithResult && status.success === false)

  return {
    diagnosis,
    status,
    label: finishedWithResult
      ? t(status.success ? 'logs.success' : 'logs.failed')
      : stateLabel(status.state, t) || t('taskLogs.unknown'),
    phase: status.state === 'running' ? formatPhaseDetail(status, t) : '',
    reason: failed ? status.error?.trim() || failureCategoryLabel(status.failure_category, t) : '',
    source: useRecentLog
      ? t('dashboard.runbookSourceLog')
      : t(diagnosis.confidence === 'source_state' ? 'dashboard.runbookSourceState' : 'dashboard.runbookSourceUnknown'),
    canRefreshCache: diagnosis.actions.includes('refresh_task_cache'),
  }
})

const loadRunbookDiagnosis = async () => {
  if (runbookLoading.value) return
  const active = props.activeRuns[0]
  const recent = active
    ? props.logs.find((item) => item.account === active.account_name && item.task === active.task_name)
    : props.logs.find((item) => item.account && item.task)
  const source = active
    ? { account: active.account_name, task: active.task_name }
    : recent
      ? { account: recent.account, task: recent.task }
      : null
  if (!source || !source.account || !source.task) {
    runbookError.value = t('dashboard.runbookNoSource')
    setTransientRunbookState('error')
    return
  }
  const token = getAuthToken()
  if (!token) return
  const seq = runbookGuard.next()
  runbookLoading.value = true
  runbookBtnState.value = 'idle'
  runbookError.value = ''
  try {
    const diagnosis = await getRunbookDiagnosis(token, source.account, source.task)
    if (!runbookGuard.isCurrent(seq)) return
    runbookResult.value = { diagnosis, recentLog: recent ?? null }
    setTransientRunbookState('success')
  } catch {
    if (!runbookGuard.isCurrent(seq)) return
    runbookError.value = t('dashboard.runbookLoadFailed')
    setTransientRunbookState('error')
  } finally {
    if (runbookGuard.isCurrent(seq)) {
      runbookLoading.value = false
    }
  }
}
</script>

<template>
  <!-- 调度中枢与 Runbook 诊断侧板 -->
  <div class="ui-card p-4 sm:p-5 flex flex-col justify-between gap-4 h-full">
    <div>
      <div class="flex items-center justify-between gap-2 mb-3">
        <div class="ui-section-label font-mono">{{ t('dashboard.quickActions') }}</div>
        <button
          type="button"
          data-testid="jev-status-badge"
          class="inline-flex items-center gap-1.5 text-[11px] font-mono px-2 py-0.5 rounded-[var(--sp-radius-sm)] border cursor-pointer transition-opacity hover:opacity-85"
          :class="
            !jevStatus.enabled
              ? 'border-[var(--sp-border)] text-[var(--sp-text-muted)] bg-[var(--sp-surface-subtle)]'
              : jevStatus.breakerState === 'open' || jevStatus.breakerState === 'half_open'
                ? 'border-[var(--sp-danger)]/40 text-[var(--sp-danger-text)] bg-[var(--sp-danger-soft)] animate-pulse'
                : jevStatus.breakerState === 'closed' && jevStatus.runtimeAvailable
                  ? 'border-[var(--sp-success)]/35 text-[var(--sp-success-text)] bg-[var(--sp-success-soft)]'
                  : 'border-[var(--sp-border)] text-[var(--sp-text-muted)] bg-[var(--sp-surface-subtle)]'
          "
          :title="t('dashboard.jevStatusTooltip')"
          @click="router.push({ name: 'settings', query: { section: 'jev' } })"
        >
          <ShieldAlert
            v-if="jevStatus.enabled && (jevStatus.breakerState === 'open' || jevStatus.breakerState === 'half_open')"
            class="w-3 h-3 shrink-0"
          />
          <CheckCircle2
            v-else-if="jevStatus.enabled && jevStatus.breakerState === 'closed' && jevStatus.runtimeAvailable"
            class="w-3 h-3 shrink-0"
          />
          <span
            v-else
            class="w-1.5 h-1.5 rounded-full bg-[var(--sp-text-muted)]"
          />
          <span>
            {{
              !jevStatus.enabled
                ? t('dashboard.jevStatusDisabled')
                : jevStatus.breakerState === 'open' || jevStatus.breakerState === 'half_open'
                  ? t('dashboard.jevStatusTripped')
                  : jevStatus.breakerState === 'closed' && jevStatus.runtimeAvailable
                    ? (jevStatus.totalCalls > 0
                        ? t('dashboard.jevStatusHealthy', { rate: Math.round(jevStatus.cacheHitRate * 100) })
                        : t('dashboard.jevStatusReady'))
                    : t('dashboard.jevStatusUnknown')
            }}
          </span>
        </button>
      </div>

      <div class="grid grid-cols-2 gap-2">
        <button
          v-for="link in quickLinks"
          :key="link.name"
          type="button"
          class="flex items-center gap-2.5 p-2.5 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] hover:bg-[var(--sp-surface-muted)] hover:border-[var(--sp-border-strong)] text-left transition-colors group cursor-pointer"
          :title="t(link.descKey)"
          @click="router.push({ name: link.name })"
        >
          <span class="ui-section-icon group-hover:scale-105 transition-transform">
            <component :is="link.icon" class="w-3.5 h-3.5" stroke-width="1.75" />
          </span>
          <span class="text-xs font-medium text-[var(--sp-text)] truncate">{{ t(link.titleKey) }}</span>
        </button>
      </div>
    </div>

    <div class="pt-3 border-t border-[var(--sp-border)] flex flex-col gap-2.5" data-testid="runbook-card">
      <div class="flex items-center justify-between gap-2">
        <div class="flex items-center gap-2 min-w-0">
          <span class="ui-section-icon"><Stethoscope class="w-3.5 h-3.5" /></span>
          <span class="text-xs font-semibold text-[var(--sp-text)] truncate">{{ t('dashboard.runbookTitle') }}</span>
        </div>
        <MotionActionButton
          variant="secondary"
          :state="runbookLoading ? 'loading' : runbookBtnState"
          class="!px-2.5 !py-1 !text-xs shrink-0"
          :disabled="runbookLoading"
          @click="loadRunbookDiagnosis"
        >
          {{ runbookLoading ? t('common.loading') : t('dashboard.runbookDiagnose') }}
        </MotionActionButton>
      </div>
      <p v-if="runbookError" class="text-xs text-[var(--sp-danger-text)]" role="status">{{ runbookError }}</p>
      <div v-else-if="runbookDetails" class="text-xs text-[var(--sp-text-muted)] space-y-2">
        <div class="font-mono text-[var(--sp-text-secondary)] truncate">{{ runbookDetails.diagnosis.account_name }} / {{ runbookDetails.diagnosis.task_name }}</div>
        <dl class="space-y-1.5">
          <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
            <dt>{{ t('dashboard.runbookState') }}</dt>
            <dd class="flex flex-wrap items-center gap-2">
              <ToneBadge :status="runbookDetails.status">{{ runbookDetails.label }}</ToneBadge>
              <span v-if="runbookDetails.phase">{{ runbookDetails.phase }}</span>
            </dd>
          </div>
          <div v-if="runbookDetails.reason" class="flex items-baseline gap-2">
            <dt class="shrink-0">{{ t('dashboard.runbookFailureReason') }}</dt>
            <dd class="min-w-0 whitespace-pre-wrap wrap-anywhere text-[var(--sp-danger-text)]">{{ runbookDetails.reason }}</dd>
          </div>
          <div class="flex flex-wrap gap-x-2">
            <dt>{{ t('dashboard.runbookConfidence') }}</dt>
            <dd>{{ runbookDetails.source }}</dd>
          </div>
          <div v-if="runbookDetails.canRefreshCache" class="flex flex-wrap gap-x-2">
            <dt>{{ t('dashboard.runbookActions') }}</dt>
            <dd>{{ t('dashboard.runbookRefreshCache') }}</dd>
          </div>
        </dl>
      </div>
      <p v-else class="text-[11px] text-[var(--sp-text-muted)] leading-relaxed">{{ t('dashboard.runbookHint') }}</p>
    </div>
  </div>
</template>
