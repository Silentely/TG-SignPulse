export interface PwaServiceWorkerLike {
  addEventListener(type: 'controllerchange', listener: () => void): void
  getRegistrations(): Promise<readonly Pick<ServiceWorkerRegistration, 'unregister'>[]>
}

export interface PwaCacheStorageLike {
  keys(): Promise<readonly string[]>
  delete(cacheName: string): Promise<boolean>
}

export interface RetireLegacyPwaDeps {
  serviceWorker?: PwaServiceWorkerLike
  cacheStorage?: PwaCacheStorageLike
  reload?: () => void
}

const LEGACY_CACHE_PATTERN = /workbox|precache|api-cache/i

/**
 * 主动退场旧 PWA 缓存：注销遗留 Service Worker、清理旧 workbox/precache/API 缓存，
 * 并在旧 controller 切换后只 reload 一次，避免升级后继续渲染旧前端资源。
 */
export function retireLegacyPwa(deps: RetireLegacyPwaDeps = {}): void {
  const serviceWorker =
    deps.serviceWorker ??
    (typeof navigator !== 'undefined' && 'serviceWorker' in navigator
      ? navigator.serviceWorker
      : undefined)
  const cacheStorage =
    deps.cacheStorage ?? (typeof caches !== 'undefined' ? caches : undefined)
  const reload = deps.reload ?? (() => window.location.reload())

  if (serviceWorker) {
    let reloading = false
    serviceWorker.addEventListener('controllerchange', () => {
      if (reloading) return
      reloading = true
      reload()
    })
    serviceWorker
      .getRegistrations()
      .then((registrations) => {
        registrations.forEach((registration) => {
          registration.unregister().catch(() => {})
        })
      })
      .catch(() => {})
  }

  if (cacheStorage) {
    cacheStorage
      .keys()
      .then((keys) => {
        keys
          .filter((key) => LEGACY_CACHE_PATTERN.test(key))
          .forEach((key) => {
            cacheStorage.delete(key).catch(() => {})
          })
      })
      .catch(() => {})
  }
}
