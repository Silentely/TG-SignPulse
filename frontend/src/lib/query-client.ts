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
