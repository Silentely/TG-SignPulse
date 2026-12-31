<script setup lang="ts">
import { useI18n } from '../../composables/useI18n'

defineProps<{ outputs?: Record<string, unknown> }>()
const { t } = useI18n()
</script>

<template>
  <div v-if="outputs && Object.keys(outputs).length" class="p-2 bg-[var(--sp-surface)] rounded border border-[var(--sp-border)]">
    <span class="text-[10px] text-[var(--sp-text-muted)]">{{ t('settings.pluginsStructuredOutput') }}</span>
    <pre class="mt-0.5 max-h-36 overflow-auto whitespace-pre-wrap break-all font-mono text-xs">{{ JSON.stringify(outputs, null, 2) }}</pre>
  </div>
</template>
