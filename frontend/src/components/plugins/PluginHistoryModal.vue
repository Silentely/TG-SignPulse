<script setup lang="ts">
import { Copy, RefreshCw, Trash2 } from 'lucide-vue-next'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

const { t } = useI18n()
const {
  isHistoryModalOpen,
  historyPluginName,
  executionHistory,
  loadingHistory,
  clearingHistory,
  handleCopyHistoryLogs,
  handleClearHistory,
  triggerTypeLabel,
} = usePluginsCenterContext()
</script>

<template>
  <Modal
    :is-open="isHistoryModalOpen"
    :title="t('settings.pluginsHistoryTitle', { name: historyPluginName })"
    @close="isHistoryModalOpen = false"
  >
    <div class="space-y-3 text-xs max-h-[60vh] overflow-y-auto pr-1">
      <!-- 历史操作工具栏 -->
      <div v-if="executionHistory.length" class="flex items-center justify-between gap-2 pb-2 border-b border-[var(--sp-border)]">
        <span class="text-[11px] text-[var(--sp-text-muted)] font-mono">{{ t('settings.pluginsHistoryCount', { n: executionHistory.length }) }}</span>
        <div class="flex items-center gap-2">
          <button
            type="button"
            class="ui-btn-secondary !py-1 !px-2.5 !text-[11px] inline-flex items-center gap-1 text-[var(--sp-info-text)]"
            @click="handleCopyHistoryLogs"
          >
            <Copy class="w-3 h-3" />
            <span>{{ t('settings.pluginsHistoryExport') }}</span>
          </button>
          <button
            type="button"
            class="ui-btn-secondary !py-1 !px-2.5 !text-[11px] inline-flex items-center gap-1 text-[var(--sp-danger-text)] hover:bg-[var(--sp-danger-soft)]"
            :disabled="clearingHistory"
            @click="handleClearHistory"
          >
            <Trash2 class="w-3 h-3" />
            <span>{{ clearingHistory ? t('common.loading') : t('settings.pluginsHistoryClear') }}</span>
          </button>
        </div>
      </div>
      <div v-if="loadingHistory" class="py-8 text-center text-[var(--sp-text-muted)] flex items-center justify-center gap-2">
        <RefreshCw class="w-4 h-4 animate-spin text-[var(--sp-accent)]" />
        <span>{{ t('common.loading') }}</span>
      </div>
      <div v-else-if="!executionHistory.length" class="py-8 text-center text-[var(--sp-text-muted)]">
        {{ t('settings.pluginsHistoryEmpty') }}
      </div>
      <div v-else class="space-y-2">
        <div
          v-for="(rec, idx) in executionHistory"
          :key="idx"
          class="p-2.5 rounded border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] space-y-1.5"
        >
          <div class="flex items-center justify-between gap-2 flex-wrap text-[11px] font-mono">
            <div class="flex items-center gap-2">
              <span
                class="px-1.5 py-0.2 rounded text-[10px] font-medium"
                :class="rec.success ? 'bg-[var(--sp-success-soft)] text-[var(--sp-success-text)]' : 'bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)]'"
              >
                {{ rec.success ? t('common.success') : t('common.failed') }}
              </span>
              <span class="text-[var(--sp-text-muted)]">{{ rec.timestamp }}</span>
              <span class="text-[var(--sp-text-muted)]">({{ rec.duration_ms }} ms)</span>
            </div>
            <span class="text-[var(--sp-text-muted)] text-[10px]">
              {{ triggerTypeLabel(rec.trigger_type) }}
            </span>
          </div>
          <div v-if="rec.error" class="text-[var(--sp-danger-text)] text-[10px] font-mono break-all bg-[var(--sp-danger-soft)] p-1.5 rounded">
            {{ rec.error }}
          </div>
          <div v-if="rec.log_summary" class="text-[var(--sp-text-secondary)] text-[10px] font-mono break-all line-clamp-2">
            {{ rec.log_summary }}
          </div>
        </div>
      </div>
    </div>
  </Modal>
</template>
