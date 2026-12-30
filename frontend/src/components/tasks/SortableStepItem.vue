<script setup lang="ts">
/**
 * SortableStepItem：将 @dnd-kit/vue 的 useSortable 隔离在可拖拽分支中，
 * 确保无 DragDropProvider 的调试视图或单测独立挂载场景不会触发上下文注入错误。
 */
import { computed, onUnmounted, ref } from 'vue'
import { useSortable } from '@dnd-kit/vue/sortable'
import { prefersReducedMotion, subscribeReducedMotion } from '../../lib/motion-env'

const props = defineProps<{
  id: string | number
  index: number
  handle?: HTMLElement | null
  enabled: boolean
}>()

const elementRef = ref<HTMLElement | null>(null)

const reducedMotion = ref(prefersReducedMotion())
const sortableTransition = { duration: 240, easing: 'cubic-bezier(0.22, 1, 0.36, 1)', idle: true }
const sortableState = props.enabled
  ? useSortable({
      id: () => props.id,
      index: () => props.index,
      element: elementRef,
      handle: () => props.handle ?? null,
      transition: () => reducedMotion.value ? null : sortableTransition,
    })
  : null

if (sortableState) {
  onUnmounted(subscribeReducedMotion((reduced) => { reducedMotion.value = reduced }))
}

const isDragging = computed(() => Boolean(sortableState?.isDragging.value))
const isDropTarget = computed(() => Boolean(sortableState?.isDropTarget.value))
</script>

<template>
  <div ref="elementRef" data-sortable-step>
    <slot :is-dragging="isDragging" :is-drop-target="isDropTarget" />
  </div>
</template>
