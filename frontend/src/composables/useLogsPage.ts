/**
 * 日志页：筛选、加载、详情与清空。
 */
import { ref, shallowRef, onMounted, watch, computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  getTaskHistoryLogs,
  getTaskHistoryLogDetail,
  getLoginAuditLogs,
  clearTaskHistoryLogs,
  clearLoginAuditLogs,
  downloadAccountLogs,
} from '../lib/api'
import { withToken } from '../lib/api/core'
import { useLatestResponseGuard } from '../lib/latest-response'
import { fetchFreshQuery, invalidateQueryDomain } from '../lib/query-client'
import { queryKeys } from '../lib/query-keys'
import { devLog } from '../lib/devLog'
import type { TaskHistoryLog, LoginAuditLog, TaskHistoryLogDetail } from '../lib/api'
import { useI18n } from './useI18n'
import { useToast } from './useToast'
import { useConfirm } from './useConfirm'
import { useAccountsStore } from '../stores/accounts'
import type { TaskLogUiItem, LoginLogUiItem } from '../lib/types'
import { notifyApiError } from '../lib/notify'
import { failureCategoryLabel as mapFailureCategoryLabel } from '../lib/run-status'
import { formatLogTime } from '../lib/datetime'

export function useLogsPage() {
  const { t } = useI18n()
  const toast = useToast()
  const { confirm } = useConfirm()
  const accountsStore = useAccountsStore()
  const route = useRoute()
  const router = useRouter()

  const translateLoginDetail = (detail: string | null | undefined, success: boolean): string => {
    if (!detail) return success ? t('logs.loginSuccess') : t('logs.loginFailed')
    const key = `logs.detail.${detail}`
    const translated = t(key)
    if (translated !== key) return translated
    return detail
  }

  const activeTab = ref<'tasks' | 'login'>('tasks')
  const filterTask = ref('')
  const filterAccount = ref('')
  const filterDate = ref('')
  const filterStatus = ref<'' | 'success' | 'error'>('')
  const filterCategory = ref('')

  const rawTaskLogs = shallowRef<TaskHistoryLog[]>([])
  const pageLoading = ref(true)
  /** 日志加载失败标记：首屏失败时展示错误态而非空列表 */
  const loadFailed = ref(false)
  const clearing = ref(false)
  const exportingAccountLogs = ref(false)
  const accountsList = ref<string[]>([])
  const selectedLog = ref<TaskLogUiItem | null>(null)
  const logDetail = ref<TaskHistoryLogDetail | null>(null)
  const detailLoading = ref(false)
  const loginLogs = shallowRef<LoginLogUiItem[]>([])

  // 请求序号守卫：丢弃过期响应，避免慢请求覆盖新筛选/新选中日志
  const taskLogsGuard = useLatestResponseGuard()
  const loginLogsGuard = useLatestResponseGuard()
  const detailGuard = useLatestResponseGuard()
  // 加载态序号：旧请求收尾时不能提前关闭最新请求的反馈。
  let loadGeneration = 0
  // 记录由分类深链强制设置的失败状态，清除深链时一并恢复默认筛选。
  let routeForcedFailureStatus = false
  // 路由同步改写 filterAccount 且随后立即显式 loadLogs 时，跳过 [filterAccount, filterDate] watcher 的重复请求。
  let suppressFilterWatch = false

  const accountOptions = computed(() => [
    { label: t('logs.allAccounts'), value: '' },
    ...accountsList.value.map((a) => ({ label: a, value: a })),
  ])

  const statusOptions = computed(() => [
    { label: t('logs.allStatus'), value: '' },
    { label: t('logs.success'), value: 'success' },
    { label: t('logs.failed'), value: 'error' },
  ])

  const categoryOptions = computed(() => [
    { label: t('logs.allCategories'), value: '' },
    { label: t('dashboard.failCat.session_invalid'), value: 'session_invalid' },
    { label: t('dashboard.failCat.flood_wait'), value: 'flood_wait' },
    { label: t('dashboard.failCat.timeout'), value: 'timeout' },
    { label: t('dashboard.failCat.reply_timeout'), value: 'reply_timeout' },
    { label: t('dashboard.failCat.retry_exhausted'), value: 'retry_exhausted' },
    { label: t('dashboard.failCat.other'), value: 'other' },
    { label: t('dashboard.failCat.ai_timeout'), value: 'ai_timeout' },
    { label: t('dashboard.failCat.ai_error'), value: 'ai_error' },
    { label: t('dashboard.failCat.button_not_found'), value: 'button_not_found' },
    { label: t('dashboard.failCat.message_not_modified'), value: 'message_not_modified' },
    { label: t('dashboard.failCat.target_not_found'), value: 'target_not_found' },
    { label: t('dashboard.failCat.network_proxy'), value: 'network_proxy' },
    { label: t('dashboard.failCat.strong_failure'), value: 'strong_failure' },
    { label: t('dashboard.failCat.unknown'), value: 'unknown' },
  ])

  // 与 Dashboard 一致：当天仅时刻、跨天补日期，避免同一事件两页显示不同
  const formatTime = (isoString: string) => formatLogTime(isoString, '')

  const failureCategoryLabel = (cat?: string | null) => {
    if (!cat || cat === 'unknown') return ''
    return mapFailureCategoryLabel(cat, t)
  }

  const toTaskUi = (l: TaskHistoryLog): TaskLogUiItem => {
    const preview = (l.bot_message || l.message || '').trim()
    const fallback = l.success
      ? `${t('logs.taskPrefix')}${l.task_name} ${t('logs.success')}`
      : `${t('logs.taskPrefix')}${l.task_name} ${t('logs.failed')}`
    return {
      id: l.id,
      time: formatTime(l.created_at),
      created_at: l.created_at,
      account: l.account_name,
      task: l.task_name,
      status: l.success ? 'success' : 'error',
      text: preview || fallback,
      flow_line_count: l.flow_line_count || 0,
      failure_category: l.failure_category || undefined,
    }
  }

  const logs = computed(() => {
    let filtered = rawTaskLogs.value
    const taskQ = filterTask.value.trim().toLowerCase()
    if (taskQ) {
      filtered = filtered.filter((l) => l.task_name.toLowerCase().includes(taskQ))
    }
    if (filterStatus.value) {
      filtered = filtered.filter((l) =>
        filterStatus.value === 'success' ? l.success : !l.success,
      )
    }
    if (filterCategory.value) {
      filtered = filtered.filter((l) => {
        const raw = String(l.failure_category || '').trim()
        const cat = raw || 'unknown'
        return !l.success && cat === filterCategory.value
      })
    }
    return filtered.map(toTaskUi)
  })

  const hasActiveFilters = computed(() => Boolean(
    filterTask.value.trim()
    || filterAccount.value
    || filterDate.value
    || filterStatus.value
    || filterCategory.value,
  ))

  const loadAccounts = async () => {
    return withToken(async () => {
      try {
        // 共享 store 缓存；失败仅记日志，不打断筛选器展示
        const list = await accountsStore.ensureAccounts()
        accountsList.value = list.map((a) => a.name)
      } catch (e: unknown) {
        devLog.error('Failed to load accounts for filter', e)
      }
    })
  }

  const loadTaskLogs = async () => {
    return withToken(async (token) => {
      const seq = taskLogsGuard.next()
      try {
        const filters = {
          limit: 100,
          account_name: filterAccount.value || undefined,
          date: filterDate.value || undefined,
        }
        const res = await fetchFreshQuery(queryKeys.logs.list(filters), () =>
          getTaskHistoryLogs(token, filters),
        )
        if (!taskLogsGuard.isCurrent(seq)) return // 过期响应：筛选已变化，丢弃
        rawTaskLogs.value = Array.isArray(res) ? res : []
        loadFailed.value = false
      } catch (e: unknown) {
        if (!taskLogsGuard.isCurrent(seq)) return
        devLog.error('Failed to fetch logs', e)
        notifyApiError(e, 'logs.loadFailed')
        loadFailed.value = true
        rawTaskLogs.value = []
      }
    })
  }

  const loadLoginLogs = async () => {
    return withToken(async (token) => {
      const seq = loginLogsGuard.next()
      try {
        const res = await getLoginAuditLogs(token, {
          limit: 100,
          date: filterDate.value || undefined,
        })
        if (!loginLogsGuard.isCurrent(seq)) return // 过期响应：筛选已变化，丢弃
        loginLogs.value = res.map((l: LoginAuditLog) => ({
          id: l.id,
          time: formatTime(l.created_at),
          username: l.username,
          ip: l.ip_address || '-',
          status: l.success ? 'success' : 'error',
          text: translateLoginDetail(l.detail, l.success),
        }))
        loadFailed.value = false
      } catch (e: unknown) {
        if (!loginLogsGuard.isCurrent(seq)) return
        devLog.error('Failed to fetch login logs', e)
        notifyApiError(e, 'logs.loadFailed')
        loadFailed.value = true
        loginLogs.value = []
      }
    })
  }

  const loadLogs = async () => {
    const generation = ++loadGeneration
    pageLoading.value = true
    try {
      if (activeTab.value === 'tasks') {
        await loadTaskLogs()
      } else {
        await loadLoginLogs()
      }
    } finally {
      if (generation === loadGeneration) {
        pageLoading.value = false
      }
    }
  }

  /** 作废在途详情请求并复位详情区（不含选中项）：切换选中日志或清空列表时调用。 */
  const invalidateLogDetail = () => {
    detailGuard.invalidate()
    logDetail.value = null
    detailLoading.value = false
  }

  const closeLogDetail = () => {
    selectedLog.value = null
    invalidateLogDetail()
  }

  const openLogDetail = async (log: TaskLogUiItem) => {
    // 切换选中项先作废上一条在途请求，旧响应回来时无法覆盖新选中的日志
    const seq = detailGuard.next()
    selectedLog.value = log
    logDetail.value = null
    detailLoading.value = false
    if (!log.account || !log.task || !log.created_at) return
    return withToken(async (token) => {
      detailLoading.value = true
      try {
        const detail = await getTaskHistoryLogDetail(token, {
          account_name: log.account,
          task_name: log.task,
          created_at: log.created_at,
        })
        if (!detailGuard.isCurrent(seq)) return // 过期响应：已选中其他日志，丢弃
        logDetail.value = detail
      } catch (e: unknown) {
        if (!detailGuard.isCurrent(seq)) return
        devLog.error('Failed to fetch log detail', e)
        notifyApiError(e, 'logs.detailLoadFailed')
      } finally {
        if (detailGuard.isCurrent(seq)) detailLoading.value = false
      }
    })
  }

  const handleClear = async () => {
    const isTasks = activeTab.value === 'tasks'
    const confirmMsg = isTasks ? t('logs.clearTasksConfirm') : t('logs.clearLoginConfirm')
    const ok = await confirm({
      title: t('logs.clearTitle'),
      message: confirmMsg,
      confirmText: t('common.delete'),
      danger: true,
    })
    if (!ok) return

    return withToken(async (token) => {
      clearing.value = true
      try {
        if (isTasks) {
          const res = await clearTaskHistoryLogs(token)
          void invalidateQueryDomain(queryKeys.logs.all)
          toast.success(t('logs.clearSuccess', { count: String(res.cleared ?? 0) }))
          rawTaskLogs.value = []
          selectedLog.value = null
          invalidateLogDetail()
        } else {
          const res = await clearLoginAuditLogs(token)
          toast.success(t('logs.clearSuccess', { count: String(res.cleared ?? 0) }))
          loginLogs.value = []
        }
      } catch (e: unknown) {
        notifyApiError(e, 'logs.clearFailed')
      } finally {
        clearing.value = false
      }
    })
  }

  const handleExportAccountLogs = async () => {
    const account = filterAccount.value.trim()
    if (!account) return

    return withToken(async (token) => {
      exportingAccountLogs.value = true
      try {
        await downloadAccountLogs(token, account)
        toast.success(t('logs.exportAccountLogsDone'))
      } catch (e: unknown) {
        notifyApiError(e, 'logs.exportAccountLogsFailed')
      } finally {
        exportingAccountLogs.value = false
      }
    })
  }

  watch(activeTab, () => {
    loadLogs()
  })

  watch([filterAccount, filterDate], () => {
    if (suppressFilterWatch) {
      suppressFilterWatch = false
      return
    }
    loadLogs()
  })

  const tryOpenFromQuery = async () => {
    const taskQ = (route.query.task as string | undefined)?.trim()
    const atQ = (route.query.at as string | undefined)?.trim()
    const accountQ = (route.query.account as string | undefined)?.trim()
    if (!taskQ || !atQ || activeTab.value !== 'tasks') return

    const match =
      rawTaskLogs.value.find(
        (l) =>
          (!accountQ || l.account_name === accountQ) &&
          l.task_name === taskQ &&
          (l.created_at === atQ || l.created_at.startsWith(atQ.slice(0, 19))),
      ) ||
      rawTaskLogs.value.find(
        (l) => (!accountQ || l.account_name === accountQ) && l.task_name === taskQ,
      )

    if (match) {
      filterTask.value = taskQ
      if (accountQ && filterAccount.value !== accountQ) {
        suppressFilterWatch = true
        filterAccount.value = accountQ
      }
      await openLogDetail(toTaskUi(match))
    }
  }

  const clearAccountFilter = () => {
    filterAccount.value = ''
    if (route.query.account) {
      const nextQuery = { ...route.query }
      delete nextQuery.account
      router.replace({ name: 'logs', query: nextQuery })
    }
  }

  const clearTaskFilter = () => {
    filterTask.value = ''
    if (route.query.task) {
      const nextQuery = { ...route.query }
      delete nextQuery.task
      router.replace({ name: 'logs', query: nextQuery })
    }
  }

  const clearCategoryFilter = () => {
    filterCategory.value = ''
    if (route.query.category) {
      const nextQuery = { ...route.query }
      delete nextQuery.category
      router.replace({ name: 'logs', query: nextQuery })
    }
  }

  const clearFilters = async () => {
    filterTask.value = ''
    filterAccount.value = ''
    filterDate.value = ''
    filterStatus.value = ''
    filterCategory.value = ''
    routeForcedFailureStatus = false

    const nextQuery = { ...route.query }
    for (const key of ['account', 'task', 'category', 'at', 'status']) {
      delete nextQuery[key]
    }
    await router.replace({ name: 'logs', query: nextQuery })
  }

  const applyRouteQueryFilters = (): boolean => {
    const queryAccount =
      typeof route.query.account === 'string' ? route.query.account.trim() : ''
    const queryTask = typeof route.query.task === 'string' ? route.query.task.trim() : ''
    const queryCategory =
      typeof route.query.category === 'string' ? route.query.category.trim() : ''
    const rawStatus = typeof route.query.status === 'string' ? route.query.status.trim() : ''
    const queryStatus: '' | 'success' | 'error' =
      rawStatus === 'success' || rawStatus === 'error' ? rawStatus : ''

    const accountFilterChanged = filterAccount.value !== queryAccount
    filterAccount.value = queryAccount
    filterTask.value = queryTask

    if (queryCategory) {
      filterCategory.value = queryCategory
      filterStatus.value = 'error'
      routeForcedFailureStatus = true
    } else if (queryStatus) {
      filterCategory.value = ''
      filterStatus.value = queryStatus
      routeForcedFailureStatus = false
    } else {
      filterCategory.value = ''
      if (routeForcedFailureStatus && filterStatus.value === 'error') {
        filterStatus.value = ''
      }
      routeForcedFailureStatus = false
    }
    return accountFilterChanged
  }

  onMounted(async () => {
    if (applyRouteQueryFilters()) {
      suppressFilterWatch = true
    }
    loadAccounts()
    await loadLogs()
    await tryOpenFromQuery()
  })

  watch(
    () => [route.query.category, route.query.account, route.query.task, route.query.at, route.query.status] as const,
    async (next, previous) => {
      const accountFilterChanged = applyRouteQueryFilters()

      const accountChanged = next[1] !== previous[1]
      const taskChanged = next[2] !== previous[2]
      const atChanged = next[3] !== previous[3]
      if (!accountChanged && !taskChanged && !atChanged) return

      // 同一页面切换深链时先作废旧详情，避免新请求期间继续展示过期内容。
      selectedLog.value = null
      invalidateLogDetail()

      const taskQ = typeof route.query.task === 'string' ? route.query.task.trim() : ''
      const atQ = typeof route.query.at === 'string' ? route.query.at.trim() : ''
      if (!taskQ || !atQ || activeTab.value !== 'tasks') return

      if (accountFilterChanged) {
        suppressFilterWatch = true
      }
      await loadLogs()
      await tryOpenFromQuery()
    },
  )

  return {
    activeTab,
    filterTask,
    filterAccount,
    filterDate,
    filterStatus,
    filterCategory,
    pageLoading,
    loadFailed,
    clearing,
    selectedLog,
    logDetail,
    detailLoading,
    loginLogs,
    logs,
    accountOptions,
    statusOptions,
    categoryOptions,
    failureCategoryLabel,
    hasActiveFilters,
    loadLogs,
    openLogDetail,
    closeLogDetail,
    handleClear,
    exportingAccountLogs,
    handleExportAccountLogs,
    clearAccountFilter,
    clearTaskFilter,
    clearCategoryFilter,
    clearFilters,
    rawTaskLogs,
    tryOpenFromQuery,
  }
}
