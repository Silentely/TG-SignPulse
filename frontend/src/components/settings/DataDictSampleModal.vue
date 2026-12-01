<script setup lang="ts">
/**
 * 数据字典抽样测试弹窗：支持随机与轮询模式切换并实时预览抽取词条。
 */
import { Play, Sparkles, X, RefreshCw } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'

defineProps<{
  open: boolean
  dictName: string
  mode: 'random' | 'round_robin'
  result: string
  sampling: boolean
}>()

const emit = defineEmits<{
  (e: 'update:mode', value: 'random' | 'round_robin'): void
  (e: 'close'): void
  (e: 'sample'): void
}>()

const { t } = useI18n()

const selectMode = (nextMode: 'random' | 'round_robin') => {
  emit('update:mode', nextMode)
  emit('sample')
}
</script>

<template>
  <div
    v-if="open"
    class="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50 backdrop-blur-xs"
    role="dialog"
    aria-modal="true"
  >
    <div class="ui-card w-full max-w-md p-6 space-y-4 shadow-xl border border-[var(--sp-border)]">
      <div class="flex items-center justify-between border-b border-[var(--sp-border)] pb-3">
        <div class="flex items-center gap-2">
          <Sparkles class="w-4 h-4 text-[var(--sp-accent)]" />
          <h3 class="text-sm font-semibold text-[var(--sp-text)] font-semibold">
            {{ t('settings.dataDictSample') }} - {{ dictName }}
          </h3>
        </div>
        <button
          type="button"
          class="text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]"
          @click="emit('close')"
        >
          <X class="w-4 h-4" />
        </button>
      </div>

      <div class="flex items-center gap-4 text-xs">
        <label class="flex items-center gap-1.5 cursor-pointer">
          <input
            :checked="mode === 'random'"
            type="radio"
            name="data-dict-sample-mode"
            value="random"
            class="accent-[var(--sp-accent)]"
            @change="selectMode('random')"
          >
          <span>{{ t('settings.dataDictSampleRandom') }}</span>
        </label>
        <label class="flex items-center gap-1.5 cursor-pointer">
          <input
            :checked="mode === 'round_robin'"
            type="radio"
            name="data-dict-sample-mode"
            value="round_robin"
            class="accent-[var(--sp-accent)]"
            @change="selectMode('round_robin')"
          >
          <span>{{ t('settings.dataDictSampleRoundRobin') }}</span>
        </label>
      </div>

      <div class="p-3.5 rounded-[var(--sp-radius-lg)] bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] min-h-[4rem] flex flex-col justify-center">
        <div v-if="sampling" class="flex items-center gap-2 text-xs text-[var(--sp-text-muted)]">
          <RefreshCw class="w-3.5 h-3.5 animate-spin" />
          {{ t('common.loading') }}
        </div>
        <div v-else-if="result" class="text-xs font-medium text-[var(--sp-text-secondary)] whitespace-pre-wrap break-words">
          {{ result }}
        </div>
        <div v-else class="text-xs text-[var(--sp-text-muted)]">
          {{ t('common.noData') }}
        </div>
      </div>

      <div class="flex justify-end gap-2 pt-2 border-t border-[var(--sp-border)]">
        <button
          type="button"
          class="ui-btn-secondary !px-4 !py-1.5 !text-xs"
          @click="emit('close')"
        >
          {{ t('common.close') }}
        </button>
        <button
          type="button"
          class="ui-btn-primary !px-4 !py-1.5 !text-xs flex items-center gap-1"
          :disabled="sampling"
          @click="emit('sample')"
        >
          <Play class="w-3 h-3" />
          <span>{{ t('settings.dataDictSample') }}</span>
        </button>
      </div>
    </div>
  </div>
</template>
