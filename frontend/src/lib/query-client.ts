import { QueryClient } from '@tanstack/vue-query'
import type { ApiError } from './types'

/**
 * 全局 Server State QueryClient 单例。
 * - 默认 staleTime 15s：切页返回优先命中内存缓存，消除重复全量请求
 * - 4xx 客户端错误不重试；网络抖动/5xx 最多重试 1 次
 * - 登出/清 token 时由 authStore.clearToken() 统一调用 queryClient.clear()
 */
export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 15_000,
      gcTime: 5 * 60_000,
      refetchOnWindowFocus: false,
      retry: (failureCount, error) => {
        const status = (error as ApiError | undefined)?.status
        if (typeof status === 'number' && status >= 400 && status < 500) {
          return false
        }
        return failureCount < 1
      },
    },
    mutations: {
      retry: false,
    },
  },
})

/**
 * 强刷查询辅助：始终发起新请求并同步写入 QueryCache。
 * - 若同 key 已有在途请求，直接发起新请求并 setQueryData，避免 removeQueries 取消旧请求导致调用方收到 CancelledError；
 * - 若同 key 仅存在已完成旧缓存，先移除再 fetchQuery，避免系统时钟回拨或同毫秒时间戳误命中旧缓存。
 */
export async function fetchFreshQuery<T>(
  queryKey: readonly unknown[],
  queryFn: () => Promise<T>,
): Promise<T> {
  const existing = queryClient.getQueryCache().find({ queryKey, exact: true })
  if (existing?.state.fetchStatus === 'fetching') {
    const data = await queryFn()
    queryClient.setQueryData(queryKey, data)
    return data
  }
  queryClient.removeQueries({ queryKey, exact: true })
  return queryClient.fetchQuery({
    queryKey,
    staleTime: 0,
    retry: false,
    queryFn,
  })
}

export function invalidateQueryDomain(queryKey: readonly unknown[]): Promise<void> {
  return queryClient.invalidateQueries({ queryKey })
}
