import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick, ref } from 'vue'

const mockPush = vi.fn()
const mockToggleTheme = vi.fn()
const mockToggleLanguage = vi.fn()

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: mockPush }),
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

import CommandPalette from '../components/CommandPalette.vue'

const fireKeydown = (target: EventTarget, init: KeyboardEventInit) => {
  target.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init }))
}

describe('CommandPalette', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    vi.clearAllMocks()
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
})
