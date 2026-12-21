import { afterEach, expect, it, vi } from 'vitest'
import {
  cancelDebugSession,
  createDebugSession,
  editDebugActions,
  exportDebugSession,
  getDebugSession,
  resolveDebugStep,
  stepDebugSession,
} from '../lib/api/debug-sessions'
import type { OpenApiPaths } from '../lib/api/openapi-types'

afterEach(() => vi.unstubAllGlobals())

it('发送版本化调试请求，并编码会话路径', async () => {
  const fetch = vi.fn(async () => Response.json({ id: 'a/b' }))
  vi.stubGlobal('fetch', fetch)

  const create = { account_name: 'a', chat_id: 123, actions: [{ action: 1, text: '/start' }] }
  const edit = { version: 2, actions: [...create.actions, { action: 'DELAY' as const, delay_seconds: 2 }] }
  const step = { version: 3, confirm_side_effects: true }
  const resolve = { version: 4, disposition: 'applied' as const }
  const cancel = { version: 5 }
  await createDebugSession(create)
  await getDebugSession('a/b')
  await editDebugActions('a/b', edit)
  await stepDebugSession('a/b', step)
  await resolveDebugStep('a/b', resolve)
  await exportDebugSession('a/b')
  await cancelDebugSession('a/b', cancel)

  const base = '/api/debug-sessions' satisfies keyof OpenApiPaths
  const session = `${base}/a%2Fb`
  expect(fetch.mock.calls.map((args) => {
    const [url, init] = args as unknown as [string, RequestInit]
    return [url, init.method ?? 'GET', init.body ? JSON.parse(String(init.body)) : undefined]
  })).toEqual([
    [base, 'POST', create],
    [session, 'GET', undefined],
    [`${session}/actions`, 'PUT', edit],
    [`${session}/step`, 'POST', step],
    [`${session}/resolve`, 'POST', resolve],
    [`${session}/export`, 'GET', undefined],
    [`${session}/cancel`, 'POST', cancel],
  ])
})
