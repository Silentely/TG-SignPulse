import { describe, expect, it } from 'vitest'
import type { OpenApiPaths, OpenApiSchemas } from '../lib/api'

/**
 * 编译期 OpenAPI 契约守卫：
 * 确保前后端核心接口路径与模型在 `openapi.generated.d.ts` 中持续存在。
 */
type AssertKey<T, K extends keyof T> = K

describe('OpenAPI 契约类型守卫', () => {
  it('核心后端接口路径在 OpenAPI 契约中均有定义', () => {
    const corePaths: Array<AssertKey<OpenApiPaths, '/api/accounts' | '/api/sign-tasks' | '/api/events/ticket' | '/api/plugins'>> = [
      '/api/accounts',
      '/api/sign-tasks',
      '/api/events/ticket',
      '/api/plugins',
    ]
    expect(corePaths).toHaveLength(4)
  })

  it('OpenApiSchemas 类型工具可正常引用', () => {
    const schemaKeys: Array<keyof OpenApiSchemas> = []
    expect(Array.isArray(schemaKeys)).toBe(true)
  })
})
