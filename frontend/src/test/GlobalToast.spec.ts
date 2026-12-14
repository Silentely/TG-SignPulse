import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'

const toastState = vi.hoisted(() => ({
  toasts: [{ id: 1, message: '消息内容', type: 'info' }],
  dismiss: vi.fn(),
  pause: vi.fn(),
  resume: vi.fn(),
}))

vi.mock('../composables/useToast', () => ({
  useToast: () => toastState,
}))
vi.mock('../composables/useI18n', () => ({
  useI18n: () => ({ t: (key: string) => key }),
}))

import GlobalToast from '../components/GlobalToast.vue'

describe('GlobalToast', () => {
  it('keeps toast announcements atomic and resumes after a cancelled touch', async () => {
    const wrapper = mount(GlobalToast, {
      global: {
        stubs: { Teleport: true },
      },
    })
    const toast = wrapper.find('[role="status"]')

    expect(toast.attributes('aria-live')).toBe('polite')
    expect(toast.attributes('aria-atomic')).toBe('true')

    await toast.trigger('touchstart')
    await toast.trigger('touchcancel')

    expect(toastState.pause).toHaveBeenCalledWith(1)
    expect(toastState.resume).toHaveBeenCalledWith(1)

    const closeButton = toast.find('button')
    expect(closeButton.classes()).toContain('focus-visible:opacity-100')
    expect(closeButton.classes()).toContain('focus-visible:ring-2')

    wrapper.unmount()
  })

  it('invokes toast action callback and dismisses the toast on click', async () => {
    const onClick = vi.fn()
    toastState.toasts = [
      {
        id: 2,
        message: '任务已保存',
        type: 'success',
        action: { label: '查看详情', onClick },
      } as (typeof toastState.toasts)[number],
    ]
    toastState.dismiss.mockClear()

    const wrapper = mount(GlobalToast, {
      global: {
        stubs: { Teleport: true },
      },
    })
    const actionBtn = wrapper.findAll('button').find((b) => b.text().includes('查看详情'))
    expect(actionBtn).toBeTruthy()
    await actionBtn!.trigger('click')

    expect(onClick).toHaveBeenCalledTimes(1)
    expect(toastState.dismiss).toHaveBeenCalledWith(2)
    wrapper.unmount()
  })
})
