<script setup lang="ts">
import { X, CheckCircle2, AlertCircle, AlertTriangle, Info } from '@lucide/vue'
import { useToast, type ToastItem } from '../composables/useToast'
import { useI18n } from '../composables/useI18n'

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
      <TransitionGroup
        enter-active-class="transition duration-200 ease-out motion-reduce:transition-none"
        enter-from-class="opacity-0 translate-y-2 scale-95 motion-reduce:translate-y-0 motion-reduce:scale-100"
        enter-to-class="opacity-100 translate-y-0 scale-100"
        leave-active-class="transition duration-150 ease-in motion-reduce:transition-none"
        leave-from-class="opacity-100 translate-y-0 scale-100"
        leave-to-class="opacity-0 translate-y-2 scale-95 motion-reduce:translate-y-0 motion-reduce:scale-100"
      >
        <div
          v-for="toast in toasts"
          :key="toast.id"
          :role="toast.type === 'error' ? 'alert' : 'status'"
          :aria-live="toast.type === 'error' ? 'assertive' : 'polite'"
          aria-atomic="true"
          class="pointer-events-auto flex items-start gap-2.5 px-3.5 py-3 text-sm rounded-[var(--sp-radius-md)] shadow-[var(--sp-shadow-lg)] border backdrop-blur-md"
          @mouseenter="pause(toast.id)"
          @mouseleave="resume(toast.id)"
          @touchstart="pause(toast.id)"
          @touchend="resume(toast.id)"
          @touchcancel="resume(toast.id)"
          :class="{
            'bg-[var(--sp-surface-elevated)]/95 border-[var(--sp-border)] text-[var(--sp-text)]': toast.type === 'info',
            'bg-[var(--sp-surface-elevated)]/95 border-[var(--sp-success)]/35 text-[var(--sp-text)]': toast.type === 'success',
            'bg-[var(--sp-surface-elevated)]/95 border-[var(--sp-danger)]/40 text-[var(--sp-text)]': toast.type === 'error',
            'bg-[var(--sp-surface-elevated)]/95 border-[var(--sp-warning)]/40 text-[var(--sp-text)]': toast.type === 'warning',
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
        </div>
      </TransitionGroup>
    </div>
  </Teleport>
</template>
