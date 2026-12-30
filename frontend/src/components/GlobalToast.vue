<script setup lang="ts">
import { X, CheckCircle2, AlertCircle, AlertTriangle, Info } from '@lucide/vue'
import { useToast, type ToastItem } from '../composables/useToast'
import { useI18n } from '../composables/useI18n'
import LiquidGlassSurface from './motion/LiquidGlassSurface.vue'

const { toasts, dismiss, pause, resume } = useToast()
const { t } = useI18n()

const handleAction = (toast: ToastItem) => {
  toast.action?.onClick()
  dismiss(toast.id)
}
</script>

<template>
  <Teleport to="body">
    <div class="fixed bottom-20 left-4 right-4 sm:left-auto sm:bottom-20 sm:right-6 z-[200] flex flex-col gap-2 pointer-events-none sm:max-w-sm w-auto sm:w-[24rem]">
      <TransitionGroup name="sp-toast" move-class="sp-list-move">
        <LiquidGlassSurface
          v-for="toast in toasts"
          :key="toast.id"
          intensity="medium"
          :bevel-scale="12"
          radius-class="rounded-[var(--sp-radius-md)]"
          :role="toast.type === 'error' ? 'alert' : 'status'"
          :aria-live="toast.type === 'error' ? 'assertive' : 'polite'"
          aria-atomic="true"
          class="pointer-events-auto flex items-start gap-2.5 px-3.5 py-3 text-sm text-[var(--sp-text)]"
          @mouseenter="pause(toast.id)"
          @mouseleave="resume(toast.id)"
          @touchstart="pause(toast.id)"
          @touchend="resume(toast.id)"
          @touchcancel="resume(toast.id)"
          :class="{
            '!border-[var(--sp-border)]': toast.type === 'info',
            '!border-[var(--sp-success)]/40': toast.type === 'success',
            '!border-[var(--sp-danger)]/45': toast.type === 'error',
            '!border-[var(--sp-warning)]/45': toast.type === 'warning',
          }"
        >
          <CheckCircle2
            v-if="toast.type === 'success'"
            class="w-4 h-4 shrink-0 mt-0.5 text-[var(--sp-success-text)]"
          />
          <AlertCircle
            v-else-if="toast.type === 'error'"
            class="w-4 h-4 shrink-0 mt-0.5 text-[var(--sp-danger-text)]"
          />
          <AlertTriangle
            v-else-if="toast.type === 'warning'"
            class="w-4 h-4 shrink-0 mt-0.5 text-[var(--sp-warning-text)]"
          />
          <Info
            v-else
            class="w-4 h-4 shrink-0 mt-0.5 text-[var(--sp-accent)]"
          />
          <div class="flex-1 min-w-0">
            <div class="break-words leading-relaxed font-medium text-[13px]">
              {{ toast.count > 1 ? `${toast.message} ×${toast.count}` : toast.message }}
            </div>
            <div
              v-if="toast.description"
              class="mt-1 text-xs text-[var(--sp-text-secondary)] whitespace-pre-wrap break-words leading-relaxed font-normal"
            >
              {{ toast.description }}
            </div>
            <button
              v-if="toast.action"
              type="button"
              class="mt-1.5 inline-flex items-center text-xs font-medium text-[var(--sp-accent-text)] hover:underline focus-visible:underline cursor-pointer"
              @click="handleAction(toast)"
            >
              {{ toast.action.label }}
            </button>
          </div>
          <button
            type="button"
            class="shrink-0 mt-0.5 p-0.5 rounded-[var(--sp-radius-sm)] text-[var(--sp-text-muted)] opacity-60 hover:opacity-100 hover:text-[var(--sp-text)] focus-visible:opacity-100 focus-visible:ring-2 focus-visible:ring-[var(--sp-accent)] transition-opacity cursor-pointer"
            :aria-label="t('common.close')"
            @click="dismiss(toast.id)"
          >
            <X class="w-3.5 h-3.5" />
          </button>
        </LiquidGlassSurface>
      </TransitionGroup>
    </div>
  </Teleport>
</template>

<style scoped>
.sp-toast-enter-active {
  transition: transform 240ms var(--sp-ease-spring), opacity 180ms var(--sp-ease-out);
}
.sp-toast-leave-active {
  transition: transform 150ms var(--sp-ease-in), opacity 140ms var(--sp-ease-in);
}
.sp-toast-enter-from,
.sp-toast-leave-to {
  opacity: 0;
  transform: translate3d(0, 8px, 0) scale(0.96);
}
.sp-toast-enter-to,
.sp-toast-leave-from {
  opacity: 1;
  transform: translate3d(0, 0, 0) scale(1);
}
@media (prefers-reduced-motion: reduce) {
  .sp-toast-enter-active,
  .sp-toast-leave-active {
    transition-duration: 0.01ms;
  }
  .sp-toast-enter-from,
  .sp-toast-leave-to {
    transform: none;
  }
}
</style>
