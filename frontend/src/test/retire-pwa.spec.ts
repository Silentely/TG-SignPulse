import { describe, expect, it, vi } from 'vitest'
import { retireLegacyPwa } from '../lib/retire-pwa'

function flushPromises(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0))
}

describe('retireLegacyPwa', () => {
  it('注销全部旧 Service Worker 并只清理遗留缓存', async () => {
    const unregisterA = vi.fn().mockResolvedValue(true)
    const unregisterB = vi.fn().mockResolvedValue(true)
    let controllerChange: (() => void) | undefined
    const deleteCache = vi.fn().mockResolvedValue(true)
    const serviceWorker = {
      addEventListener: vi.fn((type: 'controllerchange', listener: () => void) => {
        if (type === 'controllerchange') controllerChange = listener
      }),
      getRegistrations: vi
        .fn()
        .mockResolvedValue([{ unregister: unregisterA }, { unregister: unregisterB }]),
    }
    const cacheStorage = {
      keys: vi
        .fn()
        .mockResolvedValue([
          'workbox-precache-v2-https://example.test/',
          'precache-v1',
          'api-cache',
          'unrelated-cache',
        ]),
      delete: deleteCache,
    }
    const reload = vi.fn()

    retireLegacyPwa({ serviceWorker, cacheStorage, reload })
    await flushPromises()

    expect(unregisterA).toHaveBeenCalledTimes(1)
    expect(unregisterB).toHaveBeenCalledTimes(1)
    expect(deleteCache).toHaveBeenCalledTimes(3)
    expect(deleteCache).toHaveBeenCalledWith('workbox-precache-v2-https://example.test/')
    expect(deleteCache).toHaveBeenCalledWith('precache-v1')
    expect(deleteCache).toHaveBeenCalledWith('api-cache')
    expect(deleteCache).not.toHaveBeenCalledWith('unrelated-cache')
    expect(controllerChange).toBeTypeOf('function')

    controllerChange?.()
    controllerChange?.()
    expect(reload).toHaveBeenCalledTimes(1)
  })

  it('注销/清缓存失败时静默降级', async () => {
    const serviceWorker = {
      addEventListener: vi.fn(),
      getRegistrations: vi.fn().mockRejectedValue(new Error('denied')),
    }
    const cacheStorage = {
      keys: vi.fn().mockRejectedValue(new Error('denied')),
      delete: vi.fn().mockResolvedValue(false),
    }

    expect(() => retireLegacyPwa({ serviceWorker, cacheStorage, reload: vi.fn() })).not.toThrow()
    await flushPromises()
  })

  it('无 Service Worker 与 caches 环境时安全返回', () => {
    expect(() => retireLegacyPwa({ serviceWorker: undefined, cacheStorage: undefined })).not.toThrow()
  })
})
