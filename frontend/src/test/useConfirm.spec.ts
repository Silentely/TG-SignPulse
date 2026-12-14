import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { useConfirm } from '../composables/useConfirm'
import ConfirmDialog from '../components/ConfirmDialog.vue'

vi.mock('../composables/useI18n', () => ({
  useI18n: () => ({ t: (k: string) => k }),
}))

describe('useConfirm', () => {
  beforeEach(() => {
    const { state, cancel } = useConfirm()
    if (state.value.open) cancel()
  })

  it('opens dialog and resolves true on accept', async () => {
    const { state, confirm, accept } = useConfirm()
    const p = confirm({ title: 'T', message: 'M', danger: true })
    expect(state.value.open).toBe(true)
    expect(state.value.title).toBe('T')
    expect(state.value.danger).toBe(true)
    accept()
    await expect(p).resolves.toBe(true)
    expect(state.value.open).toBe(false)
  })

  it('resolves false on cancel', async () => {
    const { confirm, cancel } = useConfirm()
    const p = confirm({ title: 'T', message: 'M' })
    cancel()
    await expect(p).resolves.toBe(false)
  })

  it('cancels previous pending when a new confirm starts', async () => {
    const { confirm, accept } = useConfirm()
    const first = confirm({ title: 'A', message: '1' })
    const second = confirm({ title: 'B', message: '2' })
    await expect(first).resolves.toBe(false)
    accept()
    await expect(second).resolves.toBe(true)
  })

  it('keeps dialog open with error when async onConfirm rejects and locks cancel while loading', async () => {
    const { state, confirm, accept, cancel } = useConfirm()
    let rejectFn!: (err: Error) => void
    const onConfirm = vi.fn(
      () =>
        new Promise<void>((_, reject) => {
          rejectFn = reject
        }),
    )
    const p = confirm({ title: 'Async', message: 'Body', onConfirm })
    const acceptPromise = accept()
    expect(state.value.loading).toBe(true)
    // loading 期间忽略取消
    cancel()
    expect(state.value.open).toBe(true)

    rejectFn(new Error('network down'))
    await acceptPromise
    expect(state.value.open).toBe(true)
    expect(state.value.loading).toBe(false)
    expect(state.value.error).toBe('network down')

    cancel()
    await expect(p).resolves.toBe(false)
  })

  it('resolves true after async onConfirm succeeds', async () => {
    const { state, confirm, accept } = useConfirm()
    const onConfirm = vi.fn(async () => undefined)
    const p = confirm({ title: 'Async OK', message: 'Body', onConfirm })
    await accept()
    await expect(p).resolves.toBe(true)
    expect(state.value.open).toBe(false)
  })
})

describe('ConfirmDialog', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    const { state, cancel } = useConfirm()
    if (state.value.open) cancel()
  })

  it('uses role=alertdialog and focuses cancel button by default for danger dialogs', async () => {
    const wrapper = mount(ConfirmDialog, { attachTo: document.body })
    const { confirm, cancel } = useConfirm()
    const p = confirm({ title: 'Danger', message: 'Delete item?', danger: true })
    await nextTick()
    await nextTick()

    const dialog = document.body.querySelector('[role="alertdialog"]')
    expect(dialog).toBeTruthy()
    const cancelBtn = document.body.querySelector<HTMLButtonElement>('[data-confirm-cancel]')!
    expect(document.activeElement).toBe(cancelBtn)

    cancel()
    await expect(p).resolves.toBe(false)
    wrapper.unmount()
  })

  it('focuses match input and gates confirm button until requireMatchText matches', async () => {
    const wrapper = mount(ConfirmDialog, { attachTo: document.body })
    const { confirm } = useConfirm()
    const p = confirm({
      title: 'High Risk',
      message: 'Type name to delete',
      danger: true,
      requireMatchText: 'prod_acc',
    })
    await nextTick()
    await nextTick()

    const input = document.body.querySelector<HTMLInputElement>('[data-confirm-input]')!
    const okBtn = document.body.querySelector<HTMLButtonElement>('[data-confirm-ok]')!
    expect(document.activeElement).toBe(input)
    expect(okBtn.disabled).toBe(true)

    input.value = 'wrong'
    input.dispatchEvent(new Event('input', { bubbles: true }))
    await nextTick()
    expect(okBtn.disabled).toBe(true)

    input.value = 'prod_acc'
    input.dispatchEvent(new Event('input', { bubbles: true }))
    await nextTick()
    expect(okBtn.disabled).toBe(false)

    okBtn.click()
    await expect(p).resolves.toBe(true)
    wrapper.unmount()
  })
})
