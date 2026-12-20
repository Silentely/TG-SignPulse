import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick, ref } from 'vue'

const mockPush = vi.fn()
const mockToggleTheme = vi.fn()
const mockToggleLanguage = vi.fn()
const mockListSignTasks = vi.fn()
const mockGetAuthToken = vi.fn(() => 'test-token')

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: mockPush }),
}))
vi.mock('../lib/api', () => ({
  listSignTasks: (...args: unknown[]) => mockListSignTasks(...args),
}))
vi.mock('../lib/api/core', () => ({
  getAuthToken: () => mockGetAuthToken(),
}))
vi.mock('../composables/useI18n', () => ({
  useI18n: () => ({ t: (k: string) => k, toggleLanguage: mockToggleLanguage }),
}))
vi.mock('../composables/useTheme', () => ({
  useTheme: () => ({ isDark: ref(false), toggleTheme: mockToggleTheme }),
}))
vi.mock('../stores/accounts', () => ({
  useAccountsStore: () => ({
    accounts: [
      { name: 'alpha_acc', remark: '主账号' },
      { name: 'beta_acc', remark: '备用' },
    ],
  }),
}))

import { flushPromises } from '@vue/test-utils'
import { queryClient } from '../lib/query-client'
import CommandPalette from '../components/CommandPalette.vue'

const fireKeydown = (target: EventTarget, init: KeyboardEventInit) => {
  target.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init }))
}

describe('CommandPalette', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    vi.clearAllMocks()
    queryClient.clear()
    mockGetAuthToken.mockReturnValue('test-token')
    mockListSignTasks.mockResolvedValue([])
    Element.prototype.scrollIntoView = vi.fn()
  })

  it('opens on Ctrl+K, filters items, navigates with ArrowDown + Enter, and closes', async () => {
    const wrapper = mount(CommandPalette, { attachTo: document.body })

    fireKeydown(window, { key: 'k', ctrlKey: true })
    await nextTick()

    const input = document.body.querySelector<HTMLInputElement>('input[type="search"]')
    expect(input).toBeTruthy()

    // Filter for accounts
    input!.value = 'acc'
    input!.dispatchEvent(new Event('input', { bubbles: true }))
    await nextTick()

    const options = document.body.querySelectorAll('[role="option"]')
    expect(options.length).toBeGreaterThanOrEqual(2)

    // Move to second matching item and execute via Enter
    fireKeydown(input!, { key: 'ArrowDown' })
    await nextTick()
    const active = document.body.querySelector('[data-palette-active="true"]')
    expect(active).toBe(options[1])

    fireKeydown(input!, { key: 'Enter' })
    await nextTick()

    expect(mockPush).toHaveBeenCalled()
    expect(document.body.querySelector('input[type="search"]')).toBeNull()

    wrapper.unmount()
  })

  it('closes on Escape and stays blocked when an alertdialog is open', async () => {
    const alertEl = document.createElement('div')
    alertEl.setAttribute('role', 'alertdialog')
    document.body.appendChild(alertEl)

    const wrapper = mount(CommandPalette, { attachTo: document.body })

    // Blocked while alertdialog exists
    fireKeydown(window, { key: 'k', metaKey: true })
    await nextTick()
    expect(document.body.querySelector('input[type="search"]')).toBeNull()

    // Allowed after alertdialog is removed
    alertEl.remove()
    fireKeydown(window, { key: 'k', metaKey: true })
    await nextTick()
    expect(document.body.querySelector('input[type="search"]')).toBeTruthy()

    // Closes on Escape
    fireKeydown(window, { key: 'Escape' })
    await nextTick()
    expect(document.body.querySelector('input[type="search"]')).toBeNull()

    wrapper.unmount()
  })

  it('loads tasks lazily, searches beyond the initial 12 items, and navigates to matched task', async () => {
    const manyTasks = Array.from({ length: 15 }, (_, i) => ({
      name: i === 14 ? 'deep_checkin_task' : `daily_task_${i + 1}`,
      account_name: 'alpha_acc',
      tags: i === 14 ? ['vip'] : [],
    }))
    mockListSignTasks.mockResolvedValueOnce(manyTasks)

    const wrapper = mount(CommandPalette, { attachTo: document.body })
    fireKeydown(window, { key: 'k', ctrlKey: true })
    await flushPromises()
    await nextTick()

    const input = document.body.querySelector<HTMLInputElement>('input[type="search"]')
    expect(input).toBeTruthy()

    input!.value = 'deep_checkin'
    input!.dispatchEvent(new Event('input', { bubbles: true }))
    await nextTick()

    const options = document.body.querySelectorAll('[role="option"]')
    expect(options.length).toBe(1)
    expect(options[0]?.textContent).toContain('deep_checkin_task')

    fireKeydown(input!, { key: 'Enter' })
    await nextTick()

    expect(mockPush).toHaveBeenCalledWith({
      name: 'tasks',
      query: { task: 'deep_checkin_task' },
    })

    wrapper.unmount()
  })
})
