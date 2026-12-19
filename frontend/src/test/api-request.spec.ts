import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useAuthStore } from '../stores/auth'

// mock fetch
const mockFetch = vi.fn()
vi.stubGlobal('fetch', mockFetch)

const jsonResponse = (body: unknown, status: number) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })

async function importApi() {
  return import('../lib/api')
}

describe('api.request - 401 处理', () => {
  beforeEach(async () => {
    localStorage.clear()
    setActivePinia(createPinia())
    mockFetch.mockReset()
    const core = await import('../lib/api/core')
    core.resetAuthRedirectGateForTests()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('401 响应时清除 token 并跳转', async () => {
    const store = useAuthStore()
    store.setToken('expired-token')

    mockFetch.mockResolvedValueOnce(jsonResponse({ detail: 'Unauthorized' }, 401))

    const api = await importApi()
    await expect(api.listAccounts('expired-token')).rejects.toThrow('Unauthorized')

    expect(store.token).toBeNull()
    expect(window.location.href).toContain('/')
  })

  it('通行密钥公开接口不附带令牌，断言被拒绝时保留会话', async () => {
    const store = useAuthStore()
    store.setToken('existing-token')
    mockFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true }, 200))
      .mockResolvedValueOnce(jsonResponse({ ceremony_id: 'login-id', options: {} }, 200))
      .mockResolvedValueOnce(jsonResponse({ detail: 'PASSKEY_INVALID' }, 401))
    const api = await importApi()
    await api.getPasskeyStatus()
    await api.loginPasskeyOptions()
    await expect(api.verifyPasskeyLogin({
      ceremony_id: 'login-id',
      credential: {
        id: 'id', rawId: 'id', type: 'public-key',
        response: { clientDataJSON: 'data', authenticatorData: 'data', signature: 'data', userHandle: null },
      },
    })).rejects.toMatchObject({ status: 401, message: 'PASSKEY_INVALID' })
    expect(mockFetch.mock.calls.map(([url]) => url)).toEqual([
      '/api/auth/passkey/status', '/api/auth/passkey/options', '/api/auth/passkey/verify',
    ])
    for (const [, options] of mockFetch.mock.calls) {
      expect(options.headers).not.toHaveProperty('Authorization')
    }
    expect(store.token).toBe('existing-token')
  })

  it('通行密钥业务拒绝可重试，令牌失效仍会清除会话', async () => {
    const store = useAuthStore()
    store.setToken('existing-token')
    mockFetch
      .mockResolvedValueOnce(jsonResponse({ detail: 'PASSKEY_INVALID' }, 401))
      .mockResolvedValueOnce(jsonResponse({ detail: 'Unauthorized' }, 401))
    const api = await importApi()
    await expect(api.revokePasskey(1, { password: 'test-password' }, 'existing-token'))
      .rejects.toMatchObject({ status: 401, message: 'PASSKEY_INVALID' })
    expect(store.token).toBe('existing-token')
    await expect(api.listPasskeys('existing-token')).rejects.toThrow('Unauthorized')
    expect(store.token).toBeNull()
  })

  it('成功撤销的 204 在浏览器暴露空流时仍正常结束', async () => {
    const response = new Response(null, { status: 204 })
    Object.defineProperty(response, 'body', {
      value: new ReadableStream({ start: controller => controller.close() }),
    })
    mockFetch.mockResolvedValueOnce(response)

    const api = await importApi()
    await expect(api.revokePasskey(1, { password: 'test-password' }, 'existing-token'))
      .resolves.toBeUndefined()
  })

  it('并发多个 401 只触发一次跳转闸门', async () => {
    const store = useAuthStore()
    store.setToken('expired-token')
    mockFetch
      .mockResolvedValueOnce(jsonResponse({ detail: 'Unauthorized' }, 401))
      .mockResolvedValueOnce(jsonResponse({ detail: 'Unauthorized' }, 401))
      .mockResolvedValueOnce(jsonResponse({ detail: 'Unauthorized' }, 401))

    const clearSpy = vi.spyOn(store, 'clearToken')
    const api = await importApi()
    const results = await Promise.allSettled([
      api.listAccounts('expired-token'),
      api.listAccounts('expired-token'),
      api.listAccounts('expired-token'),
    ])
    expect(results.every((r) => r.status === 'rejected')).toBe(true)
    expect(store.token).toBeNull()
    // 闸门保证 clearToken 只执行一次，避免批量头像 401 风暴
    expect(clearSpy).toHaveBeenCalledTimes(1)
  })

  it('401 不匹配当前 token 时不清除', async () => {
    const store = useAuthStore()
    store.setToken('current-token')

    mockFetch.mockResolvedValueOnce(jsonResponse({ detail: 'Unauthorized' }, 401))

    const api = await importApi()
    await expect(api.listAccounts('old-token')).rejects.toThrow('Unauthorized')

    // token 未被清除（请求中的 token 与 store 不一致）
    expect(store.token).toBe('current-token')
  })

  it('非 401 错误不触发清除', async () => {
    const store = useAuthStore()
    store.setToken('valid-token')

    mockFetch.mockResolvedValueOnce(jsonResponse({ detail: 'Server Error' }, 500))

    const api = await importApi()
    await expect(api.listAccounts('valid-token')).rejects.toThrow('Server Error')

    expect(store.token).toBe('valid-token')
  })

  it('FastAPI 校验错误格式正确提取 msg', async () => {
    const store = useAuthStore()
    store.setToken('valid-token')

    mockFetch.mockResolvedValueOnce(
      jsonResponse(
        {
          detail: [
            { loc: ['body', 'name'], msg: 'field required', type: 'value_error.missing' },
          ],
        },
        422,
      ),
    )

    const api = await importApi()
    await expect(api.createSignTask('valid-token', {} as never)).rejects.toThrow('field required')
  })

  it('非 JSON 错误响应使用文本', async () => {
    const store = useAuthStore()
    store.setToken('valid-token')

    mockFetch.mockResolvedValueOnce(
      new Response('Service Unavailable', {
        status: 503,
        headers: { 'Content-Type': 'text/plain' },
      }),
    )

    const api = await importApi()
    await expect(api.listAccounts('valid-token')).rejects.toThrow('Service Unavailable')
  })

  it('错误响应携带 status 和 code', async () => {
    const store = useAuthStore()
    store.setToken('valid-token')

    mockFetch.mockResolvedValueOnce(
      jsonResponse({ detail: 'Forbidden', code: 'INSUFFICIENT_PERMISSIONS' }, 403),
    )

    const api = await importApi()
    try {
      await api.listAccounts('valid-token')
    } catch (e: unknown) {
      const err = e as { status?: number; code?: string }
      expect(err.status).toBe(403)
      expect(err.code).toBe('INSUFFICIENT_PERMISSIONS')
    }
  })

  it('错误响应正文读取失败时仍保留 401 状态并清除匹配 token', async () => {
    const store = useAuthStore()
    store.setToken('expired-token')

    mockFetch.mockResolvedValueOnce(
      new Response(
        new ReadableStream({
          start(controller) {
            controller.error(new Error('stream failed'))
          },
        }),
        { status: 401 },
      ),
    )

    const api = await importApi()
    try {
      await api.listAccounts('expired-token')
      throw new Error('expected request to fail')
    } catch (e: unknown) {
      const err = e as { message?: string; status?: number }
      expect(err.message).toBe('Request failed (401)')
      expect(err.status).toBe(401)
    }
    expect(store.token).toBeNull()
  })

  it('完整备份使用长超时，不受 30 秒默认限制', async () => {
    vi.useFakeTimers()
    mockFetch.mockImplementationOnce((_url, options: RequestInit) =>
      new Promise<Response>((resolve, reject) => {
        const timer = setTimeout(() => {
          resolve(jsonResponse({ success: true, filename: 'backup.tar.gz' }, 200))
        }, 31_000)
        options.signal?.addEventListener(
          'abort',
          () => {
            clearTimeout(timer)
            reject(new DOMException('Aborted', 'AbortError'))
          },
          { once: true },
        )
      }),
    )

    const api = await importApi()
    await Promise.all([
      expect(api.exportBackupArchive('valid-token')).resolves.toMatchObject({
        mode: 'webdav',
        filename: 'backup.tar.gz',
      }),
      vi.advanceTimersByTimeAsync(31_000),
    ])
  })

  it('WebDAV 备份下载使用长超时，不受 30 秒默认限制', async () => {
    vi.useFakeTimers()
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const createObjectUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:backup')
    const revokeObjectUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    mockFetch.mockImplementationOnce((_url, options: RequestInit) =>
      new Promise<Response>((resolve, reject) => {
        const timer = setTimeout(() => {
          resolve(
            new Response('backup', {
              status: 200,
              headers: { 'Content-Disposition': 'attachment; filename="remote.tar.gz"' },
            }),
          )
        }, 31_000)
        options.signal?.addEventListener(
          'abort',
          () => {
            clearTimeout(timer)
            reject(new DOMException('Aborted', 'AbortError'))
          },
          { once: true },
        )
      }),
    )

    const api = await importApi()
    await Promise.all([
      expect(api.downloadWebdavBackup('valid-token', 'remote.tar.gz')).resolves.toEqual({
        filename: 'remote.tar.gz',
      }),
      vi.advanceTimersByTimeAsync(31_000),
    ])
    expect(click).toHaveBeenCalledOnce()
    expect(createObjectUrl).toHaveBeenCalledOnce()
    // revokeObjectURL 延迟到宏任务执行（避免 Firefox 下载未开始即回收对象 URL）
    await vi.runAllTimersAsync()
    expect(revokeObjectUrl).toHaveBeenCalledWith('blob:backup')
  })

  it('全量配置导出使用长超时', async () => {
    vi.useFakeTimers()
    mockFetch.mockImplementationOnce((_url, options: RequestInit) =>
      new Promise<Response>((resolve, reject) => {
        const timer = setTimeout(() => {
          resolve(new Response('{"signs":{}}', { status: 200 }))
        }, 31_000)
        options.signal?.addEventListener(
          'abort',
          () => {
            clearTimeout(timer)
            reject(new DOMException('Aborted', 'AbortError'))
          },
          { once: true },
        )
      }),
    )

    const api = await importApi()
    await Promise.all([
      expect(api.exportAllConfigs('valid-token')).resolves.toContain('signs'),
      vi.advanceTimersByTimeAsync(31_000),
    ])
  })

  it('默认请求在 30 秒后标记 NETWORK_TIMEOUT', async () => {
    vi.useFakeTimers()
    mockFetch.mockImplementationOnce((_url, options: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        options.signal?.addEventListener(
          'abort',
          () => reject(new DOMException('Aborted', 'AbortError')),
          { once: true },
        )
      }),
    )

    const api = await importApi()
    // 显式 catch，避免 fake timer 推进时出现 unhandled rejection
    let caught: unknown
    const pending = api.listAccounts('valid-token').then(
      () => {
        throw new Error('expected NETWORK_TIMEOUT')
      },
      (e: unknown) => {
        caught = e
      },
    )
    await Promise.all([pending, vi.advanceTimersByTimeAsync(30_000)])
    expect(caught).toMatchObject({
      message: 'NETWORK_TIMEOUT',
      code: 'NETWORK_TIMEOUT',
      status: 0,
    })
  })

  it('外部 AbortSignal 取消标记为 NETWORK_ABORTED 而非超时', async () => {
    const controller = new AbortController()
    mockFetch.mockImplementationOnce((_url, options: RequestInit) =>
      new Promise<Response>((_resolve, reject) => {
        options.signal?.addEventListener(
          'abort',
          () => reject(new DOMException('Aborted', 'AbortError')),
          { once: true },
        )
      }),
    )

    const core = await import('../lib/api/core')
    let caught: unknown
    const pending = core
      .request('/accounts', { signal: controller.signal }, 'valid-token')
      .then(
        () => {
          throw new Error('expected NETWORK_ABORTED')
        },
        (e: unknown) => {
          caught = e
        },
      )
    controller.abort()
    await pending
    expect(caught).toMatchObject({
      message: 'NETWORK_ABORTED',
      code: 'NETWORK_ABORTED',
      status: 0,
    })
  })
})

  it('响应体读取期间的总超时仍然生效并归一化为 NETWORK_TIMEOUT', async () => {
    vi.useFakeTimers()
    // headers 立即到达，但 body 一直不结束：超时必须在 body 读取阶段继续约束
    mockFetch.mockImplementationOnce((_url, options: RequestInit) =>
      Promise.resolve(
        new Response(
          new ReadableStream({
            start(controller) {
              controller.enqueue(new TextEncoder().encode('{"accounts":[]'))
              // 仅当 abort 仍与请求信号相连时才会中断 body 读取
              options.signal?.addEventListener(
                'abort',
                () => controller.error(new DOMException('Aborted', 'AbortError')),
                { once: true },
              )
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      ),
    )

    const api = await importApi()
    let caught: unknown
    const pending = api.listAccounts('valid-token').then(
      () => {
        throw new Error('expected NETWORK_TIMEOUT')
      },
      (e: unknown) => {
        caught = e
      },
    )
    await Promise.all([pending, vi.advanceTimersByTimeAsync(30_000)])
    expect(caught).toMatchObject({
      message: 'NETWORK_TIMEOUT',
      code: 'NETWORK_TIMEOUT',
    })
  })

  it('响应体读取期间的外部取消归一化为 NETWORK_ABORTED', async () => {
    const controller = new AbortController()
    mockFetch.mockImplementationOnce((_url, options: RequestInit) =>
      Promise.resolve(
        new Response(
          new ReadableStream({
            start(c) {
              c.enqueue(new TextEncoder().encode('{"accounts":[]'))
              options.signal?.addEventListener(
                'abort',
                () => c.error(new DOMException('Aborted', 'AbortError')),
                { once: true },
              )
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      ),
    )

    const core = await import('../lib/api/core')
    let caught: unknown
    const pending = core
      .request('/accounts', { signal: controller.signal }, 'valid-token')
      .then(
        () => {
          throw new Error('expected NETWORK_ABORTED')
        },
        (e: unknown) => {
          caught = e
        },
      )
    await Promise.resolve()
    await Promise.resolve()
    controller.abort()
    await pending

    expect(caught).toMatchObject({
      message: 'NETWORK_ABORTED',
      code: 'NETWORK_ABORTED',
    })
  })

  it('未显式传 token 时自动注入当前令牌，公开登录路径跳过，传 null 时显式清除已有 Authorization 头', async () => {
    const authStore = useAuthStore()
    authStore.setToken('auto-tok-123')

    const seenHeaders: Array<Record<string, string>> = []
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((_url: string, init?: RequestInit) => {
        seenHeaders.push({ ...(init?.headers as Record<string, string>) })
        return Promise.resolve(
          new Response(JSON.stringify({ ok: true }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          }),
        )
      }),
    )

    const core = await import('../lib/api/core')

    // 1. 常规业务路径未传 token -> 自动注入
    await core.request('/accounts')
    expect(seenHeaders[0].Authorization).toBe('Bearer auto-tok-123')

    // 2. 精确公开登录路径 -> 不注入
    await core.request('/auth/login?from=web', { method: 'POST' })
    expect(seenHeaders[1].Authorization).toBeUndefined()

    // 3. 相似非公开路径（避免 startsWith 误判）-> 仍注入
    await core.request('/auth/login-extra')
    expect(seenHeaders[2].Authorization).toBe('Bearer auto-tok-123')

    // 4. 显式传 null -> 删除已有 Authorization 头
    await core.fetchWithAuth('/accounts', { Authorization: 'Bearer stale' }, {}, null)
    expect(seenHeaders[3].Authorization).toBeUndefined()
  })
