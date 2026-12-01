import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { createRealtimeEventStream } from '../lib/realtime-stream'

class FakeEventSource {
  static instances: FakeEventSource[] = []
  url: string
  closed = false
  onopen: ((ev: Event) => void) | null = null
  onmessage: ((ev: MessageEvent) => void) | null = null
  onerror: ((ev: Event) => void) | null = null
  listeners = new Map<string, Array<(ev: Event) => void>>()

  constructor(url: string) {
    this.url = url
    FakeEventSource.instances.push(this)
  }

  addEventListener(type: string, cb: (ev: Event) => void) {
    const arr = this.listeners.get(type) ?? []
    arr.push(cb)
    this.listeners.set(type, arr)
  }

  emitNamed(type: string, data: string) {
    for (const cb of this.listeners.get(type) ?? []) {
      cb(new MessageEvent(type, { data }))
    }
  }

  close() {
    this.closed = true
  }
}

describe('createRealtimeEventStream', () => {
  const origEventSource = globalThis.EventSource

  beforeEach(() => {
    vi.useFakeTimers()
    FakeEventSource.instances = []
    ;(globalThis as unknown as { EventSource: unknown }).EventSource = FakeEventSource
  })

  afterEach(() => {
    ;(globalThis as unknown as { EventSource: unknown }).EventSource = origEventSource
    vi.useRealTimers()
  })

  it('建立连接、接收命名事件并在 dispose 后彻底关闭释放', async () => {
    const onOpen = vi.fn()
    const onHistory = vi.fn()
    const ctrl = createRealtimeEventStream({
      resolveUrl: async () => '/api/events/history?ticket=t1',
      onOpen,
      events: { history: onHistory },
    })

    ctrl.start()
    await vi.runAllTicks()
    await Promise.resolve()

    expect(FakeEventSource.instances).toHaveLength(1)
    const es = FakeEventSource.instances[0]
    expect(es.url).toBe('/api/events/history?ticket=t1')

    es.onopen?.(new Event('open'))
    expect(onOpen).toHaveBeenCalledTimes(1)
    expect(ctrl.isConnected()).toBe(true)

    es.emitNamed('history', '{"ok":true}')
    expect(onHistory).toHaveBeenCalledTimes(1)

    ctrl.dispose()
    expect(es.closed).toBe(true)
    expect(ctrl.isConnected()).toBe(false)
  })

  it('连接异常时按指数退避重连，鉴权失败时中止重连', async () => {
    const onError = vi.fn()
    let calls = 0
    const ctrl = createRealtimeEventStream({
      resolveUrl: async () => {
        calls++
        if (calls === 2) {
          throw Object.assign(new Error('Unauthorized'), { status: 401 })
        }
        return `/api/events/stream?n=${calls}`
      },
      onError,
      isAuthError: (err) => (err as { status?: number })?.status === 401,
      baseRetryMs: 1000,
    })

    ctrl.start()
    await Promise.resolve()
    expect(FakeEventSource.instances).toHaveLength(1)

    // 触发首次断线 -> 1000ms 后重连
    FakeEventSource.instances[0].onerror?.(new Event('error'))
    expect(FakeEventSource.instances[0].closed).toBe(true)

    await vi.advanceTimersByTimeAsync(1000)
    // 第二次 resolveUrl 抛 401，应停止重连
    expect(onError).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(10_000)
    expect(calls).toBe(2)

    ctrl.dispose()
  })

  it('收到 ticket_expired 通知错误并换票重连，收到 auth_error 立即熔断停止重连', async () => {
    const onError = vi.fn()
    let calls = 0
    const ctrl = createRealtimeEventStream({
      resolveUrl: async () => `/api/events/stream?ticket=${++calls}`,
      onError,
      baseRetryMs: 500,
    })

    ctrl.start()
    await Promise.resolve()
    expect(FakeEventSource.instances).toHaveLength(1)

    // ticket_expired -> 回调 onError + 500ms 后重新换票连接
    FakeEventSource.instances[0].emitNamed('ticket_expired', '{}')
    expect(onError).toHaveBeenCalledTimes(1)
    expect(FakeEventSource.instances[0].closed).toBe(true)

    await vi.advanceTimersByTimeAsync(500)
    await Promise.resolve()
    expect(FakeEventSource.instances).toHaveLength(2)

    // auth_error -> 回调 onError + 彻底熔断不再重连
    FakeEventSource.instances[1].emitNamed('auth_error', '{}')
    expect(onError).toHaveBeenCalledTimes(2)
    expect(FakeEventSource.instances[1].closed).toBe(true)

    await vi.advanceTimersByTimeAsync(10_000)
    expect(FakeEventSource.instances).toHaveLength(2)

    ctrl.dispose()
  })
})
