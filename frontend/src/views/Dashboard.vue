<script setup lang="ts">
import { ref, computed } from 'vue'
import { useRouter } from 'vue-router'
import {
  Users,
  Zap,
  Terminal,
  Settings,
  RefreshCw,
  ShieldAlert,
  Stethoscope,
  CheckCircle2,
  XCircle,
  AlertTriangle,
  Clock,
} from 'lucide-vue-next'
import type {
  ActiveRunSummary,
  ScheduledJob,
} from '../lib/api'
import { useI18n } from '../composables/useI18n'
import { useDashboardData } from '../composables/useDashboardData'
import { useAccountsStore } from '../stores/accounts'
import { classifyAccountHealth } from '../lib/account-list-map'
import type { DashboardLog } from '../lib/types'
import Modal from '../components/Modal.vue'
import DashboardTrendsChart from '../components/dashboard/DashboardTrendsChart.vue'
import {
  failureCategoryLabel as mapFailureCategoryLabel,
  formatPhaseDetail,
  phaseLabel,
} from '../lib/run-status'
import ToneBadge from '../components/ToneBadge.vue'
import { formatShortDateTime } from '../lib/datetime'
import { getRunbookDiagnosis, type RunbookDiagnosis } from '../lib/api/ops'
import { getAuthToken } from '../lib/api/core'

const quickLinks = [
  { name: 'accounts', icon: Users, titleKey: 'dashboard.goAccounts', descKey: 'dashboard.goAccountsDesc' },
  { name: 'tasks', icon: Zap, titleKey: 'dashboard.goTasks', descKey: 'dashboard.goTasksDesc' },
  { name: 'logs', icon: Terminal, titleKey: 'dashboard.goLogs', descKey: 'dashboard.goLogsDesc' },
  { name: 'settings', icon: Settings, titleKey: 'dashboard.goSettings', descKey: 'dashboard.goSettingsDesc' },
]

const { t } = useI18n()
const router = useRouter()
const accountsStore = useAccountsStore()
const selectedLog = ref<DashboardLog | null>(null)
const runbookDiagnosis = ref<RunbookDiagnosis | null>(null)
const runbookLoading = ref(false)
const runbookError = ref('')

const {
  pageLoading,
  partialLoad,
  refreshing,
  liveConnected,
  stats,
  logs,
  upcomingJobs,
  activeRuns,
  failureBreakdown,
  jevStatus,
  formatTime,
  reload: reloadData,
} = useDashboardData()

/** 按账号列表现有口径分类后，需要重新登录的账号 */
const reloginAccounts = computed(() => {
  const list = accountsStore?.accounts || []
  return list.filter((a) => classifyAccountHealth(a) === 'relogin')
})

/** 代理拦截、网络等临时失败：稍后重试，不引导重新登录 */
const retryAccounts = computed(() => {
  const list = accountsStore?.accounts || []
  return list.filter((a) => classifyAccountHealth(a) === 'retry')
})

/** 健康卡展示的异常账号 */
const invalidAccounts = computed(() => [...reloginAccounts.value, ...retryAccounts.value])

/** 没有账号时不展示「全部健康」，避免给出误导性结论 */
const hasAccounts = computed(() => (accountsStore.accounts || []).length > 0)

/** 统计当前健康正常连接账号数量（检测中仍视为正常） */
const connectedCount = computed(() => {
  const list = accountsStore?.accounts || []
  return list.filter((a) => {
    const health = classifyAccountHealth(a)
    return health === 'healthy' || health === 'checking'
  }).length
})

/** 跳转到日志页并按账号筛选，附带任务/时间/失败分类以便自动打开详情 */
const goToLogs = (log: DashboardLog) => {
  router.push({
    name: 'logs',
    query: {
      account: log.account && log.account !== '-' ? log.account : undefined,
      task: log.task && log.task !== '-' ? log.task : undefined,
      at: log.created_at || undefined,
      category:
        log.status === 'error' && log.failure_category
          ? log.failure_category
          : undefined,
    },
  })
}

