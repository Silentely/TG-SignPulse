import {
  computed,
  onMounted,
  onUnmounted,
  ref,
  watch,
  type ComponentPublicInstance,
  type Ref,
} from 'vue'
import { animateWithMotion, releaseMotionElement } from '../lib/motion'
import { prefersReducedMotion, subscribeReducedMotion } from '../lib/motion-env'

export function useSlidingIndicator(
  containerRef: Ref<HTMLElement | null>,
  trackKey: () => unknown,
  axis: 'horizontal' | 'vertical' = 'horizontal',
) {
  const ready = ref(false)
  const indicatorRef = ref<HTMLElement | null>(null)
  let observer: ResizeObserver | undefined
  let activeElement: HTMLElement | null = null
  let stopAnimation: (() => void) | undefined
  let lastPosition = 0
  let lastSize = 0
  let unsubscribe: (() => void) | undefined

  const stop = () => {
    stopAnimation?.()
    stopAnimation = undefined
    releaseMotionElement(indicatorRef.value)
  }

  const setIndicatorRef = (el: Element | ComponentPublicInstance | null) => {
    const next = el instanceof HTMLElement ? el : null
    if (next === indicatorRef.value) return
    stop()
    ready.value = false
    indicatorRef.value = next
  }

  const measure = (animate: boolean, force = false) => {
    const container = containerRef.value
    const indicator = indicatorRef.value
    const active = container?.querySelector<HTMLElement>('[data-slide-active="true"]') ?? null
    if (active !== activeElement) {
      if (activeElement) observer?.unobserve(activeElement)
      if (active) observer?.observe(active)
      activeElement = active
    }
    if (!container || !active || !indicator) {
      if (ready.value) stop()
      ready.value = false
      return
    }

    const containerRect = container.getBoundingClientRect()
    const activeRect = active.getBoundingClientRect()
    const horizontal = axis === 'horizontal'
    const size = horizontal ? activeRect.width : activeRect.height
    if (size <= 0) {
      if (ready.value) stop()
      ready.value = false
      return
    }
    const position = horizontal
      ? activeRect.left - containerRect.left - container.clientLeft + container.scrollLeft
      : activeRect.top - containerRect.top - container.clientTop + container.scrollTop
    if (!force && ready.value && size === lastSize && position === lastPosition) return

    const sizeProperty = horizontal ? 'width' : 'height'
    const transform = horizontal ? `translate3d(${position}px, 0, 0)` : `translate3d(0, ${position}px, 0)`
    const sizeValue = `${size}px`
    if (animate && ready.value && !prefersReducedMotion()) {
      stopAnimation?.()
      stopAnimation = animateWithMotion(
        indicator,
        { transform, [sizeProperty]: sizeValue },
        { type: 'spring', stiffness: 460, damping: 34, mass: 0.9 },
      )
    } else {
      stop()
      indicator.style.transform = transform
      indicator.style[sizeProperty] = sizeValue
    }
    lastPosition = position
    lastSize = size
    ready.value = true
  }

  watch(trackKey, () => measure(true), { flush: 'post' })
  watch(indicatorRef, () => measure(false), { flush: 'post' })
  watch(containerRef, (container, previous) => {
    if (previous) observer?.unobserve(previous)
    if (container) observer?.observe(container)
    measure(false)
  }, { flush: 'post' })

  onMounted(() => {
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(() => measure(false))
      if (containerRef.value) observer.observe(containerRef.value)
      if (activeElement) observer.observe(activeElement)
    }
    unsubscribe = subscribeReducedMotion((reduced) => {
      if (reduced) measure(false, true)
    })
    measure(false)
  })

  onUnmounted(() => {
    stop()
    observer?.disconnect()
    unsubscribe?.()
  })

  return {
    setIndicatorRef,
    indicatorStyle: computed(() => ({ opacity: ready.value ? '1' : '0' })),
  }
}
