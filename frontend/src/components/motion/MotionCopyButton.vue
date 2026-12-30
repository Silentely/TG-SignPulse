<script setup lang="ts">
/**
 * MotionCopyButton：源自 Magic UI 的复制微交互按钮。
 * - Copy ↔ Check 居中弹簧形变切换 + 信号青微脉冲环，宽度稳定不跳动
 * - 内部统一调用 copyToClipboard，并自动管理定时复位与卸载清理
 */
import { computed, onUnmounted, ref, watch } from 'vue'
import { Check, Copy } from '@lucide/vue'
import { copyToClipboard } from '../../lib/clipboard'
import { useToast } from '../../composables/useToast'

const props = withDefaults(
  defineProps<{
    text: string
    label?: string
    copiedLabel?: string
    iconOnly?: boolean
    variant?: 'secondary' | 'primary' | 'terminal'
    showToast?: boolean
    toastSuccessText?: string
    toastErrorText?: string
    resetMs?: number
    title?: string
    ariaLabel?: string
  }>(),
  {
    iconOnly: false,
    variant: 'secondary',
    showToast: false,
    resetMs: 1600,
  },
)

const emit = defineEmits<{
  (e: 'copied', ok: boolean): void
}>()

const toast = useToast()
const copied = ref(false)
let resetTimer: number | undefined
let copySeq = 0

const clearResetTimer = () => {
  if (resetTimer !== undefined) {
    window.clearTimeout(resetTimer)
    resetTimer = undefined
  }
}

watch(
  () => props.text,
  () => {
    copySeq += 1
    clearResetTimer()
    copied.value = false
  },
)

const variantClass = computed(() => {
  if (props.variant === 'primary') return 'ui-btn-primary sp-copy-btn--primary'
  if (props.variant === 'terminal') {
    return 'inline-flex items-center justify-center gap-1 p-1.5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-terminal-surface)] border border-[var(--sp-terminal-border)] text-[var(--sp-terminal-muted)] hover:text-[var(--sp-terminal-text)] hover:border-[var(--sp-terminal-accent-border)] transition-colors'
  }
  return 'ui-btn-secondary sp-copy-btn--secondary'
})

const handleCopy = async () => {
  if (!props.text) return
  const seq = ++copySeq
  const ok = await copyToClipboard(props.text).catch(() => false)
  if (seq !== copySeq) return

  clearResetTimer()
  copied.value = ok
  if (ok) {
    if (props.showToast && props.toastSuccessText) toast.success(props.toastSuccessText)
    resetTimer = window.setTimeout(() => {
      copied.value = false
      resetTimer = undefined
    }, props.resetMs)
  } else if (props.showToast && props.toastErrorText) {
    toast.error(props.toastErrorText)
  }
  emit('copied', ok)
}

onUnmounted(() => {
  copySeq += 1
  clearResetTimer()
})
</script>

<template>
  <button
    type="button"
    class="sp-copy-btn relative inline-flex items-center justify-center gap-1.5 cursor-pointer"
    :class="[
      variantClass,
      variant === 'terminal' ? 'sp-copy-btn--terminal' : '',
      copied ? 'sp-copy-btn--copied' : '',
    ]"
    :title="title || (copied ? copiedLabel : label)"
    :aria-label="ariaLabel || (copied ? copiedLabel : label)"
    @click="handleCopy"
  >
    <span class="relative inline-flex w-3.5 h-3.5 items-center justify-center shrink-0">
      <Transition name="sp-icon-pop" mode="out-in">
        <Check
          v-if="copied"
          key="check"
          class="w-3.5 h-3.5"
          :class="variant === 'terminal' ? 'text-[var(--sp-terminal-success)]' : variant === 'primary' ? 'text-current' : 'text-[var(--sp-success-text)]'"
          stroke-width="2.5"
        />
        <Copy v-else key="copy" class="w-3.5 h-3.5" />
      </Transition>
      <span
        v-if="copied"
        class="sp-copy-ring pointer-events-none"
        :class="variant === 'terminal' ? 'sp-copy-ring--terminal' : variant === 'primary' ? 'sp-copy-ring--primary' : ''"
        aria-hidden="true"
      />
    </span>
    <span v-if="!iconOnly && (label || copiedLabel)" class="whitespace-nowrap">
      {{ copied ? (copiedLabel || label) : label }}
    </span>
  </button>
</template>

<style scoped>
.sp-copy-btn.sp-copy-btn--primary {
  padding: 0.375rem 0.75rem;
  font-size: 0.75rem;
}
.sp-copy-btn.sp-copy-btn--secondary {
  padding: 0.25rem 0.625rem;
  font-size: 11px;
}
.sp-copy-btn--copied.ui-btn-secondary {
  border-color: color-mix(in srgb, var(--sp-success) 45%, transparent);
  color: var(--sp-success-text);
  background: var(--sp-success-soft);
}
.sp-copy-btn--copied.sp-copy-btn--terminal {
  border-color: color-mix(in srgb, var(--sp-terminal-success) 55%, transparent);
  color: var(--sp-terminal-success);
}
.sp-copy-ring {
  position: absolute;
  inset: -4px;
  border-radius: 999px;
  border: 1.5px solid var(--sp-success);
  opacity: 0;
  animation: sp-copy-pulse 420ms var(--sp-ease-out) forwards;
}
.sp-copy-ring--primary {
  border-color: currentColor;
}
.sp-copy-ring--terminal {
  border-color: var(--sp-terminal-success);
}
@keyframes sp-copy-pulse {
  0% {
    transform: scale(0.6);
    opacity: 0.7;
  }
  100% {
    transform: scale(1.55);
    opacity: 0;
  }
}
@media (prefers-reduced-motion: reduce) {
  .sp-copy-ring {
    animation: none;
    display: none;
  }
}
</style>
