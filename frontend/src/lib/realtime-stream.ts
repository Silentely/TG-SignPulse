/**
 * 统一 SSE (EventSource) 实时传输基座：
 * - 支持异步 URL/ticket 解析（如 stream-tickets）
 * - 指数退避重连（可配置上限，遇 401/鉴权失败自动停止重连）
 * - 监听 document.visibilitychange：切后台暂停重连、回前台自动恢复
 * - dispose() 彻底释放 EventSource、重连定时器与全局事件监听，杜绝泄漏
 */

export interface RealtimeStreamOptions {
  /** 返回要连接的 SSE URL；返回 null/空串表示当前无需连接（如未登录） */
  resolveUrl: () => Promise<string | null> | string | null
  /** 收到默认 message 事件时回调 */
  onMessage?: (event: MessageEvent) => void
  /** 命名事件监听表（如 { history: fn, status: fn }） */
  events?: Record<string, (event: MessageEvent) => void>
  onOpen?: () => void
  onError?: (error: unknown) => void
  /** 判定是否因鉴权失效中止重连 */
  isAuthError?: (error: unknown) => boolean
  /** 退避重连基础间隔（ms），默认 1500 */
  baseRetryMs?: number
  /** 退避重连上限（ms），默认 30000 */
  maxRetryMs?: number
  /** 最大连续重连次数，默认无限（Infinity） */
  maxRetries?: number
  /** 页面切后台时是否暂停自动重连，默认 true */
  pauseWhenHidden?: boolean
}

export interface RealtimeStreamController {
  start: () => void
  stop: () => void
  dispose: () => void
  isConnected: () => boolean
}

export function createRealtimeEventStream(
  options: RealtimeStreamOptions,
): RealtimeStreamController {
  const baseRetryMs = options.baseRetryMs ?? 1500
  const maxRetryMs = options.maxRetryMs ?? 30_000
  const maxRetries = options.maxRetries ?? Number.POSITIVE_INFINITY
  const pauseWhenHidden = options.pauseWhenHidden ?? true

  let source: EventSource | null = null
  let retryTimer: ReturnType<typeof setTimeout> | null = null
  let retryCount = 0
  let active = false
  let disposed = false
  let connected = false
  let connectSeq = 0
  let pausedByVisibility = false

  const clearRetryTimer = () => {
    if (retryTimer !== null) {
      clearTimeout(retryTimer)
      retryTimer = null
    }
  }

  const closeSource = () => {
    if (source) {
      source.close()
      source = null
    }
    connected = false
  }

  const scheduleReconnect = () => {
    if (!active || disposed) return
    if (pauseWhenHidden && typeof document !== 'undefined' && document.hidden) {
      pausedByVisibility = true
      return
    }
    if (retryCount >= maxRetries) {
      active = false
      return
    }
    clearRetryTimer()
    const delay = Math.min(maxRetryMs, baseRetryMs * Math.pow(2, Math.min(retryCount, 6)))
    retryCount++
    retryTimer = setTimeout(() => {
      retryTimer = null
      void openConnection()
    }, delay)
  }

  const openConnection = async () => {
    if (!active || disposed) return
    if (typeof EventSource === 'undefined') return
    const seq = ++connectSeq
    closeSource()
    clearRetryTimer()

    let url: string | null
    try {
      url = await options.resolveUrl()
    } catch (err: unknown) {
      if (seq !== connectSeq || !active || disposed) return
      options.onError?.(err)
      if (options.isAuthError?.(err)) {
        active = false
        return
      }
      scheduleReconnect()
      return
    }

    if (seq !== connectSeq || !active || disposed) return
    if (!url) {
      // resolveUrl 明确返回空（如当前已无有效登录态），停止连接直到下次显式 start()
      active = false
      return
    }

    const es = new EventSource(url)
    source = es

    es.onopen = () => {
      if (seq !== connectSeq || disposed) return
      connected = true
      retryCount = 0
      options.onOpen?.()
    }

    if (options.onMessage) {
      es.onmessage = (ev) => {
        if (seq !== connectSeq || disposed) return
        options.onMessage?.(ev)
      }
    }

    if (options.events) {
      for (const [eventName, handler] of Object.entries(options.events)) {
        es.addEventListener(eventName, (ev) => {
          if (seq !== connectSeq || disposed) return
          handler(ev as MessageEvent)
        })
      }
    }

    // 显式服务端鉴权/票据事件：auth_error 立即熔断停止重连；ticket_expired 立即换票重连
    es.addEventListener('auth_error', (ev) => {
      if (seq !== connectSeq || disposed) return
      connected = false
      active = false
      options.onError?.(ev)
      closeSource()
      clearRetryTimer()
    })

    es.addEventListener('ticket_expired', (ev) => {
      if (seq !== connectSeq || disposed) return
      connected = false
      options.onError?.(ev)
      closeSource()
      scheduleReconnect()
    })

    // 注：浏览器原生 EventSource.onerror 不暴露 HTTP 状态码（无法直接区分 401 与网络抖动），
    // 因此通过重连时重新调用 resolveUrl() 换取短期票据来触发 isAuthError() 401 熔断。
    es.onerror = (ev) => {
      if (seq !== connectSeq || disposed) return
      connected = false
      options.onError?.(ev)
      closeSource()
      scheduleReconnect()
    }
  }

  const onVisibilityChange = () => {
    if (disposed || !active || !pauseWhenHidden) return
    if (typeof document === 'undefined') return
    if (!document.hidden && pausedByVisibility) {
      pausedByVisibility = false
      retryCount = 0
      void openConnection()
    }
  }

  let visibilityBound = false
  const bindVisibility = () => {
    if (!pauseWhenHidden || visibilityBound || typeof document === 'undefined') return
    document.addEventListener('visibilitychange', onVisibilityChange)
    visibilityBound = true
  }
  const unbindVisibility = () => {
    if (!visibilityBound || typeof document === 'undefined') return
    document.removeEventListener('visibilitychange', onVisibilityChange)
    visibilityBound = false
  }

  const start = () => {
    if (disposed) return
    active = true
    pausedByVisibility = false
    retryCount = 0
    bindVisibility()
    void openConnection()
  }

  const stop = () => {
    active = false
    pausedByVisibility = false
    connectSeq++
    clearRetryTimer()
    closeSource()
  }

  const dispose = () => {
    disposed = true
    stop()
    unbindVisibility()
  }

  return {
    start,
    stop,
    dispose,
    isConnected: () => connected,
  }
}
