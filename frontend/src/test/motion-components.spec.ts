import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import {
  EASE_CURVES,
  animateWithMotion,
  buildLiquidGlassMapDataUri,
  easeChart,
  easeIn,
  easeLayout,
  easeOut,
  easeSnappy,
  prefersReducedMotion,
  releaseMotionElement,
} from '../lib/motion'
import { type Ref } from 'vue'
import i18n, { loadLocaleMessages, type SupportedLocale } from '../i18n'
import TaskFormActionsSection from '../components/tasks/TaskFormActionsSection.vue'
import MotionNumber from '../components/motion/MotionNumber.vue'
import MotionCopyButton from '../components/motion/MotionCopyButton.vue'
import MotionProgressBar from '../components/motion/MotionProgressBar.vue'
import MotionProgressRing from '../components/motion/MotionProgressRing.vue'
import MotionActionButton from '../components/motion/MotionActionButton.vue'
import MotionSplitText from '../components/motion/MotionSplitText.vue'
import LiquidGlassSurface from '../components/motion/LiquidGlassSurface.vue'
import MotionCollapse from '../components/motion/MotionCollapse.vue'
import * as clipboard from '../lib/clipboard'

describe('motion foundation', () => {
  it('evaluates all configured cubic-bezier curves accurately at endpoints and stays monotonic', () => {
    const curves = [
      { name: 'snappy', fn: easeSnappy },
      { name: 'out', fn: easeOut },
      { name: 'layout', fn: easeLayout },
      { name: 'in', fn: easeIn },
      { name: 'chart', fn: easeChart },
    ]
    for (const { name, fn } of curves) {
      expect(fn(0), name).toBeCloseTo(0, 5)
      expect(fn(1), name).toBeCloseTo(1, 5)
      let prev = -0.001
      for (let i = 0; i <= 10; i++) {
        const val = fn(i / 10)
        expect(val, `${name}@${i}`).toBeGreaterThanOrEqual(prev - 1e-6)
        prev = val
      }
    }
    expect(EASE_CURVES.snappy).toEqual([0.2, 0, 0, 1])
  })

  it('builds a valid SVG displacement map data URI with orthogonal R/G channels, rounded blur transition, and caches it', () => {
    const uri = buildLiquidGlassMapDataUri(0.12)
    expect(uri).toMatch(/^data:image\/svg\+xml;charset=utf-8,/)
    const decoded = decodeURIComponent(uri.split(',')[1])
    expect(decoded).toContain('rgb(0,0,0)')
    expect(decoded).toContain('rgb(245,0,0)')
    expect(decoded).toContain('rgb(0,245,0)')
    expect(decoded).toContain('rgb(128,128,0)')
    expect(decoded).toContain('linearGradient')
    expect(decoded).toContain('feGaussianBlur')
    expect(buildLiquidGlassMapDataUri(0.12)).toBe(uri)
  })

  it('animateWithMotion returns a stop callback and releaseMotionElement safely handles null/elements', () => {
    const div = document.createElement('div')
    const stop = animateWithMotion(div, { opacity: 0.5 })
    expect(typeof stop).toBe('function')
    expect(div.style.opacity).toBe('0.5')
    expect(() => stop()).not.toThrow()
    expect(() => releaseMotionElement(div)).not.toThrow()
    expect(() => releaseMotionElement(null)).not.toThrow()
  })

  it('safely detects prefersReducedMotion in jsdom', () => {
    expect(typeof prefersReducedMotion()).toBe('boolean')
  })
})

