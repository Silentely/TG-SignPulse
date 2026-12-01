<script setup lang="ts">
/**
 * 内置字典只读展示区：可折叠展示未引用的内置字典及其词条，并支持一键引用创建。
 */
import { computed, ref, watch } from 'vue'
import { Plus, Sparkles, RefreshCw, ChevronDown } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import type { BuiltinDataDictMeta } from '../../lib/api/data-dict'

const props = defineProps<{
  builtins: BuiltinDataDictMeta[]
  loading: boolean
  creatingBuiltin: string
}>()

const emit = defineEmits<{
  (e: 'create', name: string): void
}>()

const { t } = useI18n()

const builtinsExpanded = ref(true)
const expandedBuiltin = ref('')

const availableBuiltins = computed(() => props.builtins.filter((item) => !item.exists))
const referencedBuiltinCount = computed(() => props.builtins.length - availableBuiltins.value.length)

watch(availableBuiltins, (list) => {
  if (expandedBuiltin.value && !list.some((item) => item.name === expandedBuiltin.value)) {
    expandedBuiltin.value = ''
  }
})

const toggleBuiltinEntries = (name: string) => {
  expandedBuiltin.value = expandedBuiltin.value === name ? '' : name
}

const toggleBuiltins = () => {
  builtinsExpanded.value = !builtinsExpanded.value
}
</script>

<template>
  <div class="mb-4 p-3.5 border border-dashed border-[var(--sp-border)] rounded-[var(--sp-radius-lg)] bg-[var(--sp-surface)]/[0.03]">
    <button
      type="button"
      class="w-full flex items-center gap-1.5 text-xs text-[var(--sp-text-secondary)] font-medium text-left"
      :aria-expanded="builtinsExpanded"
      aria-controls="builtin-dict-panel"
      @click="toggleBuiltins"
    >
      <Sparkles class="w-3.5 h-3.5 text-[var(--sp-warning)] shrink-0" />
      <span class="shrink-0">{{ t('settings.dataDictBuiltin') }}</span>
      <span
        v-if="referencedBuiltinCount > 0"
        class="ui-badge ui-badge-success !text-[10px] shrink-0"
      >
        {{ t('settings.dataDictBuiltinReferenced', { count: referencedBuiltinCount }) }}
      </span>
      <span class="min-w-0 flex-1 text-[10px] text-[var(--sp-text-muted)] font-normal truncate">
        ({{ t('settings.dataDictBuiltinHint') }})
      </span>
      <ChevronDown
        class="w-3.5 h-3.5 shrink-0 text-[var(--sp-text-muted)] transition-transform"
        :class="builtinsExpanded ? '' : '-rotate-90'"
        aria-hidden="true"
      />
    </button>

    <div v-show="builtinsExpanded" id="builtin-dict-panel">
      <div v-if="loading && builtins.length === 0" class="py-3 text-center text-xs text-[var(--sp-text-muted)]">
        <RefreshCw class="w-3.5 h-3.5 animate-spin mx-auto mb-1.5 opacity-60" />
        {{ t('common.loading') }}
      </div>

      <div
        v-else-if="builtins.length > 0 && availableBuiltins.length === 0"
        class="mt-2.5 px-3 py-2 text-[11px] text-[var(--sp-text-muted)] border border-dashed border-[var(--sp-border)] rounded-[var(--sp-radius)] text-center"
      >
        {{ t('settings.dataDictBuiltinAllReferenced') }}
      </div>

      <div v-else class="mt-2.5 space-y-2">
        <div
          v-for="item in availableBuiltins"
          :key="item.name"
          class="border border-[var(--sp-border)] rounded-[var(--sp-radius)] overflow-hidden"
        >
          <div class="flex items-center justify-between gap-3 px-3 py-2 bg-[var(--sp-surface-subtle)]">
            <button
              type="button"
              class="min-w-0 flex-1 flex items-center gap-2 text-left"
              :aria-expanded="expandedBuiltin === item.name"
              :aria-controls="`builtin-entries-${item.name}`"
              @click="toggleBuiltinEntries(item.name)"
            >
              <span class="font-mono font-semibold text-sm text-[var(--sp-info-text)]">{{ item.name }}</span>
              <span class="ui-badge ui-badge-warn shrink-0">
                {{ t('settings.dataDictCount', { count: item.count }) }}
              </span>
              <span class="hidden sm:inline text-[11px] text-[var(--sp-text-muted)] truncate">{{ item.remark }}</span>
            </button>
            <button
              type="button"
              class="ui-btn-primary !px-2.5 !py-1 !text-[11px] flex items-center gap-1 shrink-0"
              :disabled="creatingBuiltin === item.name"
              @click="emit('create', item.name)"
            >
              <Plus class="w-3 h-3" />
              <span>{{ t('settings.dataDictBuiltinAdd') }}</span>
            </button>
          </div>
          <div v-if="expandedBuiltin === item.name" :id="`builtin-entries-${item.name}`" class="px-3 py-2 border-t border-[var(--sp-border)]">
            <div class="flex flex-wrap gap-1.5">
              <span
                v-for="entry in item.entries"
                :key="entry"
                class="px-2 py-0.5 text-[11px] rounded-[var(--sp-radius)] bg-[var(--sp-surface-subtle)] text-[var(--sp-text-secondary)] border border-[var(--sp-border)]"
              >
                {{ entry }}
              </span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
