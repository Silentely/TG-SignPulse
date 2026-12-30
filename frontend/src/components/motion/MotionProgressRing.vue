<script setup lang="ts">
/**
 * MotionProgressRing：紧凑精密 SVG 进度环（bezier-easing easeChart 驱动 rAF 弧长过渡）。
 * - 可选内部居中叠加 MotionNumber 百分比（百分号稳稳对齐）
 * - jsdom / prefers-reduced-motion 下直接落位目标值，卸载时清理 rAF
 */
import { computed, onUnmounted, ref, watch } from 'vue'
import { easeChart, prefersReducedMotion, subscribeReducedMotion } from '../../lib/motion'
import MotionNumber from './MotionNumber.vue'

const props = withDefaults(
  defineProps<{
    value: number
    size?: number
    strokeWidth?: number
    tone?: 'accent' | 'success' | 'warning' | 'danger'
    showValue?: boolean
    ariaLabel?: string
  }>(),
  {
    size: 40,
    strokeWidth: 3.5,
    tone: 'success',
    showValue: false,
  },
)

const clampedTarget = computed(() => {
  if (!Number.isFinite(props.value)) return 0
  return Math.max(0, Math.min(100, props.value))
})

const displayValue = ref(clampedTarget.value)
const reducedMotion = ref(prefersReducedMotion())
let rafId: number | null = null

const stopAnim = () => {
  if (rafId !== null && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(rafId)
  }
  rafId = null
}

const unsubReducedMotion = subscribeReducedMotion((reduced) => {
  reducedMotion.value = reduced
  if (reduced) {
    stopAnim()
    displayValue.value = clampedTarget.value
  }
})

watch(
  clampedTarget,
  (target, prev) => {
    stopAnim()
    if (
      reducedMotion.value ||
      prefersReducedMotion() ||
      typeof requestAnimationFrame !== 'function' ||
      typeof performance === 'undefined' ||
      prev === undefined
    ) {
      displayValue.value = target
      return
    }
    const startVal = displayValue.value
    const delta = target - startVal
    if (Math.abs(delta) < 0.1) {
      displayValue.value = target
      return
    }
    const startTime = performance.now()
    const duration = 520

    const tick = (now: number) => {
      const t = Math.min(1, (now - startTime) / duration)
      const eased = easeChart(t)
      displayValue.value = startVal + delta * eased
      if (t < 1) {
        rafId = requestAnimationFrame(tick)
      } else {
        displayValue.value = target
        rafId = null
      }
    }
    rafId = requestAnimationFrame(tick)
  },
  { immediate: true },
)

onUnmounted(() => {
  unsubReducedMotion()
  stopAnim()
})

const radius = computed(() => Math.max(1, (props.size - props.strokeWidth) / 2))
const circumference = computed(() => 2 * Math.PI * radius.value)
const dashOffset = computed(
  () => circumference.value * (1 - displayValue.value / 100),
)

const strokeColor = computed(() => {
  if (props.tone === 'success') return 'var(--sp-success)'
  if (props.tone === 'warning') return 'var(--sp-warning)'
  if (props.tone === 'danger') return 'var(--sp-danger)'
  return 'var(--sp-accent)'
})
</script>

<template>
  <span
    class="relative inline-flex items-center justify-center shrink-0"
    :style="{ width: `${size}px`, height: `${size}px` }"
    role="progressbar"
    :aria-valuenow="Math.round(clampedTarget)"
    aria-valuemin="0"
    aria-valuemax="100"
    :aria-label="ariaLabel"
  >
    <svg
      :width="size"
      :height="size"
      :viewBox="`0 0 ${size} ${size}`"
      class="-rotate-90"
      aria-hidden="true"
    >
      <circle
        :cx="size / 2"
        :cy="size / 2"
        :r="radius"
        fill="none"
        stroke="var(--sp-border)"
        :stroke-width="strokeWidth"
        opacity="0.7"
      />
      <circle
        :cx="size / 2"
        :cy="size / 2"
        :r="radius"
        fill="none"
        :stroke="strokeColor"
        :stroke-width="strokeWidth"
        stroke-linecap="round"
        :stroke-dasharray="circumference"
        :stroke-dashoffset="dashOffset"
      />
    </svg>
    <span
      v-if="showValue"
      class="absolute inset-0 flex items-center justify-center text-[10px] font-mono font-semibold text-[var(--sp-text)] sp-tabular"
    >
      <MotionNumber :value="Math.round(clampedTarget)" suffix="%" />
    </span>
  </span>
</template>
