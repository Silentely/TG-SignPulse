<script setup lang="ts">
/**
 * 数据字典创建/编辑弹窗：支持输入字典名、备注及按行分隔的词条内容。
 */
import { computed } from 'vue'
import { X } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'

const props = defineProps<{
  open: boolean
  isEditing: boolean
  saving: boolean
  name: string
  remark: string
  entries: string
  formError: string
}>()

const emit = defineEmits<{
  (e: 'update:name', value: string): void
  (e: 'update:remark', value: string): void
  (e: 'update:entries', value: string): void
  (e: 'close'): void
  (e: 'save'): void
}>()

const { t } = useI18n()

const entryLineCount = computed(() =>
  props.entries.split('\n').filter((s) => s.trim()).length,
)

const onNameInput = (e: Event) => {
  emit('update:name', (e.target as HTMLInputElement).value)
}

const onRemarkInput = (e: Event) => {
  emit('update:remark', (e.target as HTMLInputElement).value)
}

const onEntriesInput = (e: Event) => {
  emit('update:entries', (e.target as HTMLTextAreaElement).value)
}
</script>

<template>
  <div
    v-if="open"
    class="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50 backdrop-blur-xs"
    role="dialog"
    aria-modal="true"
  >
    <div class="ui-card w-full max-w-lg p-6 space-y-4 shadow-xl border border-[var(--sp-border)]">
      <div class="flex items-center justify-between border-b border-[var(--sp-border)] pb-3">
        <h3 class="text-sm font-semibold text-[var(--sp-text)] font-semibold">
          {{ isEditing ? t('settings.dataDictEdit') : t('settings.dataDictAdd') }}
        </h3>
        <button
          type="button"
          class="text-[var(--sp-text-muted)] hover:text-[var(--sp-text-secondary)]"
          @click="emit('close')"
        >
          <X class="w-4 h-4" />
        </button>
      </div>

      <div v-if="formError" class="ui-alert-error text-xs">
        {{ formError }}
      </div>

      <div class="space-y-3">
        <div class="space-y-1">
          <label class="ui-label" for="dict-name">{{ t('settings.dataDictName') }}</label>
          <input
            id="dict-name"
            :value="name"
            type="text"
            class="ui-input font-mono text-sm"
            :placeholder="t('settings.dataDictNamePlaceholder')"
            :disabled="isEditing"
            @input="onNameInput"
          >
        </div>

        <div class="space-y-1">
          <label class="ui-label" for="dict-remark">{{ t('settings.dataDictRemark') }}</label>
          <input
            id="dict-remark"
            :value="remark"
            type="text"
            class="ui-input text-sm"
            :placeholder="t('settings.dataDictRemarkPlaceholder')"
            @input="onRemarkInput"
          >
        </div>

        <div class="space-y-1">
          <div class="flex justify-between items-center">
            <label class="ui-label" for="dict-entries">{{ t('settings.dataDictEntries') }}</label>
            <span class="text-[11px] text-[var(--sp-text-muted)]">
              {{ t('settings.dataDictEntryLines', { count: entryLineCount }) }}
            </span>
          </div>
          <textarea
            id="dict-entries"
            :value="entries"
            rows="6"
            class="ui-input text-xs font-mono resize-y"
            :placeholder="t('settings.dataDictEntriesPlaceholder')"
            @input="onEntriesInput"
          />
          <p class="text-[11px] text-[var(--sp-text-muted)] mt-1">
            {{ t('settings.dataDictMacroHint', { name: name || 'name' }) }}
          </p>
        </div>
      </div>

      <div class="flex justify-end gap-2 pt-2 border-t border-[var(--sp-border)]">
        <button
          type="button"
          class="ui-btn-secondary !px-4 !py-1.5 !text-xs"
          :disabled="saving"
          @click="emit('close')"
        >
          {{ t('common.cancel') }}
        </button>
        <button
          type="button"
          class="ui-btn-primary !px-4 !py-1.5 !text-xs"
          :disabled="saving"
          @click="emit('save')"
        >
          {{ saving ? t('common.saving') : t('common.save') }}
        </button>
      </div>
    </div>
  </div>
</template>
