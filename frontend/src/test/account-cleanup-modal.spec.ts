import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import type { Ref } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import i18n, { loadLocaleMessages, type SupportedLocale } from '../i18n'
import AccountCleanupModal from '../components/accounts/AccountCleanupModal.vue'
import { executeAccountCleanup, getAccountCleanupReceipt, listAccountCleanupTargets } from '../lib/api/accounts'
import { useAuthStore } from '../stores/auth'

vi.mock('../lib/api/accounts', () => ({
  listAccountCleanupTargets: vi.fn(), executeAccountCleanup: vi.fn(), getAccountCleanupReceipt: vi.fn(),
}))

const cleanupText = (key: string) => i18n.global.t(`accounts.cleanup.${key}`)
const button = (wrapper: ReturnType<typeof createWrapper>, key: string) => wrapper.findAll('button').find(item => item.text() === cleanupText(key))!
const recoveryKey = 'tg-signer-account-cleanup-receipt'
const createWrapper = (isOpen = true) => mount(AccountCleanupModal, {
  props: { isOpen, accountNames: ['alpha', 'beta'] },
  global: {
    plugins: [i18n],
    stubs: { Modal: { template: '<section><slot /><slot name="footer" /></section>' } },
  },
})

beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().setToken('token')
  sessionStorage.clear()
  vi.mocked(listAccountCleanupTargets).mockImplementation(async (name) => ({ targets: [{
    id: name === 'alpha' ? -100123 : 456,
    title: name === 'alpha' ? '私有测试群' : 'Example Bot',
    type: name === 'alpha' ? 'supergroup' : 'bot',
    operation: name === 'alpha' ? 'leave_chat' : 'block_user',
  }] }))
})

async function selectTargets(wrapper: ReturnType<typeof createWrapper>) {
  await wrapper.get('input[aria-label="alpha"]').setValue(true)
  await wrapper.get('input[aria-label="beta"]').setValue(true)
  await button(wrapper, 'loadTargets').trigger('click')
  await flushPromises()
  for (const checkbox of wrapper.findAll('input[type="checkbox"]')) await checkbox.setValue(true)
  await button(wrapper, 'review').trigger('click')
}