/** 日志行稳定 key：SSE 前插/轮询替换时避免 index 复用错位 */
const logKey = (log: DashboardLog) =>
  `${log.created_at || log.time}|${log.account}|${log.task}|${log.status}|${log.text || ''}`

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

const failureCategoryLabel = (cat?: string) => mapFailureCategoryLabel(cat, t)

const openActiveRun = (run: ActiveRunSummary) => {
  router.push({
    name: 'tasks',
    query: {
      account: run.account_name || undefined,
      task: run.task_name || undefined,
    },
  })
}

const openFailureCategory = (category: string) => {
  if (category === 'session_invalid') {
    router.push({ name: 'accounts' })
    return
  }
  router.push({
    name: 'logs',
    query: { category: category || undefined },
  })
}

const loadRunbookDiagnosis = async () => {
  const active = activeRuns.value[0]
  const recent = logs.value.find((item) => item.account && item.task)
  const source = active
    ? { account: active.account_name, task: active.task_name }
    : recent
      ? { account: recent.account, task: recent.task }
      : null
  if (!source || !source.account || !source.task) {
    runbookError.value = t('dashboard.runbookNoSource')
    return
  }
  const token = getAuthToken()
  if (!token) return
  runbookLoading.value = true
  runbookError.value = ''
  try {
    runbookDiagnosis.value = await getRunbookDiagnosis(token, source.account, source.task)
  } catch {
    runbookError.value = t('dashboard.runbookLoadFailed')
  } finally {
    runbookLoading.value = false
  }
}
</script>

