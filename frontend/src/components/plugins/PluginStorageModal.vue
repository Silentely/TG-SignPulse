<script setup lang="ts">
import { Copy, Database, RefreshCw, Trash2 } from '@lucide/vue'
import Modal from '../Modal.vue'
import PluginWorkspaceTabs from './PluginWorkspaceTabs.vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

const { t } = useI18n()
const {
  isStorageModalOpen,
  currentStoragePlugin,
  storageLoading,
  storageClearing,
  storageData,
  selectedStorageNamespace,
  visibleStorageRecords,
  refreshPluginStorage,
  handleDeleteStorageKey,
  handleClearAllStorage,
  copyStorageValue,
} = usePluginsCenterContext()
</script>

<template>
  <Modal
    :is-open="isStorageModalOpen"
    :title="t('settings.pluginsStorageTitle', { name: currentStoragePlugin?.name || '' })"
    variant="drawer"
    size="xl"
    @close="isStorageModalOpen = false"
  >
    <template #subheader>
      <PluginWorkspaceTabs
        v-if="currentStoragePlugin?.name"
        active="storage"
        :plugin-name="currentStoragePlugin.name"
      />
    </template>

    <div class="space-y-3.5 text-xs">
      <!-- 头部统计与操作 -->
      <div class="flex items-center justify-between gap-2 pb-2.5 border-b border-[var(--sp-border)] flex-wrap">
        <div class="flex items-center gap-2 text-[11px] font-mono sp-tabular">
          <span class="px-2 py-0.5 rounded bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)]">
            {{ t('settings.pluginsStorageTotalRecords', { count: storageData?.total_records ?? 0 }) }}
          </span>
          <span class="px-2 py-0.5 rounded bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)]">
            {{ t('settings.pluginsStorageTotalNamespaces', { count: storageData?.namespaces?.length ?? 0 }) }}
          </span>
        </div>

        <div class="flex items-center gap-2">
          <button
            type="button"
            class="ui-btn-secondary !py-1 !px-2.5 !text-[11px] inline-flex items-center gap-1"
            :disabled="storageLoading"
            @click="refreshPluginStorage"
          >
            <RefreshCw class="w-3 h-3" :class="{ 'animate-spin': storageLoading }" />
            <span>{{ t('settings.pluginsReload') }}</span>
          </button>
          <button
            type="button"
            class="ui-btn-secondary !py-1 !px-2.5 !text-[11px] inline-flex items-center gap-1 text-[var(--sp-danger-text)] border-[var(--sp-danger)]/35 hover:bg-[var(--sp-danger-soft)]"
            :disabled="storageClearing || !(storageData?.total_records)"
            @click="handleClearAllStorage"
          >
            <Trash2 class="w-3 h-3" />
            <span>{{ storageClearing ? t('common.loading') : t('settings.pluginsStorageClearAll') }}</span>
          </button>
        </div>
      </div>

      <!-- 命名空间标签筛选 -->
      <div v-if="(storageData?.namespaces?.length ?? 0) > 1" class="flex items-center gap-1.5 flex-wrap">
        <button
          type="button"
          class="px-2 py-0.5 rounded text-[11px] font-mono transition-colors"
          :class="selectedStorageNamespace === 'all'
            ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)] font-semibold'
            : 'bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]'"
          @click="selectedStorageNamespace = 'all'"
        >
          {{ t('settings.pluginsStorageFilterAll') }}
        </button>
        <button
          v-for="ns in storageData?.namespaces"
          :key="ns.namespace"
          type="button"
          class="px-2 py-0.5 rounded text-[11px] font-mono transition-colors inline-flex items-center gap-1"
          :class="selectedStorageNamespace === ns.namespace
            ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)] font-semibold'
            : 'bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]'"
          @click="selectedStorageNamespace = ns.namespace"
        >
          <span class="truncate max-w-[160px]">{{ ns.namespace }}</span>
          <span
            class="text-[9px] px-1 py-0.5 rounded"
            :class="ns.is_test ? 'bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)]' : 'bg-[var(--sp-success-soft)] text-[var(--sp-success-text)]'"
          >
            {{ ns.is_test ? t('settings.pluginsStorageIsTest') : t('settings.pluginsStorageIsProd') }}
          </span>
          <span class="opacity-75 text-[10px] sp-tabular">({{ ns.records.length }})</span>
        </button>
      </div>

      <!-- 加载中 -->
      <div v-if="storageLoading && !storageData" class="py-8 text-center text-[var(--sp-text-muted)] flex items-center justify-center gap-2">
        <RefreshCw class="w-4 h-4 animate-spin text-[var(--sp-accent)]" />
        <span>{{ t('common.loading') }}</span>
      </div>

      <!-- 空状态 -->
      <div v-else-if="!visibleStorageRecords.length" class="py-10 text-center text-[var(--sp-text-muted)] space-y-2">
        <Database class="w-8 h-8 mx-auto text-[var(--sp-text-muted)]" />
        <p>{{ t('settings.pluginsStorageEmpty') }}</p>
      </div>

      <!-- 记录列表 -->
      <div v-else class="space-y-2">
        <div
          v-for="(item, idx) in visibleStorageRecords"
          :key="idx"
          class="p-2.5 rounded border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] space-y-1.5"
        >
          <div class="flex items-center justify-between gap-2 flex-wrap text-[11px]">
            <div class="flex items-center gap-2 flex-wrap">
              <span class="font-mono font-bold text-[var(--sp-text)]">{{ item.record.key }}</span>
              <span class="text-[10px] font-mono px-1.5 py-0.5 rounded bg-[var(--sp-surface-muted)] text-[var(--sp-text-muted)]">
                {{ item.namespace }}
              </span>
              <span
                v-if="item.is_test"
                class="text-[9px] px-1 py-0.5 rounded bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)] font-medium"
              >
                {{ t('settings.pluginsStorageIsTest') }}
              </span>
            </div>

            <div class="flex items-center gap-2">
              <span
                class="text-[10px] font-mono sp-tabular px-1.5 py-0.5 rounded"
                :class="item.record.expires_at ? 'bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)] border border-[var(--sp-warning)]/30' : 'bg-[var(--sp-surface-muted)] text-[var(--sp-text-muted)]'"
              >
                {{ item.record.expires_at ? `TTL: ${Math.round(item.record.ttl_remaining ?? 0)}s` : t('settings.pluginsStoragePermanent') }}
              </span>
              <button
                type="button"
                class="text-[var(--sp-text-muted)] hover:text-[var(--sp-info-text)] transition-colors p-0.5 cursor-pointer"
                :title="t('common.copy')"
                :aria-label="t('common.copy')"
                @click="copyStorageValue(item.record.value)"
              >
                <Copy class="w-3 h-3" />
              </button>
              <button
                type="button"
                class="text-[var(--sp-text-muted)] hover:text-[var(--sp-danger-text)] transition-colors p-0.5 cursor-pointer"
                :title="t('settings.pluginsStorageDeleteKey')"
                :aria-label="t('settings.pluginsStorageDeleteKey')"
                @click="handleDeleteStorageKey(item.namespace, item.record.key)"
              >
                <Trash2 class="w-3 h-3" />
              </button>
            </div>
          </div>

          <!-- 值渲染 -->
          <pre class="p-2 rounded bg-[var(--sp-terminal-bg)] border border-[var(--sp-terminal-border)] text-[var(--sp-terminal-text)] font-mono text-[11px] overflow-x-auto max-h-32 custom-scrollbar select-text">{{ typeof item.record.value === 'object' ? JSON.stringify(item.record.value, null, 2) : item.record.value }}</pre>
        </div>
      </div>
    </div>

    <template #footer>
      <button
        type="button"
        class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs cursor-pointer"
        @click="isStorageModalOpen = false"
      >
        {{ t('common.close') }}
      </button>
    </template>
  </Modal>
</template>
