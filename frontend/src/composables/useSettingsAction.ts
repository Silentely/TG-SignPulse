/**
 * 设置页通用动作封装：统一 loading 开关、登录态守卫、try/catch 与 toast 提示。
 */
import type { Ref } from 'vue'
import { withToken } from '../lib/api/core'
import { resolveApiErrorMessage } from '../lib/notify'
import { useToast } from './useToast'

export interface SettingActionOptions {
  loading?: Ref<boolean>
  fallbackErrorKey: string
  /** 为 true 时依赖已登录 token（未登录直接短路返回 undefined）；默认 false */
  requireToken?: boolean
  /** 异常捕获后的额外清理逻辑 */
  onError?: (err: unknown) => void
  /** 是否在 toast 提示后继续抛出异常 */
  rethrow?: boolean
}

export function useSettingsAction() {
  const toast = useToast()

  const notifySuccess = (msg: string) => toast.success(msg)
  const notifyError = (msg: string) => toast.error(msg)

  const execute = async <T>(
    opts: SettingActionOptions,
    fn: (token: string) => Promise<T>,
    token: string,
  ): Promise<T | undefined> => {
    if (opts.loading) opts.loading.value = true
    try {
      return await fn(token)
    } catch (e: unknown) {
      opts.onError?.(e)
      notifyError(resolveApiErrorMessage(e, opts.fallbackErrorKey))
      if (opts.rethrow) throw e
      return undefined
    } finally {
      if (opts.loading) opts.loading.value = false
    }
  }

  function runSettingAction<T>(
    opts: SettingActionOptions & { rethrow: true; requireToken?: false },
    fn: (token: string) => Promise<T>,
  ): Promise<T>
  function runSettingAction<T>(
    opts: SettingActionOptions,
    fn: (token: string) => Promise<T>,
  ): Promise<T | undefined>
  function runSettingAction<T>(
    opts: SettingActionOptions,
    fn: (token: string) => Promise<T>,
  ): Promise<T | undefined> {
    if (opts.requireToken) {
      return Promise.resolve(withToken((token) => execute(opts, fn, token)))
    }
    return execute(opts, fn, '')
  }

  return {
    toast,
    notifySuccess,
    notifyError,
    runSettingAction,
  }
}
