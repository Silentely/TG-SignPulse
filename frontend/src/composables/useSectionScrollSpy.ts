/**
 * 弹窗表单分节导航滚动联动：滚动到某个分节时高亮对应导航项。
 * 通过分节最近的滚动容器监听 scroll/resize，按视口顶部阈值判断当前分节。
 */
import { onBeforeUnmount, type Ref } from 'vue'

const SCROLL_IDLE_THRESHOLD = 96

export function useSectionScrollSpy(
  activeId: Ref<string>,
  sectionIds: readonly string[],
) {
  let container: HTMLElement | null = null
  let rafId: number | null = null
  let started = false

  const findScrollContainer = (el: HTMLElement): HTMLElement | null => {
    let node = el.parentElement
    while (node) {
      const overflowY = window.getComputedStyle(node).overflowY
      if (overflowY === 'auto' || overflowY === 'scroll') return node
      node = node.parentElement
    }
    return null
  }

  const getSections = () =>
    sectionIds
      .map((id) => document.getElementById(id))
      .filter((el): el is HTMLElement => Boolean(el))

  const update = () => {
    rafId = null
    const sections = getSections()
    if (!sections.length) return

    container = container ?? findScrollContainer(sections[0])
    if (!container) return

    const containerRect = container.getBoundingClientRect()
    // 滚动到底部时内容可能不足以让最后一节顶到阈值，直接选中最后可见分节
    const styles = window.getComputedStyle(container)
    const borderBottom = parseFloat(styles.borderBottomWidth) || 0
    const scrollable = container.scrollHeight - container.clientHeight - borderBottom > 2
    const atBottom =
      container.scrollHeight - container.scrollTop - container.clientHeight - borderBottom <= 2
    // 内容不足以滚动时停留在顶部，应选中第一项而非最后一项
    if (scrollable && atBottom) {
      activeId.value = sections[sections.length - 1].id
      return
    }

    const threshold = Math.min(SCROLL_IDLE_THRESHOLD, container.clientHeight * 0.25)
    let current = sections[0].id
    for (const section of sections) {
      const top = section.getBoundingClientRect().top - containerRect.top
      if (top <= threshold) current = section.id
      else break
    }
    activeId.value = current
  }

  const scheduleUpdate = () => {
    if (rafId !== null) return
    if (typeof window.requestAnimationFrame === 'function') {
      rafId = window.requestAnimationFrame(update)
    } else {
      update()
    }
  }

  const onScroll = () => scheduleUpdate()
  const onResize = () => scheduleUpdate()

  const stop = () => {
    if (!started) return
    started = false
    if (container) {
      container.removeEventListener('scroll', onScroll)
      container = null
    }
    window.removeEventListener('resize', onResize)
    if (rafId !== null && typeof window.cancelAnimationFrame === 'function') {
      window.cancelAnimationFrame(rafId)
    }
    rafId = null
  }

  const start = () => {
    stop()
    const sections = getSections()
    if (!sections.length) return
    container = findScrollContainer(sections[0])
    if (!container) return
    started = true
    container.addEventListener('scroll', onScroll, { passive: true })
    window.addEventListener('resize', onResize)
    update()
  }

  onBeforeUnmount(stop)

  return { start, stop }
}