describe('motion components', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.useRealTimers()
  })

  it('MotionNumber renders formatted fallback text with prefix and suffix in jsdom', async () => {
    const wrapper = mount(MotionNumber, {
      props: { value: 92, suffix: '%' },
    })
    expect(wrapper.text()).toBe('92%')
    expect(wrapper.attributes('aria-label')).toBe('92%')
    await wrapper.setProps({ value: 5, prefix: '#', suffix: '/10' })
    expect(wrapper.text()).toBe('#5/10')
    expect(wrapper.attributes('aria-label')).toBe('#5/10')
  })

  it('MotionCopyButton transitions to copied state, resets, and cleans timer on unmount', async () => {
    const spy = vi.spyOn(clipboard, 'copyToClipboard').mockResolvedValue(true)
    const wrapper = mount(MotionCopyButton, {
      props: {
        text: 'hello-signpulse',
        label: 'Copy',
        copiedLabel: 'Copied',
        resetMs: 1200,
      },
    })
    expect(wrapper.text()).toContain('Copy')
    await wrapper.trigger('click')
    await flushPromises()
    expect(spy).toHaveBeenCalledWith('hello-signpulse')
    expect(wrapper.text()).toContain('Copied')
    expect(wrapper.emitted('copied')?.[0]).toEqual([true])

    vi.advanceTimersByTime(1250)
    await flushPromises()
    expect(wrapper.text()).toContain('Copy')

    await wrapper.trigger('click')
    await flushPromises()
    wrapper.unmount()
    vi.advanceTimersByTime(2000)
  })

  it('clears the copied state when a repeated copy fails', async () => {
    vi.spyOn(clipboard, 'copyToClipboard').mockResolvedValueOnce(true).mockResolvedValueOnce(false)
    const wrapper = mount(MotionCopyButton, {
      props: { text: 'hello', label: 'Copy', copiedLabel: 'Copied' },
    })

    await wrapper.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toBe('Copied')

    await wrapper.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toBe('Copy')
    expect(wrapper.emitted('copied')).toEqual([[true], [false]])
    wrapper.unmount()
  })

  it('ignores a pending copy result after its source changes or the button unmounts', async () => {
    let resolveCopy!: (ok: boolean) => void
    vi.spyOn(clipboard, 'copyToClipboard').mockImplementation(() => new Promise((resolve) => {
      resolveCopy = resolve
    }))
    const wrapper = mount(MotionCopyButton, {
      props: { text: 'old', label: 'Copy', copiedLabel: 'Copied' },
    })

    await wrapper.trigger('click')
    await wrapper.setProps({ text: 'new' })
    resolveCopy(true)
    await flushPromises()
    expect(wrapper.text()).toBe('Copy')
    expect(wrapper.emitted('copied')).toBeUndefined()

    await wrapper.trigger('click')
    wrapper.unmount()
    resolveCopy(true)
    await flushPromises()
    expect(wrapper.emitted('copied')).toBeUndefined()
  })

  it('MotionProgressBar and MotionProgressRing clamp aria-valuenow within 0..100', () => {
    const bar = mount(MotionProgressBar, {
      props: { value: 145, label: 'batch', active: true },
    })
    expect(bar.attributes('role')).toBe('progressbar')
    expect(bar.attributes('aria-valuenow')).toBe('100')

    const ring = mount(MotionProgressRing, {
      props: { value: -12, showValue: true, ariaLabel: 'rate' },
    })
    expect(ring.attributes('role')).toBe('progressbar')
    expect(ring.attributes('aria-valuenow')).toBe('0')
    expect(ring.text()).toBe('0%')
  })

  it('MotionActionButton exposes data-state, aria-busy, and disables during loading', () => {
    const wrapper = mount(MotionActionButton, {
      props: { state: 'loading', loadingText: 'Working' },
      slots: { default: 'Save' },
    })
    expect(wrapper.attributes('data-state')).toBe('loading')
    expect(wrapper.attributes('aria-busy')).toBe('true')
    expect((wrapper.element as HTMLButtonElement).disabled).toBe(true)
    expect(wrapper.text()).toContain('Working')
  })

  it('MotionCopyButton terminal variant uses terminal success icon color', async () => {
    vi.spyOn(clipboard, 'copyToClipboard').mockResolvedValue(true)
    const wrapper = mount(MotionCopyButton, {
      props: {
        text: 'docker stop tg-signpulse',
        variant: 'terminal',
        iconOnly: true,
        ariaLabel: 'Copy cmd',
      },
    })
    await wrapper.trigger('click')
    await flushPromises()
    expect(wrapper.find('.sp-copy-btn--terminal').exists()).toBe(true)
    expect(wrapper.html()).toContain('text-[var(--sp-terminal-success)]')
    expect(wrapper.find('.sp-copy-ring--terminal').exists()).toBe(true)
  })

  it('MotionCopyButton resets copied state when text changes and ignores late resolve after unmount', async () => {
    let resolveCopy!: (ok: boolean) => void
    const onCopied = vi.fn()
    vi.spyOn(clipboard, 'copyToClipboard')
      .mockResolvedValueOnce(true)
      .mockImplementationOnce(() => new Promise<boolean>((resolve) => { resolveCopy = resolve }))

    const wrapper = mount(MotionCopyButton, {
      props: {
        text: 'code-1',
        label: 'Copy',
        copiedLabel: 'Copied',
        resetMs: 5000,
        onCopied,
      },
    })
    await wrapper.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Copied')
    expect(onCopied).toHaveBeenCalledTimes(1)

    await wrapper.setProps({ text: 'code-2' })
    expect(wrapper.text()).toContain('Copy')

    await wrapper.trigger('click')
    wrapper.unmount()
    resolveCopy(true)
    await flushPromises()
    expect(onCopied).toHaveBeenCalledTimes(1)
  })

  it('MotionSplitText preserves full readable text, heading tags, and aria-label for zh and en', () => {
    const wrapper = mount(MotionSplitText, {
      props: { text: '仪表盘 UI', as: 'h1' },
    })
    expect(wrapper.element.tagName).toBe('H1')
    expect(wrapper.attributes('aria-label')).toBe('仪表盘 UI')
    expect(wrapper.text().replace(/\u00A0/g, ' ')).toBe('仪表盘 UI')
    expect(wrapper.findAll('[aria-hidden="true"]').length).toBe(6)

    const h2 = mount(MotionSplitText, {
      props: { text: 'Login', as: 'h2' },
    })
    expect(h2.element.tagName).toBe('H2')
    expect(h2.attributes('aria-label')).toBe('Login')
    expect(h2.classes()).not.toContain('inline-block')
  })

  it('keeps the drag handle linked to translated keyboard instructions after a locale change', async () => {
    const activeLocale: Ref<SupportedLocale> = i18n.global.locale
    const originalLocale = activeLocale.value
    const wrapper = mount(TaskFormActionsSection, {
      props: {
        actions: [{ id: 1, type: 'send_text', value: '/checkin', aiPrompt: '' }],
        stepNum: '03',
      },
      attachTo: document.body,
      global: { plugins: [i18n] },
    })

    try {
      await loadLocaleMessages('en-US')
      for (const locale of ['zh-CN', 'en-US'] as const) {
        activeLocale.value = locale
        await flushPromises()
        const label = i18n.global.t('taskForm.dragToReorder')
        const handle = wrapper.get(`button[aria-label="${label}"]`)
        expect(handle.attributes('type')).toBe('button')
        const id = handle.attributes('aria-describedby')
        expect(id).toBeTruthy()
        expect(document.getElementById(id ?? '')?.textContent).toBe(i18n.global.t('taskForm.dragInstructions'))
      }
    } finally {
      wrapper.unmount()
      activeLocale.value = originalLocale
    }
  })

  it('MotionCopyButton secondary variant avoids !important size utilities so caller overrides win', () => {
    const wrapper = mount(MotionCopyButton, {
      props: { text: 'hello', label: 'Copy' },
      attrs: { class: '!px-2 !text-xs' },
    })
    expect(wrapper.classes()).toContain('sp-copy-btn--secondary')
    expect(wrapper.classes()).not.toContain('!px-2.5')
    expect(wrapper.classes()).not.toContain('!py-1')
    expect(wrapper.classes()).not.toContain('!text-[11px]')
    expect(wrapper.classes()).toContain('!px-2')
    expect(wrapper.classes()).toContain('!text-xs')
  })

  it('LiquidGlassSurface keeps root overflow visible for focus rings and clips sheen overlay', () => {
    const wrapper = mount(LiquidGlassSurface, {
      slots: { default: '<span>Floating</span>' },
    })
    expect(wrapper.text()).toBe('Floating')
    expect(wrapper.classes()).not.toContain('overflow-hidden')
    const sheenWrap = wrapper.find('.sp-liquid-glass__sheen-wrap')
    expect(sheenWrap.exists()).toBe(true)
    expect(sheenWrap.classes()).toContain('overflow-hidden')
  })

  it('MotionCollapse mounts content immediately when open=true', async () => {
    const wrapper = mount(MotionCollapse, {
      props: { open: false },
      slots: { default: '<input aria-label="detail" />' },
    })
    expect(wrapper.find('input[aria-label="detail"]').exists()).toBe(false)
    await wrapper.setProps({ open: true })
    expect(wrapper.find('input[aria-label="detail"]').exists()).toBe(true)
  })
})
