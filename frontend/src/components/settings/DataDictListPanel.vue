<script setup lang="ts">
/**
 * 我的字典列表区：支持按名称/备注过滤、限高滚动展示使用次数角标及抽样/编辑/删除操作。
 */
import { computed, ref } from 'vue'
import { Trash2, Edit2, Sparkles, RefreshCw, Layers } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import type { DataDictMeta, DataDictStats } from '../../lib/api/data-dict'

const props = defineProps<{
  dicts: DataDictMeta[]
  loading: boolean
  stats: DataDictStats | null
}>()

const emit = defineEmits<{
  (e: 'sample', name: string): void
  (e: 'edit', name: string): void
  (e: 'delete', name: string): void
}>()

const { t } = useI18n()

const dictQuery = ref('')

const filteredDicts = computed(() => {
  const list = Array.isArray(props.dicts) ? props.dicts : []
  const query = dictQuery.value.trim().toLowerCase()
  if (!query) return list
  return list.filter(
    (dict) =>
      dict.name.toLowerCase().includes(query) ||
      (dict.remark || '').toLowerCase().includes(query),
  )
})

const usageOf = (name: string): number | null => {
  const value = props.stats?.dicts?.[name]?.count
  return typeof value === 'number' ? value : null
}
</script>

<template>
  <div class="min-w-0">
    <!-- Dicts list -->
    <div class="mt-1 mb-2 flex items-center justify-between gap-2">
      <h3 class="min-w-0 truncate text-xs font-medium text-[var(--sp-text-secondary)]">
        {{ t('settings.dataDictListTitle') }}
        <span class="ml-1 text-[10px] font-normal text-[var(--sp-text-muted)]">
          {{ t('settings.dataDictListSummary', { count: dicts.length || 0 }) }}
        </span>
      </h3>
      <input
        v-if="(dicts.length || 0) > 5"
        v-model="dictQuery"
        type="text"
        class="ui-input !h-7 !px-2 !text-[11px] !w-24 sm:!w-36 shrink-0"
        :placeholder="t('settings.dataDictSearchPlaceholder')"
        :aria-label="t('settings.dataDictSearchPlaceholder')"
      >
    </div>

    <div v-if="loading && dicts.length === 0" class="py-6 text-center text-xs text-[var(--sp-text-muted)]">
      <RefreshCw class="w-4 h-4 animate-spin mx-auto mb-2 opacity-60" />
      {{ t('common.loading') }}
    </div>

    <div v-else-if="dicts.length === 0" class="py-8 text-center text-xs text-[var(--sp-text-muted)] border border-dashed border-[var(--sp-border)] rounded-[var(--sp-radius-lg)]">
      <Layers class="w-6 h-6 mx-auto mb-2 text-[var(--sp-text-muted)]" />
      {{ t('settings.dataDictEmpty') }}
    </div>

    <div v-else-if="filteredDicts.length === 0" class="py-6 text-center text-xs text-[var(--sp-text-muted)] border border-dashed border-[var(--sp-border)] rounded-[var(--sp-radius-lg)]">
      {{ t('settings.dataDictSearchEmpty') }}
    </div>

    <div v-else class="max-h-[min(60vh,420px)] overflow-y-auto pr-1 -mr-1 space-y-3">
      <div
        v-for="dict in filteredDicts"
        :key="dict.name"
        class="p-3.5 border border-[var(--sp-border)] rounded-[var(--sp-radius-lg)] bg-[var(--sp-surface-subtle)] hover:border-[var(--sp-border-strong)] transition-colors flex flex-col sm:flex-row sm:items-center justify-between gap-3"
      >
        <div class="min-w-0 flex-1">
          <div class="flex items-center gap-2 flex-wrap">
            <span class="font-mono font-semibold text-sm text-[var(--sp-info-text)]">
              {{ dict.name }}
            </span>
            <span class="ui-badge ui-badge-accent">
              {{ t('settings.dataDictCount', { count: dict.count }) }}
            </span>
            <span
              v-if="(usageOf(dict.name) ?? 0) > 0"
              class="ui-badge ui-badge-success"
              :title="t('settings.dataDictStatsDraws')"
            >
              {{ t('settings.dataDictUsage', { count: usageOf(dict.name) }) }}
            </span>
            <span
              v-else-if="stats"
              class="ui-badge ui-badge-neutral"
            >
              {{ t('settings.dataDictUsageNever') }}
            </span>
            <span v-if="dict.updated_at" class="text-[10px] font-mono sp-tabular text-[var(--sp-text-muted)]">
              {{ dict.updated_at.replace('T', ' ').slice(0, 19) }}
            </span>
          </div>
          <p v-if="dict.remark" class="text-xs text-[var(--sp-text-secondary)] mt-1 truncate">
            {{ dict.remark }}
          </p>
          <div class="mt-1 text-[11px] font-mono text-[var(--sp-text-muted)] select-all">
            &#123;dict:{{ dict.name }}&#125; &middot; &#123;dict:{{ dict.name }}:round_robin&#125;
          </div>
        </div>

        <div class="flex items-center gap-1.5 shrink-0 self-end sm:self-center">
          <button
            type="button"
            class="ui-btn-secondary !p-1.5 !text-xs text-[var(--sp-text-secondary)] hover:text-[var(--sp-info-text)]"
            :title="t('settings.dataDictSample')"
            :aria-label="t('settings.dataDictSample')"
            @click="emit('sample', dict.name)"
          >
            <Sparkles class="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            class="ui-btn-secondary !p-1.5 !text-xs text-[var(--sp-text-secondary)] hover:text-[var(--sp-success-text)]"
            :title="t('settings.dataDictEdit')"
            :aria-label="t('settings.dataDictEdit')"
            @click="emit('edit', dict.name)"
          >
            <Edit2 class="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            class="ui-btn-secondary !p-1.5 !text-xs text-[var(--sp-danger-text)] hover:bg-[var(--sp-danger-soft)] hover:border-[var(--sp-danger)]/40"
            :title="t('tasks.delete')"
            :aria-label="t('tasks.delete')"
            @click="emit('delete', dict.name)"
          >
            <Trash2 class="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
