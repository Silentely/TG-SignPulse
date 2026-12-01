import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  MockEventSource,
  flushPromises,
  mockI18nPassthrough,
  mountComposable,
} from './composable-test-utils'

const toastSpy = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  show: vi.fn(),
}))
const notifyApiErrorSpy = vi.hoisted(() => vi.fn())

const api = vi.hoisted(() => ({
  listAccounts: vi.fn(),
  listSignTasks: vi.fn(),
  getRecentAccountLogs: vi.fn(),
  listScheduledJobs: vi.fn(),
  listActiveSignTaskRuns: vi.fn(),
  issueStreamTicket: vi.fn(),
}))

const activeRunsStoreMock = vi.hoisted(() => {
  const store = {
    runs: { value: [] as unknown[] },
    hasAnyActive: { value: false },
    refresh: vi.fn(async () => {
      const res = await api.listActiveSignTaskRuns('tok')
      store.runs.value = res?.runs || []
      return true
    }),
    ensurePolling: vi.fn(),
    acquire: vi.fn(),
    release: vi.fn(),
  }
  return store
})

const pollState = vi.hoisted(() => ({
  ticks: [] as Array<() => Promise<void>>,
  stops: [] as Array<ReturnType<typeof vi.fn>>,
}))

vi.mock('../composables/useI18n', () => ({
  useI18n: () => mockI18nPassthrough(),
}))
vi.mock('../composables/useToast', () => ({
  useToast: () => toastSpy,
}))
vi.mock('../lib/notify', () => ({
  notifyApiError: notifyApiErrorSpy,
}))
vi.mock('../lib/api', () => ({
  ...api,
  STREAM_TICKET_PURPOSE: { signHistorySse: 'sign_history_sse', taskRunWs: 'task_run_ws' },
}))
vi.mock('../stores/activeRuns', () => ({
  useActiveRunsStore: () => activeRunsStoreMock,
}))
vi.mock('../lib/api/semantic', () => ({
  getSemanticConfig: vi.fn().mockResolvedValue({ enabled: false, has_api_key: false }),
}))
vi.mock('pinia', async (importOriginal) => {
  const actual = await importOriginal<typeof import('pinia')>()
  return {
    ...actual,
    storeToRefs: (store: Record<string, unknown>) => store,
  }
})
vi.mock('../lib/chain-poll', () => ({
  startChainPoll: vi.fn((tick: () => void | Promise<void>, opts?: { runImmediately?: boolean }) => {
    const stop = vi.fn()
    pollState.stops.push(stop)
    pollState.ticks.push(async () => {
      await tick()
    })
    // dashboard 使用 runImmediately: false，不要自动跑
    if (opts?.runImmediately !== false) {
      void tick()
    }
    return {
      get active() {
        return stop.mock.calls.length === 0
      },
      stop,
    }
  }),
}))

import { useDashboardData } from '../composables/useDashboardData'
import { useAuthStore } from '../stores/auth'
import { startChainPoll } from '../lib/chain-poll'

