<script setup lang="ts">
/**
 * LiquidGlassSurface：源自 Liquid Glass React 思路的原生 Vue 3 液态玻璃浮层组件。
 * - 使用 squircle 凸面边缘折射 displacement map（中央中性不畸变文字，四周柔和弯曲背景）
 * - 仅在 Chromium 系且非 reduced-motion 下挂载 SVG backdrop-filter 折射，其余环境优雅降级为高质磨砂
 * - 指针悬停时跟随渲染柔和的镜面边缘高光（使用 CSS 自定义属性，卸载无残留监听）
 */
import { computed, onUnmounted, ref, useId } from 'vue'
import {
  buildLiquidGlassMapDataUri,
  prefersReducedMotion,
  subscribeReducedMotion,
  supportsLiquidGlassBackdrop,
} from '../../lib/motion-env'

const props = withDefaults(
  defineProps<{
    as?: string
    intensity?: 'subtle' | 'medium'
    bevelScale?: number
    radiusClass?: string
    interactive?: boolean
  }>(),
  {
    as: 'div',
    intensity: 'subtle',
    bevelScale: 14,
    radiusClass: 'rounded-[var(--sp-radius-md)]',
    interactive: true,
  },
)

const rawId = useId()
const filterId = computed(() => `sp-lg-${rawId.replace(/[^a-zA-Z0-9_-]/g, '')}`)
const reducedMotion = ref(prefersReducedMotion())
const unsubReducedMotion = subscribeReducedMotion((reduced) => {
  reducedMotion.value = reduced
})
onUnmounted(() => {
  unsubReducedMotion()
})
const canRefract = computed(() => !reducedMotion.value && supportsLiquidGlassBackdrop())
const displacementMapUri = computed(() =>
  buildLiquidGlassMapDataUri(props.intensity === 'medium' ? 0.14 : 0.1),
)
const effectiveScale = computed(() =>
  props.intensity === 'medium' ? props.bevelScale : Math.round(props.bevelScale * 0.72),
)

const onPointerMove = (e: PointerEvent) => {
  if (!props.interactive || reducedMotion.value) return
  const target = e.currentTarget as HTMLElement | null
  if (!target) return
  const rect = target.getBoundingClientRect()
  if (rect.width <= 0 || rect.height <= 0) return
  const px = Math.max(0, Math.min(100, ((e.clientX - rect.left) / rect.width) * 100))
  const py = Math.max(0, Math.min(100, ((e.clientY - rect.top) / rect.height) * 100))
  target.style.setProperty('--lg-mx', `${px.toFixed(1)}%`)
  target.style.setProperty('--lg-my', `${py.toFixed(1)}%`)
  target.style.setProperty('--lg-glow-opacity', '1')
}

const onPointerLeave = (e: PointerEvent) => {
  const target = e.currentTarget as HTMLElement | null
  target?.style.setProperty('--lg-glow-opacity', '0')
}

const surfaceStyle = computed<Record<string, string>>(() => {
  const blurPx = props.intensity === 'medium' ? 14 : 10
  const saturate = props.intensity === 'medium' ? 1.45 : 1.3
  const backdrop = canRefract.value
    ? `url(#${filterId.value}) blur(${blurPx}px) saturate(${saturate})`
    : `blur(${blurPx + 2}px) saturate(${saturate})`
  return {
    backdropFilter: backdrop,
    WebkitBackdropFilter: backdrop,
  }
})
</script>

<template>
  <component
    :is="as"
    class="sp-liquid-glass relative"
    :class="[
      radiusClass,
      intensity === 'medium' ? 'sp-liquid-glass--medium' : 'sp-liquid-glass--subtle',
    ]"
    :style="surfaceStyle"
    @pointermove="onPointerMove"
    @pointerleave="onPointerLeave"
  >
    <svg
      v-if="canRefract"
      aria-hidden="true"
      class="pointer-events-none absolute w-0 h-0 overflow-hidden"
      width="0"
      height="0"
    >
      <defs>
        <filter
          :id="filterId"
          x="0%"
          y="0%"
          width="100%"
          height="100%"
          color-interpolation-filters="sRGB"
        >
          <feImage
            :href="displacementMapUri"
            preserveAspectRatio="none"
            result="lens-map"
          />
          <feDisplacementMap
            in="SourceGraphic"
            in2="lens-map"
            :scale="effectiveScale"
            xChannelSelector="R"
            yChannelSelector="G"
          />
        </filter>
      </defs>
    </svg>
    <span
      v-if="interactive"
      class="sp-liquid-glass__sheen-wrap pointer-events-none absolute inset-0 overflow-hidden rounded-[inherit]"
      aria-hidden="true"
    >
      <span class="sp-liquid-glass__sheen" />
    </span>
    <slot />
  </component>
</template>

<style>
.sp-liquid-glass {
  isolation: isolate;
  background: rgba(255, 255, 255, 0.78);
  border: 1px solid color-mix(in srgb, var(--sp-border-strong) 78%, rgba(255, 255, 255, 0.65));
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.72),
    inset 0 -1px 0 color-mix(in srgb, var(--sp-accent) 10%, transparent),
    var(--sp-shadow-sm);
}
.sp-liquid-glass--medium {
  background: rgba(255, 255, 255, 0.82);
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.82),
    inset 0 -1px 0 color-mix(in srgb, var(--sp-accent) 14%, transparent),
    var(--sp-shadow-md);
}
.dark .sp-liquid-glass {
  background: rgba(19, 29, 33, 0.8);
  border-color: color-mix(in srgb, var(--sp-border-strong) 85%, rgba(56, 217, 197, 0.28));
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.14),
    inset 0 -1px 0 rgba(56, 217, 197, 0.12),
    var(--sp-shadow-sm);
}
.dark .sp-liquid-glass--medium {
  background: rgba(19, 29, 33, 0.86);
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.18),
    inset 0 -1px 0 rgba(56, 217, 197, 0.18),
    var(--sp-shadow-md);
}
.sp-liquid-glass__sheen {
  position: absolute;
  inset: 0;
  border-radius: inherit;
  opacity: var(--lg-glow-opacity, 0);
  background: radial-gradient(
    180px circle at var(--lg-mx, 50%) var(--lg-my, 50%),
    rgba(255, 255, 255, 0.26),
    transparent 65%
  );
  transition: opacity var(--sp-dur-fast) var(--sp-ease-snappy);
  z-index: 0;
}
.dark .sp-liquid-glass__sheen {
  background: radial-gradient(
    180px circle at var(--lg-mx, 50%) var(--lg-my, 50%),
    rgba(56, 217, 197, 0.14),
    transparent 68%
  );
}
.sp-liquid-glass__sheen-wrap {
  z-index: -1;
}
@media (prefers-reduced-motion: reduce) {
  .sp-liquid-glass__sheen {
    display: none;
    transition: none;
  }
}
</style>
