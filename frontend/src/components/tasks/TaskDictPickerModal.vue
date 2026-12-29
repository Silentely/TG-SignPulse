<script setup lang="ts">
import { computed, ref } from 'vue'
import { BookOpen, RefreshCw } from '@lucide/vue'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import type { BuiltinDataDictMeta, DataDictMeta } from '../../lib/api/data-dict'

const props = withDefaults(defineProps<{
  items?: DataDictMeta[]
  presets?: BuiltinDataDictMeta[]
  loading?: boolean
  failed: boolean
  settingsHref?: string
}>(), {
  presets: () => [],
  loading: false,
  settingsHref: '/settings?section=dict',
})

const emit = defineEmits<{ close: []; insert: [macro: string]; retry: [] }>()
const { t } = useI18n()

const search = ref('')
const selected = ref('')
const modes = ['random', 'round_robin'] as const
const mode = ref<typeof modes[number]>('random')

const normalizedSearch = computed(() => search.value.trim().toLowerCase())
const matchesFilter = (item: { name: string; remark?: string }) => {
  if (!normalizedSearch.value) return true
  return [item.name, item.remark].some(field => field?.toLowerCase().includes(normalizedSearch.value))
}

const matches = computed(() => props.items?.filter(matchesFilter) ?? [])
const presetMatches = computed(() => props.presets.filter(matchesFilter))
const hasAnyDict = computed(() => Boolean(props.items?.length || props.presets.length))
const hasAnyMatch = computed(() => matches.value.length > 0 || presetMatches.value.length > 0)
const choice = computed(() =>
  matches.value.find(item => item.name === selected.value)
  ?? presetMatches.value.find(item => item.name === selected.value),
)

function insert() {
  if (choice.value) emit('insert', '{dict:' + choice.value.name + (mode.value === 'random' ? '}' : ':round_robin}'))
}
</script>

