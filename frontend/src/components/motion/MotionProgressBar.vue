<script setup lang="ts">
/**
 * MotionProgressBar：源自 Magic UI 的平滑流光进度条。
 * - 统一采用 --sp-ease-layout 过渡宽度，活跃态叠加密集克制的流光扫过
 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    value: number
    label?: string
    heightClass?: string
    active?: boolean
  }>(),
  {
    heightClass: 'h-1.5',
    active: false,
  },
)

const clampedValue = computed(() => {
  if (!Number.isFinite(props.value)) return 0
  return Math.max(0, Math.min(100, Math.round(props.value)))
})

const isComplete = computed(() => clampedValue.value >= 100)
</script>

<template>
  <div
    class="w-full rounded-full bg-[var(--sp-accent-soft)] overflow-hidden"
    :class="heightClass"
    role="progressbar"
    :aria-valuenow="clampedValue"
    aria-valuemin="0"
    aria-valuemax="100"
    :aria-label="label"
  >
    <div
      class="sp-progress-fill relative h-full rounded-full overflow-hidden"
      :class="[
        isComplete ? 'bg-[var(--sp-success)]' : 'bg-[var(--sp-accent)]',
        active && !isComplete ? 'sp-progress-shimmer' : '',
      ]"
      :style="{ width: `${clampedValue}%` }"
      aria-hidden="true"
    />
  </div>
</template>

<style scoped>
.sp-progress-fill {
  transition:
    width 320ms var(--sp-ease-layout),
    background-color 220ms var(--sp-ease-snappy);
}
.sp-progress-shimmer::after {
  content: "";
  position: absolute;
  inset: 0;
  transform: translateX(-100%);
  background: linear-gradient(
    90deg,
    transparent 0%,
    rgba(255, 255, 255, 0.42) 50%,
    transparent 100%
  );
  animation: sp-progress-sweep 1.5s var(--sp-ease-out) infinite;
}
@keyframes sp-progress-sweep {
  100% {
    transform: translateX(100%);
  }
}
@media (prefers-reduced-motion: reduce) {
  .sp-progress-fill {
    transition-duration: 0.01ms;
  }
  .sp-progress-shimmer::after {
    animation: none;
    display: none;
  }
}
</style>
