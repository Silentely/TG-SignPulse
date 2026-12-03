/**
 * 仪表盘：统计/日志/活跃 run 拉取 + 签到历史 SSE。
 */
import { ref, onMounted, onUnmounted } from 'vue'
import {
  listSignTasks,
  getRecentAccountLogs,
  listScheduledJobs,
  issueStreamTicket,
  STREAM_TICKET_PURPOSE,
} from '../lib/api'
import type {
  AccountInfo,
  AccountLog,
  ScheduledJob,
  ScheduledJobsVisibilityState,
} from '../lib/api'
import type { DashboardLog } from '../lib/types'
import { getSemanticConfig, type JevDashboardStatus } from '../lib/api/semantic'
import { classifyAccountHealth } from '../lib/account-list-map'
import { getAuthToken } from '../lib/api/core'
import { notifyApiError } from '../lib/notify'
import { useActiveRunsStore } from '../stores/activeRuns'
import { useAccountsStore } from '../stores/accounts'
import { devLog } from '../lib/devLog'
import { startChainPoll, type ChainPollHandle } from '../lib/chain-poll'
import { createRealtimeEventStream, type RealtimeStreamController } from '../lib/realtime-stream'
import { aggregateFailureCategories } from '../lib/run-status'
import { formatLogTime } from '../lib/datetime'
import { storeToRefs } from 'pinia'

const formatTime = (isoString?: string | null) => formatLogTime(isoString)