<template>
  <div class="space-y-6 max-w-7xl mx-auto">
    <!-- Page Loading skeleton -->
    <div v-if="pageLoading" class="space-y-6" aria-busy="true" aria-live="polite">
      <div class="grid grid-cols-2 md:grid-cols-4 gap-3 sm:gap-4">
        <div v-for="i in 4" :key="i" class="ui-card p-5 min-h-[96px] space-y-4">
          <div class="ui-skeleton h-3 w-16" />
          <div class="ui-skeleton h-8 w-20" />
        </div>
      </div>
      <div class="ui-card p-5 space-y-3">
        <div class="ui-skeleton h-3 w-28" />
        <div v-for="i in 3" :key="i" class="ui-skeleton h-8 w-full" />
      </div>
      <div class="ui-card p-5 space-y-3 min-h-[240px]">
        <div class="ui-skeleton h-3 w-24" />
        <div v-for="i in 6" :key="i" class="ui-skeleton h-7 w-full" />
      </div>
    </div>

    <template v-else>
    <!-- JEV 熔断警报横幅（仅在 open / half_open 时显式警示） -->
    <div
      v-if="jevStatus.enabled && (jevStatus.breakerState === 'open' || jevStatus.breakerState === 'half_open')"
      data-testid="jev-breaker-alert"
      class="rounded-[var(--sp-radius-md)] border border-[var(--sp-danger)]/40 bg-[var(--sp-danger-soft)] p-4 flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3 text-[var(--sp-text)]"
    >
      <div class="flex items-center gap-2.5">
        <span class="p-1.5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-danger)]/15 text-[var(--sp-danger-text)] shrink-0">
          <ShieldAlert class="w-4 h-4" />
        </span>
        <div class="text-xs sm:text-sm">
          <span class="font-medium text-[var(--sp-danger-text)]">{{ t('dashboard.jevBreakerTitle') }}</span>
          <span class="text-[var(--sp-text-secondary)] ml-1.5">
            {{ t('dashboard.jevBreakerDesc', { count: jevStatus.consecutiveFailures }) }}
          </span>
        </div>
      </div>
      <button
        type="button"
        class="text-xs font-medium px-3 py-1.5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-danger)] hover:opacity-90 text-white transition-opacity cursor-pointer shrink-0"
        @click="router.push({ name: 'settings' })"
      >
        {{ t('dashboard.jevCheckSettings') }}
      </button>
    </div>

    <!-- Stats（可点击跳转） -->
    <div class="grid grid-cols-2 md:grid-cols-4 gap-3 sm:gap-4">
      <button
        v-for="stat in stats"
        :key="stat.key"
        type="button"
        class="ui-card ui-card-hover ui-stat p-5 flex flex-col justify-between min-h-[96px] text-left cursor-pointer"
        :style="{
          '--sp-stat-accent':
            stat.key === 'dashboard.activeAccounts' ? 'var(--sp-accent)'
            : stat.key === 'dashboard.totalTasks' ? 'var(--ag-link)'
            : stat.key === 'dashboard.recentSuccess' ? 'var(--sp-success)'
            : 'var(--sp-danger)'
        }"
        @click="router.push({
          name: stat.key === 'dashboard.totalTasks' ? 'tasks'
            : stat.key === 'dashboard.activeAccounts' ? 'accounts'
            : 'logs'
        })"
      >
        <div class="flex items-center justify-between gap-2">
          <span class="ui-section-label">{{ t(stat.key) }}</span>
          <Users v-if="stat.key === 'dashboard.activeAccounts'" class="w-3.5 h-3.5 text-[var(--sp-accent)] opacity-85 shrink-0" />
          <Zap v-else-if="stat.key === 'dashboard.totalTasks'" class="w-3.5 h-3.5 text-[var(--ag-link)] opacity-85 shrink-0" />
          <CheckCircle2 v-else-if="stat.key === 'dashboard.recentSuccess'" class="w-3.5 h-3.5 text-[var(--sp-success)] opacity-85 shrink-0" />
          <AlertTriangle v-else class="w-3.5 h-3.5 text-[var(--sp-danger)] opacity-85 shrink-0" />
        </div>
        <span
          class="text-2xl sm:text-3xl font-mono font-semibold text-[var(--sp-text)] mt-3 tracking-tight transition-opacity duration-300"
          :class="refreshing ? 'opacity-50' : 'opacity-100'"
          :title="t(stat.hintKey)"
        >{{ stat.value }}</span>
      </button>
    </div>

    <!-- 签到历史趋势分析 -->
    <DashboardTrendsChart />

    <!-- 快捷入口 -->
    <div>
      <div class="flex items-center justify-between mb-3">
        <div class="ui-section-label">{{ t('dashboard.quickActions') }}</div>
        <button
          type="button"
          data-testid="jev-status-badge"
          class="inline-flex items-center gap-1.5 text-xs font-mono px-2.5 py-0.5 rounded-[var(--sp-radius-sm)] border cursor-pointer transition-opacity hover:opacity-85"
          :class="
            !jevStatus.enabled
              ? 'border-[var(--sp-border)] text-[var(--sp-text-muted)] bg-[var(--sp-surface)]'
              : jevStatus.breakerState === 'open' || jevStatus.breakerState === 'half_open'
                ? 'border-[var(--sp-danger)]/40 text-[var(--sp-danger-text)] bg-[var(--sp-danger-soft)] animate-pulse'
                : jevStatus.breakerState === 'closed' && jevStatus.runtimeAvailable
                  ? 'border-[var(--sp-success)]/35 text-[var(--sp-success-text)] bg-[var(--sp-success-soft)]'
                  : 'border-[var(--sp-border)] text-[var(--sp-text-muted)] bg-[var(--sp-surface)]'
          "
          :title="t('dashboard.jevStatusTooltip')"
          @click="router.push({ name: 'settings' })"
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
      <div class="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <button
          v-for="link in quickLinks"
          :key="link.name"
          type="button"
          class="ui-card ui-card-hover text-left p-4 group cursor-pointer"
          @click="router.push({ name: link.name })"
        >
          <div class="flex items-center gap-2.5 mb-2">
            <span class="ui-section-icon group-hover:scale-105 transition-transform">
              <component :is="link.icon" class="w-3.5 h-3.5" stroke-width="1.75" />
            </span>
            <span class="text-sm font-medium text-[var(--sp-text)]">{{ t(link.titleKey) }}</span>
          </div>
          <p class="text-[11px] text-[var(--sp-text-muted)] leading-relaxed line-clamp-2">{{ t(link.descKey) }}</p>
        </button>
      </div>
      <div class="mt-3 ui-card p-4 flex flex-col gap-3" data-testid="runbook-card">
        <div class="flex items-center justify-between gap-3">
          <div class="flex items-center gap-2">
            <span class="ui-section-icon"><Stethoscope class="w-3.5 h-3.5" /></span>
            <span class="text-sm font-medium text-[var(--sp-text)]">{{ t('dashboard.runbookTitle') }}</span>
          </div>
          <button type="button" class="ui-btn-secondary !px-2.5 !py-1.5 !text-xs cursor-pointer" :disabled="runbookLoading" @click="loadRunbookDiagnosis">
            {{ runbookLoading ? t('common.loading') : t('dashboard.runbookDiagnose') }}
          </button>
        </div>
        <p v-if="runbookError" class="text-xs text-[var(--sp-danger-text)]" role="status">{{ runbookError }}</p>
        <div v-else-if="runbookDiagnosis" class="text-xs text-[var(--sp-text-muted)] space-y-1">
          <div class="font-mono text-[var(--sp-text-secondary)]">{{ runbookDiagnosis.account_name }} / {{ runbookDiagnosis.task_name }}</div>
          <div>{{ t('dashboard.runbookConfidence') }}: {{ runbookDiagnosis.confidence }}</div>
          <div>{{ t('dashboard.runbookActions') }}: {{ runbookDiagnosis.actions.join(', ') }}</div>
        </div>
        <p v-else class="text-xs text-[var(--sp-text-muted)]">{{ t('dashboard.runbookHint') }}</p>
      </div>
    </div>

    <!-- 运行状态与最近执行 + 即将执行签到 -->
    <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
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
            @click="openActiveRun(run)"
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
              @click="goToLogs(log)"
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
              <span class="ml-auto text-[10px] text-[var(--sp-text-muted)] font-mono shrink-0">{{ log.time }}</span>
            </button>
          </div>
        </div>
      </div>

      <!-- 即将执行签到 -->
      <div class="ui-card p-5">
        <div class="ui-section-label mb-4 flex items-center justify-between gap-2">
          <span>{{ t('dashboard.upcomingRuns') }}</span>
          <button
            type="button"
            class="text-[11px] font-medium text-[var(--sp-info-text)] hover:underline cursor-pointer normal-case tracking-normal"
            @click="router.push({ name: 'tasks' })"
          >
            {{ t('dashboard.viewTasks') }}
          </button>
        </div>
        <div v-if="upcomingJobs.length === 0" class="ui-empty !py-8">
          <p class="ui-empty-desc">{{ t('dashboard.noUpcoming') }}</p>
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
            <span class="font-mono text-[var(--sp-text-muted)] text-[11px] shrink-0 w-32 truncate">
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
            <span class="truncate text-[var(--sp-text)] font-mono ml-auto" :title="job.id">{{ job.id }}</span>
          </div>
        </div>
      </div>
    </div>

    <!-- 失败分类 + 账号健康预警 -->
    <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
      <!-- 失败分类 -->
      <div class="ui-card p-5">
        <div class="ui-section-label mb-4 flex items-center justify-between gap-2">
          <span>{{ t('dashboard.failureBreakdown') }}</span>
          <button
            type="button"
            class="text-[11px] font-medium text-[var(--sp-info-text)] hover:underline cursor-pointer normal-case tracking-normal"
            @click="router.push({ name: 'logs' })"
          >
            {{ t('dashboard.goLogs') }}
          </button>
        </div>
        <div v-if="failureBreakdown.length === 0" class="ui-empty !py-8 flex flex-col items-center gap-1.5">
          <CheckCircle2 class="w-6 h-6 text-[var(--sp-success)]" />
          <p class="ui-empty-desc !text-[var(--sp-success-text)] font-medium">{{ t('dashboard.noFailures') }}</p>
        </div>
        <div v-else class="flex flex-wrap gap-2">
          <button
            v-for="item in failureBreakdown"
            :key="item.category"
            type="button"
            class="ui-badge ui-badge-error !text-[11px] cursor-pointer hover:opacity-90 transition-opacity"
            :title="t('dashboard.openFailureInLogs')"
            @click="openFailureCategory(item.category)"
          >
            <AlertTriangle class="w-3 h-3 shrink-0" />
            <span>{{ failureCategoryLabel(item.category) || item.category }}: {{ item.count }}</span>
          </button>
        </div>
      </div>

      <!-- 账号健康与异常预警 -->
      <div class="ui-card p-5">
        <div class="ui-section-label mb-4 flex items-center justify-between gap-2">
          <span>{{ t('dashboard.accountHealth') }}</span>
          <button
            type="button"
            class="text-[11px] font-medium text-[var(--sp-info-text)] hover:underline cursor-pointer normal-case tracking-normal"
            @click="router.push({ name: 'accounts' })"
          >
            {{ t('dashboard.goAccounts') }}
          </button>
        </div>

        <div class="flex items-center gap-2 mb-3 text-xs flex-wrap">
          <span class="ui-badge ui-badge-success !text-[11px]">
            <CheckCircle2 class="w-3 h-3 shrink-0" />
            <span>{{ t('dashboard.healthyCount', { count: connectedCount }) }}</span>
          </span>
          <span v-if="reloginAccounts.length > 0" class="ui-badge ui-badge-error !text-[11px]">
            <XCircle class="w-3 h-3 shrink-0" />
            <span>{{ t('dashboard.invalidCount', { count: reloginAccounts.length }) }}</span>
          </span>
          <span v-if="retryAccounts.length > 0" class="ui-badge ui-badge-warn !text-[11px]">
            <Clock class="w-3 h-3 shrink-0" />
            <span>{{ t('dashboard.retryCount', { count: retryAccounts.length }) }}</span>
          </span>
        </div>

        <div v-if="!hasAccounts" class="ui-empty !py-6">
          <p class="ui-empty-desc">{{ t('accounts.empty') }}</p>
        </div>
        <div v-else-if="invalidAccounts.length === 0" class="ui-empty !py-6 flex flex-col items-center gap-1.5">
          <CheckCircle2 class="w-6 h-6 text-[var(--sp-success)]" />
          <p class="ui-empty-desc !text-[var(--sp-success-text)] font-medium">
            {{ t('dashboard.allAccountsHealthy') }}
          </p>
        </div>
        <div v-else class="space-y-2">
          <template v-if="reloginAccounts.length > 0">
            <div class="text-[11px] font-medium text-[var(--sp-danger-text)] flex items-center gap-1.5 mb-1">
              <AlertTriangle class="w-3.5 h-3.5 shrink-0" />
              <span>{{ t('dashboard.accountsNeedingRelogin') }}</span>
            </div>
            <div
              v-for="acc in reloginAccounts.slice(0, 3)"
              :key="acc.name"
              data-testid="account-health-relogin"
              class="ui-list-row flex items-center justify-between gap-2 text-xs px-2.5 py-1.5 rounded-[var(--sp-radius-sm)] border border-[var(--sp-danger)]/35 bg-[var(--sp-danger-soft)]"
            >
              <div class="flex items-center gap-2 truncate">
                <span class="w-1.5 h-1.5 rounded-full bg-[var(--sp-danger)] shrink-0" />
                <span class="font-medium text-[var(--sp-text)] truncate" :title="acc.name">{{ acc.name }}</span>
                <span v-if="acc.remark" class="text-[10px] text-[var(--sp-text-muted)] truncate">({{ acc.remark }})</span>
              </div>
              <button
                type="button"
                class="text-[11px] font-medium text-[var(--sp-danger-text)] hover:underline shrink-0 cursor-pointer"
                @click="router.push({ name: 'accounts', query: { account: acc.name } })"
              >
                {{ t('dashboard.reloginAction') }}
              </button>
            </div>
          </template>

          <template v-if="retryAccounts.length > 0">
            <div class="text-[11px] font-medium text-[var(--sp-warning-text)] flex items-center gap-1.5 mb-1">
              <Clock class="w-3.5 h-3.5 shrink-0" />
              <span>{{ t('dashboard.accountsNeedingRetry') }}</span>
            </div>
            <div
              v-for="acc in retryAccounts.slice(0, 3)"
              :key="acc.name"
              data-testid="account-health-retry"
              class="ui-list-row flex items-center justify-between gap-2 text-xs px-2.5 py-1.5 rounded-[var(--sp-radius-sm)] border border-[var(--sp-warning)]/35 bg-[var(--sp-warning-soft)]"
            >
              <div class="flex items-center gap-2 truncate">
                <span class="w-1.5 h-1.5 rounded-full bg-[var(--sp-warning)] shrink-0" />
                <span class="font-medium text-[var(--sp-text)] truncate" :title="acc.name">{{ acc.name }}</span>
                <span v-if="acc.status_message" class="text-[10px] text-[var(--sp-text-muted)] truncate" :title="acc.status_message">({{ acc.status_message }})</span>
              </div>
              <button
                type="button"
                class="text-[11px] font-medium text-[var(--sp-warning-text)] hover:underline shrink-0 cursor-pointer"
                @click="router.push({ name: 'accounts', query: { account: acc.name } })"
              >
                {{ t('dashboard.retryAction') }}
              </button>
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- Terminal Logs -->
    <div class="ui-card p-5 min-h-[400px]">
      <div class="ui-section-label mb-4 flex items-center gap-2 flex-wrap">
        <span>{{ t('dashboard.recentLogs') }}</span>
        <span
          class="ui-badge"
          :class="liveConnected ? 'ui-badge-success' : 'ui-badge-neutral'"
          :title="liveConnected ? t('dashboard.liveOnHint') : t('dashboard.liveOffHint')"
        >
          <span :class="liveConnected ? 'ui-pulse-dot' : 'ui-badge-dot'" />
          {{ liveConnected ? t('dashboard.liveOn') : t('dashboard.liveOff') }}
        </span>
        <span
          v-if="partialLoad"
          class="ui-badge ui-badge-warn"
          :title="t('dashboard.partialLoadHint')"
        >
          <AlertTriangle class="w-3 h-3 shrink-0" />
          {{ t('dashboard.partialLoad') }}
        </span>
        <button
          v-if="partialLoad"
          type="button"
          class="inline-flex items-center gap-1 text-[11px] text-[var(--sp-info-text)] hover:underline shrink-0 cursor-pointer normal-case tracking-normal"
          :title="t('common.retry')"
          @click="reloadData"
        >
          <RefreshCw class="w-3 h-3" />
          {{ t('common.retry') }}
        </button>
      </div>
      <div v-if="logs.length === 0" class="ui-empty !py-12">
        <p class="ui-empty-title !text-[var(--sp-text-muted)] font-normal">{{ t('logs.empty') }}</p>
        <p class="ui-empty-desc">{{ t('logs.emptyHint') }}</p>
      </div>
      <div v-else class="text-xs overflow-x-auto">
        <div class="min-w-[640px] space-y-0.5">
          <div
            v-for="log in logs"
            :key="logKey(log)"
            class="ui-list-row flex items-center gap-3 px-2.5 py-2 cursor-pointer rounded-[var(--sp-radius-sm)]"
            role="button"
            tabindex="0"
            :aria-label="`${log.account} ${log.task} ${log.time}`"
            :title="t('dashboard.openInLogs')"
            @click="selectedLog = log"
            @dblclick="goToLogs(log)"
            @keydown.enter="selectedLog = log"
            @keydown.space.prevent="selectedLog = log"
          >
            <span class="font-mono text-[var(--sp-text-muted)] shrink-0 w-[140px] text-[11px] truncate" :title="formatTime(log.created_at)">{{ log.time }}</span>
            <span class="text-[var(--sp-text)] shrink-0 w-24 truncate font-medium">{{ log.account }}</span>
            <span class="text-[var(--sp-text-secondary)] shrink-0 w-28 truncate">{{ log.task }}</span>
            <span
              class="ui-badge shrink-0"
              :class="log.status === 'success' ? 'ui-badge-success' : 'ui-badge-error'"
            >
              <CheckCircle2 v-if="log.status === 'success'" class="w-3 h-3 shrink-0" />
              <XCircle v-else class="w-3 h-3 shrink-0" />
              <span>{{ log.status === 'success' ? t('logs.success') : t('logs.failed') }}</span>
            </span>
            <button
              v-if="log.status === 'error' && failureCategoryLabel(log.failure_category)"
              type="button"
              class="ui-badge ui-badge-warn shrink-0 cursor-pointer hover:opacity-90"
              :title="t('dashboard.openFailureInLogs')"
              @click.stop="openFailureCategory(String(log.failure_category))"
            >
              <AlertTriangle class="w-3 h-3 shrink-0" />
              <span>{{ failureCategoryLabel(log.failure_category) }}</span>
            </button>
            <span
              class="truncate flex-1 min-w-0 font-mono text-[11px]"
              :class="log.status === 'success' ? 'text-[var(--sp-text-secondary)]' : 'text-[var(--sp-danger-text)]'"
              :title="log.text"
            >
              {{ log.text }}
            </span>
          </div>
        </div>
      </div>
    </div>

    <!-- Log Detail Modal -->
    <Modal :isOpen="!!selectedLog" @close="selectedLog = null" :title="t('logs.detailTitle')" maxWidthClass="max-w-lg">
      <div v-if="selectedLog" class="space-y-3 text-sm">
        <div class="flex items-center gap-3">
          <span
            class="ui-badge text-xs"
            :class="selectedLog.status === 'success' ? 'ui-badge-success' : 'ui-badge-error'"
          >
            <CheckCircle2 v-if="selectedLog.status === 'success'" class="w-3.5 h-3.5 shrink-0" />
            <XCircle v-else class="w-3.5 h-3.5 shrink-0" />
            <span>{{ selectedLog.status === 'success' ? t('logs.execSuccess') : t('logs.execFailed') }}</span>
          </span>
        </div>
        <div class="grid grid-cols-2 gap-3 text-xs">
          <div class="space-y-0.5">
            <div class="text-[var(--sp-text-muted)]">{{ t('logs.time') }}</div>
            <div class="text-[var(--sp-text)] font-mono">{{ selectedLog.time }}</div>
          </div>
          <div class="space-y-0.5">
            <div class="text-[var(--sp-text-muted)]">{{ t('logs.account') }}</div>
            <div class="text-[var(--sp-text)]">{{ selectedLog.account }}</div>
          </div>
          <div class="col-span-2 space-y-0.5">
            <div class="text-[var(--sp-text-muted)]">{{ t('logs.task') }}</div>
            <div class="text-[var(--sp-text)]">{{ selectedLog.task }}</div>
          </div>
        </div>
        <div class="space-y-1">
          <div class="text-xs text-[var(--sp-text-muted)]">{{ t('logs.execInfo') }}</div>
          <div
            class="ui-terminal !max-h-60"
            :class="selectedLog.status === 'success' ? '!text-[var(--sp-success-text)]' : '!text-[var(--sp-danger-text)]'"
          >
            {{ selectedLog.text }}
          </div>
        </div>
        <div class="pt-1 flex justify-end">
          <button
            type="button"
            class="text-xs text-[var(--sp-info-text)] hover:underline cursor-pointer"
            @click="goToLogs(selectedLog); selectedLog = null"
          >
            {{ t('dashboard.openInLogs') }}
          </button>
        </div>
      </div>
    </Modal>
    </template>
  </div>
</template>
