<script setup lang="ts">
/**
 * MotionActionButton：源自 Animate UI 的等待/完成态按钮。
 * - 固定居中图标槽（idle / loading / success / error）零跳动切换
 * - error 态触发克制的水平微震反馈（自动响应 prefers-reduced-motion）
 * - 完全透传 $attrs 与默认 slot，确保表单提交、ARIA 与测试选择器零破坏
 */
import { computed } from 'vue'
import { Check, AlertCircle } from '@lucide/vue'

export type ActionButtonState = 'idle' | 'loading' | 'success' | 'error'

const props = withDefaults(
  defineProps<{
    state?: ActionButtonState
    variant?: 'primary' | 'secondary' | 'danger'
    type?: 'button' | 'submit' | 'reset'
    disabled?: boolean
    successText?: string
    loadingText?: string
  }>(),
  {
    state: 'idle',
    variant: 'primary',
    type: 'button',
    disabled: false,
  },
)

const variantClass = computed(() => {
  if (props.variant === 'secondary') return 'ui-btn-secondary'
  if (props.variant === 'danger') return 'ui-btn-danger'
  return 'ui-btn-primary'
})

const hasIndicator = computed(() => props.state !== 'idle')
</script>

<template>
  <button
    :type="type"
    :disabled="disabled || state === 'loading'"
    :aria-busy="state === 'loading' ? 'true' : undefined"
    :data-state="state"
    class="sp-action-btn cursor-pointer"
    :class="[
      variantClass,
      state === 'success' ? 'sp-action-btn--success' : '',
      state === 'error' ? 'sp-shake-x' : '',
    ]"
  >
    <span
      v-if="hasIndicator || $slots.icon"
      class="relative inline-flex w-4 h-4 items-center justify-center shrink-0"
      aria-hidden="true"
    >
      <Transition name="sp-icon-pop" mode="out-in">
        <span
          v-if="state === 'loading'"
          key="loading"
          class="ui-spinner !w-3.5 !h-3.5 !border-2 !border-current/30 !border-t-current"
        />
        <Check
          v-else-if="state === 'success'"
          key="success"
          class="w-3.5 h-3.5"
          :class="variant === 'primary' ? 'text-current' : 'text-[var(--sp-success-text)]'"
          stroke-width="2.5"
        />
        <AlertCircle
          v-else-if="state === 'error'"
          key="error"
          class="w-3.5 h-3.5"
          :class="variant === 'primary' ? 'text-current' : 'text-[var(--sp-danger-text)]'"
          stroke-width="2.2"
        />
        <span v-else key="idle" class="inline-flex items-center justify-center">
          <slot name="icon" />
        </span>
      </Transition>
    </span>
    <span class="inline-flex items-center justify-center gap-1.5 min-w-0">
      <template v-if="state === 'loading' && loadingText">{{ loadingText }}</template>
      <template v-else-if="state === 'success' && successText">{{ successText }}</template>
      <slot v-else />
    </span>
  </button>
</template>

<style scoped>
.sp-action-btn {
  transition:
    background-color 180ms var(--sp-ease-snappy),
    border-color 180ms var(--sp-ease-snappy),
    color 180ms var(--sp-ease-snappy),
    box-shadow 180ms var(--sp-ease-snappy),
    transform 120ms var(--sp-ease-snappy),
    opacity 150ms var(--sp-ease-snappy);
}
.sp-action-btn--success:not(.ui-btn-primary) {
  border-color: color-mix(in srgb, var(--sp-success) 48%, transparent);
  color: var(--sp-success-text);
  background: var(--sp-success-soft);
}
</style>