export function useDashboardData() {
  const activeRunsStore = useActiveRunsStore()
  const accountsStore = useAccountsStore()
  const { runs: activeRuns, hasAnyActive: hasAnyActiveRun } = storeToRefs(activeRunsStore)

  let refreshHandle: ChainPollHandle | null = null
  let sseController: RealtimeStreamController | null = null
  // 卸载标记：在途 tick 不再触碰共享 store（避免重启无消费者的轮询）
  let disposed = false

  const liveConnected = ref(false)
  const pageLoading = ref(true)
  const partialLoad = ref(false)
  /** 非首屏刷新在途（轮询/手动）：供模板做轻量加载反馈 */
  const refreshing = ref(false)
  const stats = ref([
    { key: 'dashboard.activeAccounts', hintKey: 'dashboard.activeAccountsHint', value: '...' },
    { key: 'dashboard.totalTasks', hintKey: 'dashboard.totalTasksHint', value: '...' },
    { key: 'dashboard.recentSuccess', hintKey: 'dashboard.recentSuccessHint', value: '...' },
    { key: 'dashboard.recentFailure', hintKey: 'dashboard.recentFailureHint', value: '...' },
  ])
  const logs = ref<DashboardLog[]>([])
  const upcomingJobs = ref<ScheduledJob[]>([])
  const scheduleMeta = ref<{
    role?: string
    authoritative: boolean
    visibilityState: ScheduledJobsVisibilityState
  }>({
    authoritative: true,
    visibilityState: 'authoritative',
  })
  const failureBreakdown = ref<Array<{ category: string; count: number }>>([])
  let loadSeq = 0
  const jevStatus = ref<JevDashboardStatus>({
    enabled: false,
    hasApiKey: false,
    runtimeAvailable: false,
    stale: false,
    breakerState: 'unknown',
    consecutiveFailures: 0,
    totalCalls: 0,
    cacheHitRate: 0,
  })

  const prependLiveLog = (payload: {
    account_name?: string
    task_name?: string
    success?: boolean
    message?: string
    created_at?: string
    failure_category?: string
  }) => {
    const created = payload.created_at || new Date().toISOString()
    const entry: DashboardLog = {
      time: formatTime(created),
      account: payload.account_name || '-',
      task: payload.task_name || '-',
      status: payload.success ? 'success' : 'error',
      text: (payload.message || '').trim() || payload.task_name || '',
      error: payload.success ? undefined : payload.message?.trim(),
      created_at: created,
      failure_category: payload.failure_category || undefined,
    }
    logs.value = [entry, ...logs.value].slice(0, 40)
    if (payload.success) {
      const s = stats.value.find((x) => x.key === 'dashboard.recentSuccess')
      if (s && s.value !== '...') s.value = String(Number(s.value || 0) + 1)
    } else {
      const s = stats.value.find((x) => x.key === 'dashboard.recentFailure')
      if (s && s.value !== '...') s.value = String(Number(s.value || 0) + 1)
    }
  }

  const startSignHistorySSE = () => {
    if (disposed || typeof EventSource === 'undefined') return
    if (!getAuthToken()) return
    sseController?.dispose()
    sseController = createRealtimeEventStream({
      baseRetryMs: 1000,
      maxRetryMs: 30_000,
      resolveUrl: async () => {
        if (!getAuthToken()) return null
        // EventSource 无法带 Authorization 头：先用 Bearer JWT 换一次性票据，
        // 避免长效 JWT 出现在 URL 里（会被访问日志 / 反代日志 / 浏览器历史记录）
        const res = await issueStreamTicket(STREAM_TICKET_PURPOSE.signHistorySse)
        return `/api/events/sign-history?ticket=${encodeURIComponent(res.ticket)}`
      },
      isAuthError: (err: unknown) => {
        const status = (err as { status?: number } | null)?.status
        return status === 401 || status === 403
      },
      events: {
        ready: () => {
          liveConnected.value = true
        },
        sign_log: (ev) => {
          try {
            const data = JSON.parse(ev.data || '{}')
            prependLiveLog(data)
          } catch (e: unknown) {
            devLog.error('parse sign_log event failed', e)
          }
        },
      },
      onError: (err) => {
        if (!(err instanceof Event)) {
          devLog.error('issue SSE ticket failed', err)
        }
        liveConnected.value = false
      },
    })
    sseController.start()
  }

  const loadDashboardData = async () => {
    const token = getAuthToken()
    if (!token) return
    const currentSeq = ++loadSeq

    // 非首屏（轮询/手动刷新）时置刷新态，供模板做轻量加载反馈
    if (!pageLoading.value) refreshing.value = true

    let accRes: { accounts: AccountInfo[]; total: number } = { accounts: [], total: 0 }
    let tasksRes: Awaited<ReturnType<typeof listSignTasks>> = []
    let logsRes: AccountLog[] = []
    let jobsRes: Awaited<ReturnType<typeof listScheduledJobs>> | null = null

    let loadError: unknown = null
    let hasLoadFailure = false
    // active runs 刷新：仅在无活跃 run 时由 30s 轮询探测新 run 启动
    // （store 4s 轮询只在有活跃 run 时运行，避免双频重复打同一接口）；
    // 有活跃 run 时直接复用 store 当前数据
    const refreshActiveRunsIfIdle = () => {
      if (hasAnyActiveRun.value) return Promise.resolve()
      return activeRunsStore.refresh()
    }
    // 并行拉取相互独立的仪表盘数据，避免串行等待放大首屏延迟；
    // 各请求独立成败，失败仅记录并上报一次，不影响其余数据展示
    const results = await Promise.allSettled([
      accountsStore.ensureAccounts(),
      listSignTasks(token),
      getRecentAccountLogs(token, 50),
      listScheduledJobs(token),
      refreshActiveRunsIfIdle(),
      getSemanticConfig(token),
    ])
    const [accResult, tasksResult, logsResult, jobsResult, runsResult, semanticResult] = results
    if (disposed || currentSeq !== loadSeq) return

    if (accResult.status === 'fulfilled') {
      accRes = { accounts: accountsStore.accounts, total: accountsStore.total }
    } else {
      hasLoadFailure = true
      loadError = accResult.reason
      devLog.error('Failed to load accounts', accResult.reason)
    }
    if (tasksResult.status === 'fulfilled') {
      tasksRes = tasksResult.value
    } else {
      hasLoadFailure = true
      loadError = tasksResult.reason
      devLog.error('Failed to load tasks', tasksResult.reason)
    }
    if (logsResult.status === 'fulfilled') {
      logsRes = logsResult.value
    } else {
      hasLoadFailure = true
      loadError = logsResult.reason
      devLog.error('Failed to load logs', logsResult.reason)
    }
    if (jobsResult.status === 'fulfilled') {
      jobsRes = jobsResult.value
    } else {
      hasLoadFailure = true
      devLog.error('Failed to load scheduled jobs', jobsResult.reason)
    }
    if (runsResult.status === 'rejected') {
      hasLoadFailure = true
      devLog.error('Failed to load active runs', runsResult.reason)
    } else if (runsResult.value === false) {
      hasLoadFailure = true
    }
    if (semanticResult.status === 'fulfilled') {
      const cfg = semanticResult.value
      const st = cfg?.stats
      const br = st?.breaker
      const isEnabled = Boolean(cfg?.enabled && cfg?.has_api_key)
      const hasStats = Boolean(st && br)
      jevStatus.value = {
        enabled: isEnabled,
        hasApiKey: Boolean(cfg?.has_api_key),
        runtimeAvailable: hasStats || isEnabled,
        stale: false,
        breakerState: hasStats ? (br?.state ?? 'closed') : (isEnabled ? 'closed' : 'unknown'),
        consecutiveFailures: Number(br?.consecutive_failures || 0),
        totalCalls: Number(st?.total_calls || 0),
        cacheHitRate: Number(st?.cache_hit_rate || 0),
      }
    } else {
      hasLoadFailure = true
      devLog.error('Failed to load semantic config', semanticResult.reason)
      jevStatus.value = {
        ...jevStatus.value,
        stale: true,
        breakerState: 'unknown',
      }
    }
    // 卸载后在途 tick：不再写入状态或触发共享轮询
    if (disposed) {
      refreshing.value = false
      return
    }

    partialLoad.value = hasLoadFailure

    if (loadError && pageLoading.value) {
      notifyApiError(loadError, 'dashboard.loadFailed')
    }

    const activeAccs = accRes.accounts
      ? accRes.accounts.filter((a: AccountInfo) => {
          const health = classifyAccountHealth(a)
          return health === 'healthy' || health === 'checking'
        }).length
      : 0

    const today = new Date().toISOString().split('T')[0]
    let todaySuccess = 0
    let todayFail = 0

    if (Array.isArray(logsRes)) {
      logsRes.forEach((l: AccountLog) => {
        if (l.created_at.startsWith(today)) {
          if (l.success) todaySuccess++
          else todayFail++
        }
      })
    }

    stats.value = [
      { key: 'dashboard.activeAccounts', hintKey: 'dashboard.activeAccountsHint', value: `${activeAccs}/${accRes.total || 0}` },
      { key: 'dashboard.totalTasks', hintKey: 'dashboard.totalTasksHint', value: `${Array.isArray(tasksRes) ? tasksRes.length : 0}` },
      { key: 'dashboard.recentSuccess', hintKey: 'dashboard.recentSuccessHint', value: `${todaySuccess}` },
      { key: 'dashboard.recentFailure', hintKey: 'dashboard.recentFailureHint', value: `${todayFail}` },
    ]

    if (Array.isArray(logsRes)) {
      logs.value = logsRes.slice(0, 20).map((l: AccountLog) => ({
        time: formatTime(l.created_at),
        account: l.account_name,
        task: l.task_name,
        status: l.success ? 'success' : 'error',
        text: (l.bot_message || l.message || '').trim() || l.task_name,
        error: l.success || l.message === '执行失败' ? undefined : l.message?.trim(),
        created_at: l.created_at,
        failure_category: l.failure_category || undefined,
      }))
    }

    if (jobsRes?.jobs) {
      upcomingJobs.value = jobsRes.jobs
        .filter((j) => j.next_run_time && j.kind !== 'system')
        .slice(0, 8)
      const visibilityState: ScheduledJobsVisibilityState =
        jobsRes.visibility_state ??
        (jobsRes.scheduler_initialized === false
          ? 'uninitialized'
          : jobsRes.scheduler_lock_held === false || jobsRes.authoritative === false
            ? 'replica_unavailable'
            : 'authoritative')
      scheduleMeta.value = {
        role: jobsRes.scheduler_role,
        authoritative: jobsRes.authoritative ?? visibilityState === 'authoritative',
        visibilityState,
      }
    } else {
      upcomingJobs.value = []
      scheduleMeta.value = {
        authoritative: true,
        visibilityState: 'authoritative',
      }
    }

    activeRunsStore.ensurePolling()
    failureBreakdown.value = aggregateFailureCategories(
      Array.isArray(logsRes)
        ? logsRes.map((l) => ({
            success: !!l.success,
            failure_category: l.failure_category,
          }))
        : [],
    )
    refreshing.value = false
  }

  // 页面隐藏时暂停 30s 轮询，回到前台立即刷新并恢复：
  // 后台标签页继续高频拉 6 个接口意义有限，徒增资源消耗；SSE 由浏览器节流自行兜底
  const handleVisibilityChange = () => {
    if (disposed) return
    if (document.hidden) {
      refreshHandle?.stop()
      refreshHandle = null
    } else {
      void loadDashboardData()
      if (!refreshHandle?.active) {
        refreshHandle = startChainPoll(loadDashboardData, {
          intervalMs: 30000,
          runImmediately: false,
        })
      }
    }
  }

  onMounted(async () => {
    activeRunsStore.acquire()
    await loadDashboardData()
    if (disposed) return
    pageLoading.value = false
    refreshHandle = startChainPoll(loadDashboardData, {
      intervalMs: 30000,
      runImmediately: false,
    })
    document.addEventListener('visibilitychange', handleVisibilityChange)
    startSignHistorySSE()
  })

  onUnmounted(() => {
    disposed = true
    document.removeEventListener('visibilitychange', handleVisibilityChange)
    refreshHandle?.stop()
    refreshHandle = null
    sseController?.dispose()
    sseController = null
    liveConnected.value = false
    activeRunsStore.release()
  })

  return {
    pageLoading,
    partialLoad,
    refreshing,
    liveConnected,
    stats,
    logs,
    upcomingJobs,
    scheduleMeta,
    activeRuns,
    failureBreakdown,
    jevStatus,
    formatTime,
    loadDashboardData,
    /** 手动刷新（不触发整页 loading，供局部失败重试按钮使用） */
    reload: loadDashboardData,
  }
}
