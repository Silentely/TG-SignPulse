import { expect, it, vi } from 'vitest'
import { request } from '../lib/api/core'
import * as accounts from '../lib/api/accounts'

vi.mock('../lib/api/core', () => ({
  request: vi.fn(), requestBlob: vi.fn(), requestFormData: vi.fn(), fetchWithAuth: vi.fn(),
  createRequestAbort: vi.fn(), LONG_TIMEOUT_MS: 600_000, MEDIUM_TIMEOUT_MS: 60_000,
}))

it('encodes cleanup account names and sends an explicitly confirmed request with a stable receipt ID', async () => {
  expect(accounts).toHaveProperty('listAccountCleanupTargets')
  await accounts.listAccountCleanupTargets('token', '测试 account')
  expect(request).toHaveBeenLastCalledWith('/accounts/%E6%B5%8B%E8%AF%95%20account/cleanup/targets', {}, 'token', 60_000)
  const items = [{ account_name: 'alpha', target_id: -100123, operation: 'leave_chat' as const }]
  await accounts.executeAccountCleanup('token', 'request-id', items)
  expect(request).toHaveBeenLastCalledWith('/accounts/cleanup/execute', {
    method: 'POST', body: JSON.stringify({ request_id: 'request-id', confirmed: true, items }),
  }, 'token', 600_000)
  await accounts.getAccountCleanupReceipt('token', 'request-id')
  expect(request).toHaveBeenLastCalledWith('/accounts/cleanup/receipts/request-id', {}, 'token', 60_000)
})
