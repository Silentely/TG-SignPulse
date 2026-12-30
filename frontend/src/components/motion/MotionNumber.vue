<script setup lang="ts">
/**
 * NumberFlow 数字逐位滚动组件（基于 @number-flow/vue + 统一 Bézier 缓动）：
 * - 真实浏览器支持 Custom Elements + CSS.registerProperty + WAAPI 时启用逐位滚动动画
 * - jsdom 或旧浏览器环境下自动降级为 Intl.NumberFormat 等宽文本，确保可读性与单测契约一致
 */
import { computed, onUnmounted, ref } from 'vue'
import NumberFlow, { type Format } from '@number-flow/vue'
import { NUMBER_FLOW_TIMINGS } from '../../lib/motion'
import { prefersReducedMotion, subscribeReducedMotion, supportsNumberFlow } from '../../lib/motion-env'

const props = withDefaults(
  defineProps<{
    value: number
    format?: Format
    locales?: Intl.LocalesArgument
    prefix?: string
    suffix?: string
    willChange?: boolean
    durationScale?: number
  }>(),
  {
    willChange: false,
    durationScale: 1,
  },
)

const supported = supportsNumberFlow()
const canAnimate = ref(supported && !prefersReducedMotion())
if (supported) {
  onUnmounted(subscribeReducedMotion((reduced) => { canAnimate.value = !reduced }))
}

const scaledTimings = computed(() => {
  const factor = Math.max(0.4, Math.min(2, props.durationScale))
  return {
    transformTiming: {
      ...NUMBER_FLOW_TIMINGS.transformTiming,
      duration: Math.round(NUMBER_FLOW_TIMINGS.transformTiming.duration * factor),
    },
    spinTiming: {
      ...NUMBER_FLOW_TIMINGS.spinTiming,
      duration: Math.round(NUMBER_FLOW_TIMINGS.spinTiming.duration * factor),
    },
    opacityTiming: {
      ...NUMBER_FLOW_TIMINGS.opacityTiming,
      duration: Math.round(NUMBER_FLOW_TIMINGS.opacityTiming.duration * factor),
    },
  }
})

const formattedValue = computed(() => {
  const safeVal = Number.isFinite(props.value) ? props.value : 0
  let numStr: string
  try {
    numStr = new Intl.NumberFormat(props.locales as string | string[] | undefined, props.format).format(safeVal)
  } catch {
    numStr = String(safeVal)
  }
  return `${props.prefix ?? ''}${numStr}${props.suffix ?? ''}`
})
</script>

<template>
  <NumberFlow
    v-if="canAnimate"
    class="sp-tabular inline-block align-baseline"
    role="img"
    :aria-label="formattedValue"
    :value="Number.isFinite(value) ? value : 0"
    :format="format"
    :locales="locales"
    :prefix="prefix"
    :suffix="suffix"
    :will-change="willChange"
    :transform-timing="scaledTimings.transformTiming"
    :spin-timing="scaledTimings.spinTiming"
    :opacity-timing="scaledTimings.opacityTiming"
  />
  <span v-else class="sp-tabular inline-block align-baseline" role="img" :aria-label="formattedValue">
    {{ formattedValue }}
  </span>
</template>