<template>
  <Modal is-open :title="t('taskForm.dictPicker')" max-width-class="max-w-md" @close="emit('close')">
    <div v-if="failed" class="ui-alert-error flex flex-wrap items-center justify-between gap-2" role="alert">
      <span>{{ t('taskForm.dictError') }}</span>
      <button type="button" class="text-xs font-medium underline cursor-pointer shrink-0" @click="emit('retry')">
        {{ t('common.retry') }}
      </button>
    </div>

    <div v-else-if="loading || !items" class="flex items-center justify-center gap-2 py-8 text-xs text-[var(--sp-text-muted)]">
      <span class="ui-spinner !w-4 !h-4 !border-2" aria-hidden="true" />
      <span>{{ t('common.loading') }}</span>
    </div>

    <div v-else-if="!hasAnyDict" class="flex flex-col items-center justify-center text-center py-6 px-4 space-y-3">
      <div class="w-10 h-10 rounded-[var(--sp-radius-md)] bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] flex items-center justify-center text-[var(--sp-text-muted)]">
        <BookOpen class="w-5 h-5" aria-hidden="true" />
      </div>
      <div class="space-y-1">
        <p class="text-sm font-medium text-[var(--sp-text)]">{{ t('taskForm.dictEmptyTitle') }}</p>
        <p class="text-xs text-[var(--sp-text-muted)] leading-relaxed">{{ t('taskForm.dictEmptyNoPresetsHint') }}</p>
      </div>
      <div class="flex flex-wrap items-center justify-center gap-2 pt-1">
        <a
          :href="settingsHref"
          target="_blank"
          rel="noopener noreferrer"
          class="ui-btn-primary !px-3.5 !py-1.5 !text-xs cursor-pointer"
        >
          {{ t('taskForm.dictCreate') }}
        </a>
        <button
          type="button"
          class="ui-icon-btn border border-[var(--sp-border)] bg-[var(--sp-surface-muted)] cursor-pointer"
          :title="t('taskForm.dictRefresh')"
          :aria-label="t('taskForm.dictRefresh')"
          @click="emit('retry')"
        >
          <RefreshCw class="w-3.5 h-3.5" />
        </button>
      </div>
    </div>

    <div v-else class="space-y-3 text-sm">
      <div
        v-if="!items.length && presets.length"
        class="rounded-[var(--sp-radius)] border border-dashed border-[var(--sp-border-strong)] bg-[var(--sp-surface-subtle)] px-3 py-2 text-xs text-[var(--sp-text-secondary)] space-y-1.5"
      >
        <p class="leading-relaxed">{{ t('taskForm.dictEmptyHint') }}</p>
        <div class="flex flex-wrap items-center gap-3">
          <a
            :href="settingsHref"
            target="_blank"
            rel="noopener noreferrer"
            class="font-medium text-[var(--sp-accent-text)] hover:underline"
          >
            {{ t('taskForm.dictCreate') }}
          </a>
          <button
            type="button"
            class="font-medium text-[var(--sp-text-muted)] hover:text-[var(--sp-text)] hover:underline cursor-pointer"
            @click="emit('retry')"
          >
            {{ t('taskForm.dictRefresh') }}
          </button>
        </div>
      </div>

      <div class="flex items-center gap-1.5">
        <input
          v-model="search"
          type="search"
          class="ui-input !h-9 !text-xs !px-2.5 flex-1 min-w-0"
          :placeholder="t('taskForm.dictSearch')"
          :aria-label="t('taskForm.dictSearch')"
        />
        <button
          type="button"
          class="ui-icon-btn !w-9 !h-9 shrink-0 border border-[var(--sp-border)] bg-[var(--sp-surface-muted)] cursor-pointer"
          :title="t('taskForm.dictRefresh')"
          :aria-label="t('taskForm.dictRefresh')"
          @click="emit('retry')"
        >
          <RefreshCw class="w-3.5 h-3.5" />
        </button>
      </div>

      <div class="max-h-72 overflow-y-auto custom-scrollbar rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] divide-y divide-[var(--sp-border-subtle)]">
        <template v-if="matches.length">
          <div v-if="presetMatches.length" class="px-3 py-1.5 text-[10px] font-semibold uppercase tracking-wider text-[var(--sp-text-muted)] bg-[var(--sp-surface)]">
            {{ t('taskForm.dictSectionMine') }}
          </div>
          <label
            v-for="item in matches"
            :key="item.name"
            class="flex items-start gap-2.5 px-3 py-2.5 cursor-pointer transition-colors"
            :class="selected === item.name ? 'bg-[var(--sp-accent-soft)]' : 'hover:bg-[var(--sp-surface)]'"
          >
            <input
              v-model="selected"
              name="dictionary"
              type="radio"
              :value="item.name"
              class="mt-0.5 shrink-0 accent-[var(--sp-accent)] cursor-pointer"
            />
            <span class="min-w-0 flex-1 space-y-0.5">
              <span class="flex flex-wrap items-center gap-1.5">
                <span class="font-mono text-xs font-semibold text-[var(--sp-text)] break-words">{{ item.name }}</span>
                <span class="ui-badge ui-badge-neutral !text-[10px] font-mono tabular-nums">{{ t('settings.dataDictCount', { count: item.count }) }}</span>
              </span>
              <span v-if="item.remark" class="block text-xs text-[var(--sp-text-secondary)] break-words">{{ item.remark }}</span>
            </span>
          </label>
        </template>

        <template v-if="presetMatches.length">
          <div class="px-3 py-1.5 text-[10px] font-semibold uppercase tracking-wider text-[var(--sp-text-muted)] bg-[var(--sp-surface)]">
            {{ t('taskForm.dictSectionBuiltin') }}
          </div>
          <label
            v-for="preset in presetMatches"
            :key="`preset-${preset.name}`"
            class="flex items-start gap-2.5 px-3 py-2.5 cursor-pointer transition-colors"
            :class="selected === preset.name ? 'bg-[var(--sp-accent-soft)]' : 'hover:bg-[var(--sp-surface)]'"
          >
            <input
              v-model="selected"
              name="dictionary"
              type="radio"
              :value="preset.name"
              class="mt-0.5 shrink-0 accent-[var(--sp-accent)] cursor-pointer"
            />
            <span class="min-w-0 flex-1 space-y-0.5">
              <span class="flex flex-wrap items-center gap-1.5">
                <span class="font-mono text-xs font-semibold text-[var(--sp-text)] break-words">{{ preset.name }}</span>
                <span class="ui-badge ui-badge-accent !text-[10px]">{{ t('taskForm.dictBuiltinBadge') }}</span>
                <span class="ui-badge ui-badge-neutral !text-[10px] font-mono tabular-nums">{{ t('settings.dataDictCount', { count: preset.count }) }}</span>
              </span>
              <span v-if="preset.remark" class="block text-xs text-[var(--sp-text-secondary)] break-words">{{ preset.remark }}</span>
            </span>
          </label>
        </template>

        <p v-if="!hasAnyMatch" class="px-3 py-6 text-center text-xs text-[var(--sp-text-muted)]">
          {{ t('taskForm.dictNoMatch') }}
        </p>
      </div>

      <fieldset class="rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] px-3 py-2.5 space-y-1.5">
        <legend class="px-1 text-xs font-medium text-[var(--sp-text)]">{{ t('taskForm.dictMode') }}</legend>
        <div class="flex flex-wrap gap-x-5 gap-y-1.5">
          <label v-for="option in modes" :key="option" class="inline-flex items-center gap-2 text-xs text-[var(--sp-text)] cursor-pointer">
            <input
              v-model="mode"
              name="selection-mode"
              type="radio"
              :value="option"
              class="accent-[var(--sp-accent)] cursor-pointer"
            />
            <span>{{ t('taskForm.' + option) }}</span>
          </label>
        </div>
        <p class="text-[11px] leading-relaxed text-[var(--sp-text-muted)]">{{ t('taskForm.' + mode + 'Hint') }}</p>
      </fieldset>
    </div>

    <template #footer>
      <button type="button" class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs cursor-pointer" @click="emit('close')">
        {{ t('common.cancel') }}
      </button>
      <button
        v-if="!failed && hasAnyDict"
        type="button"
        class="ui-btn-primary !px-3.5 !py-1.5 !text-xs cursor-pointer"
        :disabled="!choice"
        @click="insert"
      >
        {{ t('taskForm.dictInsert') }}
      </button>
    </template>
  </Modal>
</template>