describe('account cleanup confirmation and receipts', () => {
  it('stores only the UUID before posting and restores the original receipt on opening after reload', async () => {
    let savedAtPost: string | null = null
    vi.mocked(executeAccountCleanup).mockImplementation(async (requestId) => {
      savedAtPost = sessionStorage.getItem(recoveryKey)
      return { request_id: requestId, results: [] }
    })
    const wrapper = createWrapper()
    await selectTargets(wrapper)
    await wrapper.get('input[data-testid="cleanup-confirm"]').setValue(true)
    await button(wrapper, 'execute').trigger('click')
    await flushPromises()
    const requestId = vi.mocked(executeAccountCleanup).mock.calls[0]![0]
    expect(savedAtPost).toBe(requestId)
    expect(sessionStorage.length).toBe(1)
    wrapper.unmount()

    vi.mocked(getAccountCleanupReceipt).mockResolvedValue({ request_id: requestId, results: [
      { account_name: 'alpha', target_id: -100123, operation: 'leave_chat', status: 'success', code: 'OK', message: '已退出' },
    ] })
    const restored = createWrapper(false)
    expect(getAccountCleanupReceipt).not.toHaveBeenCalled()
    await restored.setProps({ isOpen: true })
    await flushPromises()
    expect(getAccountCleanupReceipt).toHaveBeenCalledWith(requestId)
    expect(executeAccountCleanup).toHaveBeenCalledTimes(1)
    expect(restored.text()).toContain(cleanupText('resultMessages.leave_chat'))
    await button(restored, 'newSelection').trigger('click')
    expect(sessionStorage.getItem(recoveryKey)).toBeNull()
    restored.unmount()
  })

  it('requires manual verification before forgetting an unavailable receipt locally', async () => {
    const requestId = 'be727739-5af8-4e89-b5a8-0e09d7e1050f'
    sessionStorage.setItem(recoveryKey, requestId)
    vi.mocked(getAccountCleanupReceipt).mockRejectedValue(Object.assign(new Error('Receipt not found'), { status: 404 }))
    const restored = createWrapper()
    await flushPromises()
    expect(getAccountCleanupReceipt).toHaveBeenCalledWith(requestId)
    expect(restored.text()).toContain(requestId)
    expect(restored.text()).toContain(cleanupText('uncertain'))
    expect(restored.text()).toContain(cleanupText('clearRecoveryDescription'))
    expect(button(restored, 'clearRecovery').attributes('disabled')).toBeDefined()
    await restored.get('input[data-testid="cleanup-recovery-confirm"]').setValue(true)
    await button(restored, 'clearRecovery').trigger('click')
    expect(sessionStorage.getItem(recoveryKey)).toBeNull()
    expect(executeAccountCleanup).not.toHaveBeenCalled()
    expect(restored.text()).toContain(cleanupText('selectAccounts'))
    restored.unmount()
  })

  it('generates a cryptographically random UUID v4 on HTTP origins without randomUUID', async () => {
    const getRandomValues = vi.fn((bytes: Uint8Array) => bytes.fill(0xff))
    vi.stubGlobal('crypto', { getRandomValues })
    vi.mocked(executeAccountCleanup).mockResolvedValue({ request_id: 'receipt', results: [] })
    const wrapper = createWrapper()
    try {
      await selectTargets(wrapper)
      await wrapper.get('input[data-testid="cleanup-confirm"]').setValue(true)
      await button(wrapper, 'execute').trigger('click')
      await flushPromises()
      expect(getRandomValues).toHaveBeenCalledTimes(1)
      expect(executeAccountCleanup).toHaveBeenCalledWith('ffffffff-ffff-4fff-bfff-ffffffffffff', expect.any(Array))
    } finally {
      wrapper.unmount()
      vi.unstubAllGlobals()
    }
  })

  it('explains the 100-target batch limit and requires reducing the selection before confirmation', async () => {
    vi.mocked(listAccountCleanupTargets).mockResolvedValue({ targets: Array.from({ length: 101 }, (_, index) => ({
      id: index + 1, title: `Bot ${index}`, type: 'bot' as const, operation: 'block_user' as const,
    })) })
    const wrapper = createWrapper()
    await wrapper.get('input[aria-label="alpha"]').setValue(true)
    await button(wrapper, 'loadTargets').trigger('click')
    await flushPromises()
    for (const checkbox of wrapper.findAll('input[type="checkbox"]')) await checkbox.setValue(true)
    expect(button(wrapper, 'review').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[role="alert"]').text()).toContain('100')
    await wrapper.findAll('input[type="checkbox"]')[100]!.setValue(false)
    expect(button(wrapper, 'review').attributes('disabled')).toBeUndefined()
    expect(executeAccountCleanup).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it.each([400, 422])('returns a rejected HTTP %s request to target selection for correction', async (status) => {
    vi.mocked(executeAccountCleanup).mockRejectedValue(Object.assign(new Error('Invalid cleanup selection'), { status }))
    const wrapper = createWrapper()
    await selectTargets(wrapper)
    await wrapper.get('input[data-testid="cleanup-confirm"]').setValue(true)
    await button(wrapper, 'execute').trigger('click')
    await flushPromises()
    expect(getAccountCleanupReceipt).not.toHaveBeenCalled()
    expect(sessionStorage.getItem(recoveryKey)).toBeNull()
    expect(wrapper.get('[role="alert"]').text()).toContain(cleanupText('requestRejected'))
    expect(button(wrapper, 'review').exists()).toBe(true)
    expect(wrapper.text()).not.toContain(cleanupText('uncertain'))
    await button(wrapper, 'review').trigger('click')
    expect(button(wrapper, 'execute').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it.each([409, 500])('keeps HTTP %s execution errors uncertain and queries the original receipt', async (status) => {
    vi.mocked(executeAccountCleanup).mockRejectedValue(Object.assign(new Error('Execution failed'), { status }))
    vi.mocked(getAccountCleanupReceipt).mockRejectedValue(new Error('offline'))
    const wrapper = createWrapper()
    await selectTargets(wrapper)
    await wrapper.get('input[data-testid="cleanup-confirm"]').setValue(true)
    await button(wrapper, 'execute').trigger('click')
    await flushPromises()
    const requestId = vi.mocked(executeAccountCleanup).mock.calls[0]![0]
    expect(getAccountCleanupReceipt).toHaveBeenCalledWith(requestId)
    expect(wrapper.text()).toContain(cleanupText('uncertain'))
    expect(executeAccountCleanup).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('requires named account and target confirmation, then reports partial failure per account', async () => {
    vi.mocked(executeAccountCleanup).mockResolvedValue({ request_id: 'receipt', results: [
      { account_name: 'alpha', target_id: -100123, operation: 'leave_chat', status: 'success', code: 'OK', message: '已退出' },
      { account_name: 'beta', target_id: 456, operation: 'block_user', status: 'failed', code: 'FORBIDDEN', message: '没有权限' },
    ] })
    const wrapper = createWrapper()
    expect(button(wrapper, 'loadTargets').attributes('disabled')).toBeDefined()
    await selectTargets(wrapper)
    expect(wrapper.text()).toContain('alpha')
    expect(wrapper.text()).toContain('私有测试群')
    expect(wrapper.text()).toContain('-100123')
    expect(wrapper.text()).toContain('Example Bot')
    expect(wrapper.text()).toContain('456')
    expect(wrapper.text()).toContain(cleanupText('warning'))
    expect(executeAccountCleanup).not.toHaveBeenCalled()
    expect(button(wrapper, 'execute').attributes('disabled')).toBeDefined()
    await wrapper.get('input[data-testid="cleanup-confirm"]').setValue(true)
    await button(wrapper, 'execute').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('已退出')
    expect(wrapper.text()).toContain('没有权限')
    expect(executeAccountCleanup).toHaveBeenCalledWith(expect.any(String), [
      { account_name: 'alpha', target_id: -100123, operation: 'leave_chat' },
      { account_name: 'beta', target_id: 456, operation: 'block_user' },
    ])
    expect(wrapper.findAll('button').some(item => item.text() === cleanupText('execute'))).toBe(false)
    wrapper.unmount()
  })

  it('localizes recognized receipt codes in English', async () => {
    await loadLocaleMessages('en-US')
    const locale = i18n.global.locale as Ref<SupportedLocale>
    const originalLocale = locale.value
    locale.value = 'en-US'
    vi.mocked(executeAccountCleanup).mockResolvedValue({ request_id: 'receipt', results: [
      { account_name: 'alpha', target_id: -100123, operation: 'leave_chat', status: 'success', code: 'OK', message: '已退出群组或频道' },
      { account_name: 'beta', target_id: 456, operation: 'block_user', status: 'failed', code: 'PERMISSION_DENIED', message: 'Telegram 拒绝操作，请检查账号权限' },
    ] })
    const wrapper = createWrapper()
    try {
      await selectTargets(wrapper)
      await wrapper.get('input[data-testid="cleanup-confirm"]').setValue(true)
      await button(wrapper, 'execute').trigger('click')
      await flushPromises()
      expect(wrapper.text()).toContain('Left the group or channel.')
      expect(wrapper.text()).toContain('Telegram denied the operation. Check the account permissions.')
    } finally {
      wrapper.unmount()
      locale.value = originalLocale
    }
  })

  it('continues target loading for other accounts and displays failed account reasons', async () => {
    vi.mocked(listAccountCleanupTargets).mockRejectedValueOnce(new Error('ACCOUNT_BUSY'))
    const wrapper = createWrapper()
    await wrapper.get('input[aria-label="alpha"]').setValue(true)
    await wrapper.get('input[aria-label="beta"]').setValue(true)
    await button(wrapper, 'loadTargets').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('alpha')
    expect(wrapper.find('[role="alert"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Example Bot')
    expect(button(wrapper, 'review').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('queries the same receipt after uncertain execution and never automatically repeats the write', async () => {
    vi.mocked(executeAccountCleanup).mockRejectedValue(new Error('timeout'))
    vi.mocked(getAccountCleanupReceipt).mockRejectedValue(new Error('offline'))
    const wrapper = createWrapper()
    await selectTargets(wrapper)
    await wrapper.get('input[data-testid="cleanup-confirm"]').setValue(true)
    await button(wrapper, 'execute').trigger('click')
    await flushPromises()
    const requestId = vi.mocked(executeAccountCleanup).mock.calls[0]![0]
    expect(getAccountCleanupReceipt).toHaveBeenCalledWith(requestId)
    expect(wrapper.text()).toContain(cleanupText('uncertain'))
    expect(wrapper.text()).toContain(requestId)
    await button(wrapper, 'queryReceipt').trigger('click')
    await flushPromises()
    expect(executeAccountCleanup).toHaveBeenCalledTimes(1)
    expect(getAccountCleanupReceipt).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('retains uncertain operations across close and reopen instead of offering another execution', async () => {
    vi.mocked(executeAccountCleanup).mockRejectedValue(new Error('timeout'))
    vi.mocked(getAccountCleanupReceipt).mockRejectedValue(new Error('offline'))
    const wrapper = createWrapper()
    await selectTargets(wrapper)
    await wrapper.get('input[data-testid="cleanup-confirm"]').setValue(true)
    await button(wrapper, 'execute').trigger('click')
    await flushPromises()
    await wrapper.setProps({ isOpen: false })
    await wrapper.setProps({ isOpen: true })
    expect(wrapper.text()).toContain(cleanupText('uncertain'))
    expect(wrapper.findAll('button').some(item => item.text() === cleanupText('execute'))).toBe(false)
    wrapper.unmount()
  })
})
