import { getPasskeyStatus } from './api'
import { isWebAuthnSupported } from './webauthn'

/**
 * 通行密钥功能开关是部署级配置，页面生命周期内基本不变。
 * 缓存最近一次成功状态并合并并发请求：弹窗可先用缓存即时渲染选项栏，
 * 同时在后台刷新，避免每次打开个人中心都等待一次网络往返。
 */
let cachedEnabled: boolean | null = null
let inFlight: Promise<boolean> | null = null

/** 同步读取最近一次成功状态；未请求过或当前环境不支持时返回 null。 */
export function peekPasskeyEnabled(): boolean | null {
  if (!isWebAuthnSupported()) return null
  return cachedEnabled
}

/** 刷新状态并写入缓存；失败时抛出，由调用方决定是否保留旧缓存。 */
export function refreshPasskeyStatus(): Promise<boolean> {
  if (!isWebAuthnSupported()) return Promise.resolve(false)
  if (inFlight) return inFlight
  inFlight = getPasskeyStatus()
    .then((status) => {
      cachedEnabled = status.enabled === true
      return cachedEnabled
    })
    .finally(() => {
      inFlight = null
    })
  return inFlight
}

/** 静默预热状态缓存（布局挂载时调用），失败不抛错。 */
export function prefetchPasskeyStatus(): Promise<void> {
  if (!isWebAuthnSupported() || cachedEnabled !== null) return Promise.resolve()
  return refreshPasskeyStatus().then(
    () => undefined,
    () => undefined,
  )
}

/** 测试用：清空模块级缓存，避免用例间相互影响。 */
export function resetPasskeyStatusCacheForTests(): void {
  cachedEnabled = null
  inFlight = null
}
