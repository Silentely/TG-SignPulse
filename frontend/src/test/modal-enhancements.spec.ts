import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import Modal, { hasOpenModal } from '../components/Modal.vue'

vi.mock('../composables/useI18n', () => ({
  useI18n: () => ({ t: (k: string) => k }),
}))

const emitKeydown = (init: KeyboardEventInit) => {
  const event = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init })
  window.dispatchEvent(event)
  return event
}

describe('Modal enhancements', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
  })

  it('tracks hasOpenModal() across open and close lifecycle', async () => {
    expect(hasOpenModal()).toBe(false)
    const wrapper = mount(Modal, {
      props: { title: 'Test', isOpen: true },
      attachTo: document.body,
    })
    await nextTick()
    expect(hasOpenModal()).toBe(true)

    await wrapper.setProps({ isOpen: false })
    await nextTick()
    expect(hasOpenModal()).toBe(false)
    wrapper.unmount()
  })

  it('increments auto zIndex and only applies backdrop blur to bottom modal', async () => {
    const first = mount(Modal, {
      props: { title: 'First', isOpen: true },
      attachTo: document.body,
    })
    const second = mount(Modal, {
      props: { title: 'Second', isOpen: true },
      attachTo: document.body,
    })
    await nextTick()

    const presentations = document.body.querySelectorAll<HTMLElement>('[role="presentation"]')
    expect(presentations.length).toBe(2)
    expect(presentations[0].style.zIndex).toBe('100')
    expect(presentations[1].style.zIndex).toBe('110')

    const firstBackdrop = presentations[0].firstElementChild as HTMLElement
    const secondBackdrop = presentations[1].firstElementChild as HTMLElement
    expect(firstBackdrop.className).toContain('backdrop-blur')
    expect(secondBackdrop.className).not.toContain('backdrop-blur')

    second.unmount()
    first.unmount()
  })

  it('blocks Esc, backdrop click, close button, and shortcut-submit while busy', async () => {
    const wrapper = mount(Modal, {
      props: { title: 'Busy Modal', isOpen: true, busy: true },
      attachTo: document.body,
    })
    await nextTick()

    emitKeydown({ key: 'Escape' })
    emitKeydown({ key: 'Enter', ctrlKey: true })
    const backdrop = document.body.querySelector<HTMLElement>('[role="presentation"] > div')!
    backdrop.click()
    const closeBtn = document.body.querySelector<HTMLButtonElement>('[aria-label="common.close"]')!
    expect(closeBtn.disabled).toBe(true)
    closeBtn.click()
    await nextTick()

    expect(wrapper.emitted('close')).toBeFalsy()
    expect(wrapper.emitted('shortcut-submit')).toBeFalsy()

    await wrapper.setProps({ busy: false })
    await nextTick()
    emitKeydown({ key: 'Enter', ctrlKey: true })
    await nextTick()
    expect(wrapper.emitted('shortcut-submit')).toHaveLength(1)

    wrapper.unmount()
  })

  it('honors initialFocusSelector and renders drawer variant', async () => {
    const wrapper = mount(Modal, {
      props: {
        title: 'Drawer Modal',
        isOpen: true,
        variant: 'drawer',
        size: 'xl',
        initialFocusSelector: '[data-target-btn]',
      },
      slots: {
        default: '<input type="text" /><button type="button" data-target-btn>Focus Me</button>',
      },
      attachTo: document.body,
    })
    await nextTick()

    const target = document.body.querySelector<HTMLButtonElement>('[data-target-btn]')!
    expect(document.activeElement).toBe(target)

    const dialog = document.body.querySelector<HTMLElement>('[role="dialog"]')!
    expect(dialog.className).toContain('h-[100dvh]')
    expect(dialog.className).toContain('max-w-3xl')

    wrapper.unmount()
  })

  it('isolates Tab focus trap and shortcut-submit to the top modal when nested', async () => {
    const outer = mount(Modal, {
      props: { title: 'Outer', isOpen: true },
      slots: { default: '<button type="button" id="outer-btn">Outer</button>' },
      attachTo: document.body,
    })
    const inner = mount(Modal, {
      props: { title: 'Inner', isOpen: true },
      slots: { default: '<button type="button" id="inner-btn">Inner</button>' },
      attachTo: document.body,
    })
    await nextTick()

    // Ctrl+Enter should only fire on top modal
    emitKeydown({ key: 'Enter', ctrlKey: true })
    await nextTick()
    expect(inner.emitted('shortcut-submit')).toHaveLength(1)
    expect(outer.emitted('shortcut-submit')).toBeFalsy()

    // Tab from last focusable in inner wraps within inner, not outer
    const innerBtn = document.body.querySelector<HTMLButtonElement>('#inner-btn')!
    const innerClose = innerBtn.closest('[role="dialog"]')!.querySelector<HTMLButtonElement>('[aria-label="common.close"]')!
    innerBtn.focus()
    emitKeydown({ key: 'Tab' })
    expect(document.activeElement).toBe(innerClose)

    inner.unmount()
    outer.unmount()
  })

  it('ignores defaultPrevented Escape, Ctrl+Enter, and Tab events during drag interactions', async () => {
    const wrapper = mount(Modal, {
      props: { title: 'Drag Modal', isOpen: true },
      slots: { default: '<button type="button" id="drag-btn">Drag</button>' },
      attachTo: document.body,
    })
    await nextTick()

    const dragBtn = document.body.querySelector<HTMLButtonElement>('#drag-btn')!
    dragBtn.focus()

    for (const init of [
      { key: 'Escape' },
      { key: 'Enter', ctrlKey: true },
      { key: 'Tab' },
    ]) {
      const ev = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init })
      ev.preventDefault()
      window.dispatchEvent(ev)
    }
    await nextTick()

    expect(wrapper.emitted('close')).toBeFalsy()
    expect(wrapper.emitted('shortcut-submit')).toBeFalsy()
    expect(document.activeElement).toBe(dragBtn)

    wrapper.unmount()
  })
})