describe('useDashboardData (mount + SSE + poll)', () => {
  const today = new Date().toISOString().split('T')[0]
  let OriginalEventSource: typeof EventSource | undefined

  beforeEach(() => {
    toastSpy.success.mockClear()
    toastSpy.error.mockClear()
    notifyApiErrorSpy.mockClear()
    pollState.ticks.length = 0
    pollState.stops.length = 0
    MockEventSource.reset()
    vi.mocked(startChainPoll).mockClear()

    for (const fn of Object.values(api)) {
      fn.mockReset()
    }
    // 票据默认值须在 mockReset 之后设置，否则会被清掉
    api.issueStreamTicket.mockResolvedValue({
      ticket: 'tk-1',
      purpose: 'sign_history_sse',
      expires_in: 60,
    })
    activeRunsStoreMock.runs.value = []
    activeRunsStoreMock.refresh.mockClear()
    activeRunsStoreMock.ensurePolling.mockClear()
    activeRunsStoreMock.acquire.mockClear()
    activeRunsStoreMock.release.mockClear()

    OriginalEventSource = globalThis.EventSource
    globalThis.EventSource = MockEventSource as unknown as typeof EventSource

    useAuthStore().setToken('tok')

    api.listAccounts.mockResolvedValue({
      accounts: [
        { name: 'a1', status: 'connected' },
        { name: 'a2', status: 'checking' },
        { name: 'a3', status: 'invalid' },
      ],
      total: 3,
    })
    api.listSignTasks.mockResolvedValue([{ name: 't1' }, { name: 't2' }])
    api.getRecentAccountLogs.mockResolvedValue([
      {
        account_name: 'a1',
        task_name: 't1',
        success: true,
        created_at: `${today}T01:00:00`,
        message: 'ok',
      },
      {
        account_name: 'a2',
        task_name: 't2',
        success: false,
        created_at: `${today}T02:00:00`,
        message: 'fail',
        failure_category: 'timeout',
      },
    ])
    api.listScheduledJobs.mockResolvedValue({
      jobs: [
        { id: 'j1', kind: 'sign', next_run_time: '2026-07-02T00:00:00' },
        { id: 'sys', kind: 'system', next_run_time: '2026-07-02T00:00:00' },
      ],
    })
    api.listActiveSignTaskRuns.mockResolvedValue({
      runs: [{ task_name: 't1', state: 'running' }],
    })
  })

  afterEach(() => {
    if (OriginalEventSource) {
      globalThis.EventSource = OriginalEventSource
    } else {
      // @ts-expect-error cleanup
      delete globalThis.EventSource
    }
    vi.useRealTimers()
  })

  it('loads stats/logs/jobs on mount and starts poll + SSE', async () => {
    const { result, unmount } = mountComposable(() => useDashboardData())
    await vi.waitFor(() => {
      expect(result.pageLoading.value).toBe(false)
    })
    await flushPromises(10)

    const statsMap = Object.fromEntries(result.stats.value.map((s) => [s.key, s.value]))
    expect(statsMap['dashboard.activeAccounts']).toBe('2/3')
    expect(statsMap['dashboard.totalTasks']).toBe('2')
    expect(statsMap['dashboard.recentSuccess']).toBe('1')
    expect(statsMap['dashboard.recentFailure']).toBe('1')
    expect(result.logs.value).toHaveLength(2)
    expect(result.upcomingJobs.value).toHaveLength(1)
    expect(result.upcomingJobs.value[0].id).toBe('j1')
    expect(result.activeRuns.value).toHaveLength(1)
    expect(result.failureBreakdown.value.some((x) => x.category === 'timeout')).toBe(true)

    expect(startChainPoll).toHaveBeenCalled()
    expect(MockEventSource.instances.length).toBeGreaterThanOrEqual(1)
    expect(MockEventSource.instances[0].url).toContain('/api/events/sign-history?ticket=tk-1')
    // 长效 JWT 不得再出现在 URL 里
    expect(MockEventSource.instances[0].url).not.toContain('token=tok')

    unmount()
    expect(pollState.stops[0]).toHaveBeenCalled()
  })

  it('does not start polling or SSE if unmounted before initial load resolves', async () => {
    let resolveAccounts!: (v: any) => void
    api.listAccounts.mockImplementationOnce(() => new Promise((resolve) => {
      resolveAccounts = resolve
    }))
    const { unmount } = mountComposable(() => useDashboardData())
    unmount()
    resolveAccounts({ accounts: [] })
    await flushPromises(10)

    expect(startChainPoll).not.toHaveBeenCalled()
    expect(MockEventSource.instances.length).toBe(0)
  })

  it('uses a Dashboard-specific fallback when an initial data source fails', async () => {
    api.getRecentAccountLogs.mockRejectedValueOnce(new Error('logs unavailable'))
    const { result, unmount } = mountComposable(() => useDashboardData())
    try {
      await vi.waitFor(() => expect(result.pageLoading.value).toBe(false))

      expect(notifyApiErrorSpy).toHaveBeenCalledWith(
        expect.any(Error),
        'dashboard.loadFailed',
      )
    } finally {
      unmount()
    }
  })

  it('exposes partial load state while keeping successful dashboard data visible', async () => {
    api.listScheduledJobs.mockRejectedValueOnce(new Error('schedule unavailable'))
    const { result, unmount } = mountComposable(() => useDashboardData())
    try {
      await vi.waitFor(() => expect(result.pageLoading.value).toBe(false))

      expect(result.partialLoad.value).toBe(true)
      expect(result.stats.value.find((s) => s.key === 'dashboard.totalTasks')?.value).toBe('2')

      await pollState.ticks[0]()
      await flushPromises(10)

      expect(result.partialLoad.value).toBe(false)
    } finally {
      unmount()
    }
  })

  it('marks partial load when the shared active-runs refresh reports failure', async () => {
    activeRunsStoreMock.refresh.mockResolvedValueOnce(false)
    const { result, unmount } = mountComposable(() => useDashboardData())
    try {
      await vi.waitFor(() => expect(result.pageLoading.value).toBe(false))

      expect(result.partialLoad.value).toBe(true)
      expect(result.stats.value.find((s) => s.key === 'dashboard.totalTasks')?.value).toBe('2')
    } finally {
      unmount()
    }
  })

  it('has active runs 时不重复调 active-runs 接口（交给 store 4s 轮询）', async () => {
    activeRunsStoreMock.hasAnyActive.value = true
    const { result, unmount } = mountComposable(() => useDashboardData())
    try {
      await vi.waitFor(() => expect(result.pageLoading.value).toBe(false))
      // 有活跃 run：30s 轮询跳过 refresh，接口只在 store 4s 轮询里打
      expect(activeRunsStoreMock.refresh).not.toHaveBeenCalled()
    } finally {
      unmount()
      activeRunsStoreMock.hasAnyActive.value = false
    }
  })

  it('SSE ready/sign_log updates live state and prepends log', async () => {
    const { result, unmount } = mountComposable(() => useDashboardData())
    await vi.waitFor(() => expect(result.pageLoading.value).toBe(false))
    await vi.waitFor(() => expect(MockEventSource.instances.length).toBeGreaterThan(0))

    const es = MockEventSource.instances[0]
    es.emit('ready', {})
    expect(result.liveConnected.value).toBe(true)

    es.emit('sign_log', {
      account_name: 'live',
      task_name: 'live-task',
      success: true,
      message: 'from-sse',
      created_at: `${today}T03:00:00`,
    })
    expect(result.logs.value[0].account).toBe('live')
    expect(result.logs.value[0].text).toBe('from-sse')
    unmount()
  })

  it('SSE error schedules reconnect with backoff', async () => {
    vi.useFakeTimers()
    const { result, unmount } = mountComposable(() => useDashboardData())
    await vi.waitFor(() => expect(result.pageLoading.value).toBe(false))
    await vi.waitFor(() => expect(MockEventSource.instances.length).toBeGreaterThan(0))
    const before = MockEventSource.instances.length

    MockEventSource.instances[0].triggerError()
    expect(result.liveConnected.value).toBe(false)

    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises(10)
    expect(MockEventSource.instances.length).toBeGreaterThan(before)
    unmount()
  })

  it('SSE ticket failure schedules reconnect with backoff and recovers', async () => {
    vi.useFakeTimers()
    api.issueStreamTicket
      .mockRejectedValueOnce(new Error('ticket temporarily failed'))
      .mockResolvedValueOnce({
        ticket: 'tk-retry',
        purpose: 'sign_history_sse',
        expires_in: 60,
      })

    const { result, unmount } = mountComposable(() => useDashboardData())
    await vi.waitFor(() => expect(result.pageLoading.value).toBe(false))
    await flushPromises(10)

    expect(result.liveConnected.value).toBe(false)
    expect(MockEventSource.instances).toHaveLength(0)

    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises(10)

    expect(api.issueStreamTicket).toHaveBeenCalledTimes(2)
    expect(MockEventSource.instances).toHaveLength(1)
    expect(MockEventSource.instances[0].url).toContain('ticket=tk-retry')
    unmount()
  })

  it('does not create an SSE connection after unmount while ticket issuance is pending', async () => {
    let resolveTicket!: (value: { ticket: string; purpose: string; expires_in: number }) => void
    api.issueStreamTicket.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveTicket = resolve
        }),
    )
    const { result, unmount } = mountComposable(() => useDashboardData())
    await vi.waitFor(() => expect(result.pageLoading.value).toBe(false))
    await vi.waitFor(() => expect(api.issueStreamTicket).toHaveBeenCalled())

    unmount()
    resolveTicket({ ticket: 'late-ticket', purpose: 'sign_history_sse', expires_in: 60 })
    await flushPromises(10)

    expect(MockEventSource.instances).toHaveLength(0)
  })

  it('refresh poll tick reloads data without flipping pageLoading', async () => {
    const { result, unmount } = mountComposable(() => useDashboardData())
    await vi.waitFor(() => expect(result.pageLoading.value).toBe(false))
    await vi.waitFor(() => expect(pollState.ticks.length).toBe(1))

    api.listSignTasks.mockResolvedValue([{ name: 't1' }, { name: 't2' }, { name: 't3' }])
    await pollState.ticks[0]()
    await flushPromises(10)

    const tasksStat = result.stats.value.find((s) => s.key === 'dashboard.totalTasks')
    expect(tasksStat?.value).toBe('3')
    expect(result.pageLoading.value).toBe(false)
    unmount()
  })

  it('pauses 30s poll while tab hidden and refreshes immediately on visible', async () => {
    const hiddenDesc = Object.getOwnPropertyDescriptor(Document.prototype, 'hidden')
    const visibilityDesc = Object.getOwnPropertyDescriptor(
      Document.prototype,
      'visibilityState',
    )

    const { result, unmount } = mountComposable(() => useDashboardData())
    await vi.waitFor(() => expect(result.pageLoading.value).toBe(false))
    await vi.waitFor(() => expect(pollState.ticks.length).toBe(1))

    // 隐藏标签页：停止轮询，不再续约
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' })
    document.dispatchEvent(new Event('visibilitychange'))
    expect(pollState.stops[0]).toHaveBeenCalled()

    // 回到前台：立即刷新一次并重建轮询
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' })
    api.listSignTasks.mockResolvedValue([{ name: 't1' }, { name: 't2' }, { name: 't3' }])
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises(10)

    expect(startChainPoll).toHaveBeenCalledTimes(2)
    const tasksStat = result.stats.value.find((s) => s.key === 'dashboard.totalTasks')
    expect(tasksStat?.value).toBe('3')

    if (hiddenDesc) Object.defineProperty(document, 'hidden', hiddenDesc)
    if (visibilityDesc) Object.defineProperty(document, 'visibilityState', visibilityDesc)
    unmount()
  })

  it('parses replica/uninitialized visibility metadata and falls back on legacy responses', async () => {
    // 1. Legacy response without metadata falls back to authoritative
    api.listScheduledJobs.mockResolvedValueOnce({
      jobs: [],
      total: 0,
      timezone: 'UTC',
    })
    const { result, unmount } = mountComposable(() => useDashboardData())
    await vi.waitFor(() => {
      expect(result.pageLoading.value).toBe(false)
    })
    expect(result.scheduleMeta.value).toEqual({
      role: undefined,
      authoritative: true,
      visibilityState: 'authoritative',
    })

    // 2. Replica response marks visibility as replica_unavailable
    api.listScheduledJobs.mockResolvedValueOnce({
      jobs: [],
      total: 0,
      timezone: 'Asia/Shanghai',
      scheduler_role: 'replica',
      scheduler_lock_held: false,
      scheduler_initialized: true,
      authoritative: false,
      visibility_state: 'replica_unavailable',
    })
    await result.reload()
    expect(result.scheduleMeta.value).toEqual({
      role: 'replica',
      authoritative: false,
      visibilityState: 'replica_unavailable',
    })

    // 3. Uninitialized response marks visibility as uninitialized
    api.listScheduledJobs.mockResolvedValueOnce({
      jobs: [],
      total: 0,
      timezone: '',
      scheduler_role: 'primary',
      scheduler_lock_held: true,
      scheduler_initialized: false,
      authoritative: false,
      visibility_state: 'uninitialized',
    })
    await result.reload()
    expect(result.scheduleMeta.value).toEqual({
      role: 'primary',
      authoritative: false,
      visibilityState: 'uninitialized',
    })

    unmount()
  })
})
