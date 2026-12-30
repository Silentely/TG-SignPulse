<script setup lang="ts">
/**
 * MotionSplitText：源自 React Bits SplitText 的字素安全逐字入场组件。
 * - 使用 Intl.Segmenter 安全切分中/英文与 emoji（降级 Array.from）
 * - 父节点设置 aria-label 保证屏幕阅读器整句朗读，子字符标 aria-hidden="true"
 * - 超过 maxTotalDelayMs 时自动压缩步长，防止长标题入场拖沓
 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    text: string
    as?: 'h1' | 'h2' | 'h3'
    staggerMs?: number
    maxTotalDelayMs?: number
    blur?: boolean
  }>(),
  {
    as: 'h2',
    staggerMs: 14,
    maxTotalDelayMs: 220,
    blur: true,
  },
)

const chars = computed<string[]>(() => {
  const input = props.text || ''
  if (!input) return []
  const IntlAny = Intl as typeof Intl & {
    Segmenter?: new (
      locales?: string,
      options?: { granularity: 'grapheme' },
    ) => { segment(input: string): Iterable<{ segment: string }> }
  }
  if (typeof IntlAny.Segmenter === 'function') {
    try {
      const seg = new IntlAny.Segmenter(undefined, { granularity: 'grapheme' })
      return Array.from(seg.segment(input), (item) => item.segment)
    } catch {
      return Array.from(input)
    }
  }
  return Array.from(input)
})

const effectiveStaggerMs = computed(() => {
  const count = chars.value.length
  if (count <= 1) return 0
  return Math.min(props.staggerMs, props.maxTotalDelayMs / (count - 1))
})
</script>

<template>
  <component :is="as" :aria-label="text">
    <span
      v-for="(ch, idx) in chars"
      :key="`${idx}-${ch}`"
      aria-hidden="true"
      class="sp-motion-split-char inline-block"
      :class="blur ? 'sp-motion-split-char--blur' : ''"
      :style="{ animationDelay: `${Math.round(idx * effectiveStaggerMs)}ms` }"
    >{{ ch === ' ' ? '\u00A0' : ch }}</span>
  </component>
</template>

<style scoped>
.sp-motion-split-char {
  opacity: 0;
  transform: translate3d(0, 6px, 0);
  animation: sp-split-enter 320ms var(--sp-ease-out) forwards;
}
.sp-motion-split-char--blur {
  filter: blur(3px);
  animation-name: sp-split-enter-blur;
}
@keyframes sp-split-enter {
  to {
    opacity: 1;
    transform: translate3d(0, 0, 0);
  }
}
@keyframes sp-split-enter-blur {
  to {
    opacity: 1;
    transform: translate3d(0, 0, 0);
    filter: blur(0);
  }
}
@media (prefers-reduced-motion: reduce) {
  .sp-motion-split-char {
    opacity: 1;
    transform: none;
    filter: none;
    animation: none;
  }
}
</style>
