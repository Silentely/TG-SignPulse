<script setup lang="ts">
/**
 * 数据字典抽样测试弹窗：支持随机与轮询模式切换并实时预览抽取词条。
 */
import { computed } from 'vue'
import { Play, Sparkles, RefreshCw } from '@lucide/vue'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'

const props = defineProps<{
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

const modalTitle = computed(() => `${t('settings.dataDictSample')} - ${props.dictName}`)

const selectMode = (nextMode: 'random' | 'round_robin') => {
  emit('update:mode', nextMode)
  emit('sample')
}
</script>

<template>
  <Modal
    :is-open="open"
    :title="modalTitle"
    max-width-class="max-w-md"
    @close="emit('close')"
  >
    <template #header-extra>
      <Sparkles class="w-4 h-4 text-[var(--sp-accent)] shrink-0" aria-hidden="true" />
    </template>

    <div class="space-y-4">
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
    </div>

    <template #footer>
      <button
        type="button"
        class="ui-btn-secondary !px-4 !py-1.5 !text-xs cursor-pointer"
        @click="emit('close')"
      >
        {{ t('common.close') }}
      </button>
      <button
        type="button"
        class="ui-btn-primary !px-4 !py-1.5 !text-xs flex items-center gap-1 cursor-pointer"
        :disabled="sampling"
        @click="emit('sample')"
      >
        <Play class="w-3 h-3" />
        <span>{{ t('settings.dataDictSample') }}</span>
      </button>
    </template>
  </Modal>
</template>
