<script setup lang="ts">
import { RefreshCw } from 'lucide-vue-next'
import { useI18n } from '../composables/useI18n'

defineProps<{
  message?: string
  loading?: boolean
}>()

const emit = defineEmits<{ (e: 'retry'): void }>()
const { t } = useI18n()
</script>

<template>
  <div
    class="flex flex-col sm:flex-row sm:items-center gap-3 p-4 ui-card !border-[var(--sp-warning)]/35 !bg-[var(--sp-warning-soft)]"
    role="alert"
  >
    <div class="flex-1 min-w-0">
      <p class="text-sm text-[var(--sp-warning-text)] font-medium">
        {{ message || t('common.loadFailed') }}
      </p>
      <p class="text-xs text-[var(--sp-text-secondary)] mt-0.5">
        {{ t('common.retryHint') }}
      </p>
    </div>
    <button
      type="button"
      class="ui-btn-secondary !px-3 !py-1.5 !text-xs shrink-0 cursor-pointer"
      :disabled="loading"
      @click="emit('retry')"
    >
      <RefreshCw class="w-3.5 h-3.5" :class="{ 'animate-spin': loading }" />
      {{ t('common.retry') }}
    </button>
  </div>
</template>
