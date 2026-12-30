<script setup lang="ts">
/**
 * MotionCollapse：平滑高度 + 透明度展开/收起容器（相邻卡片平滑让位）。
 * - open=true 时立即挂载子节点（兼容同步查找 DOM 的单测契约）
 * - prefers-reduced-motion 下瞬时展开/收起
 */
import { prefersReducedMotion } from '../../lib/motion-env'

withDefaults(
  defineProps<{
    open: boolean
  }>(),
  { open: false },
)

const beforeEnter = (el: Element) => {
  const node = el as HTMLElement
  if (prefersReducedMotion()) return
  node.style.height = '0px'
  node.style.opacity = '0'
  node.style.overflow = 'hidden'
}

const enter = (el: Element) => {
  const node = el as HTMLElement
  if (prefersReducedMotion()) return
  // 强制重排以读取真实展开高度
  void node.offsetHeight
  node.style.height = `${node.scrollHeight}px`
  node.style.opacity = '1'
}

const clearStyles = (el: Element) => {
  const node = el as HTMLElement
  node.style.height = ''
  node.style.opacity = ''
  node.style.overflow = ''
}

const beforeLeave = (el: Element) => {
  const node = el as HTMLElement
  if (prefersReducedMotion()) return
  node.style.height = `${node.scrollHeight}px`
  node.style.opacity = '1'
  node.style.overflow = 'hidden'
}

const leave = (el: Element) => {
  const node = el as HTMLElement
  if (prefersReducedMotion()) return
  void node.offsetHeight
  node.style.height = '0px'
  node.style.opacity = '0'
}

</script>

<template>
  <Transition
    name="sp-collapse"
    @before-enter="beforeEnter"
    @enter="enter"
    @after-enter="clearStyles"
    @enter-cancelled="clearStyles"
    @before-leave="beforeLeave"
    @leave="leave"
    @after-leave="clearStyles"
    @leave-cancelled="clearStyles"
  >
    <div v-if="open" class="sp-collapse-panel">
      <slot />
    </div>
  </Transition>
</template>

<style scoped>
.sp-collapse-enter-active {
  transition:
    height 240ms var(--sp-ease-layout),
    opacity 200ms var(--sp-ease-out);
}
.sp-collapse-leave-active {
  transition:
    height 180ms var(--sp-ease-in),
    opacity 140ms var(--sp-ease-in);
}
@media (prefers-reduced-motion: reduce) {
  .sp-collapse-enter-active,
  .sp-collapse-leave-active {
    transition: none;
  }
}
</style>
