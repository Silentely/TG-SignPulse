<script setup lang="ts">
import { useId } from 'vue'
import CustomSelect from '../CustomSelect.vue'
import type { PluginParamSchema } from '../../lib/api'
import { useI18n } from '../../composables/useI18n'

const props = withDefaults(
  defineProps<{
    schema: PluginParamSchema[]
    values: Record<string, unknown>
    /** 为 true 时当 values[name] 未定义则回退到 field.default */
    useFieldDefault?: boolean
  }>(),
  {
    useFieldDefault: false,
  },
)

const emit = defineEmits<{
  (e: 'update-param', name: string, value: unknown): void
}>()

const { t } = useI18n()
const uid = useId()

const fieldId = (name: string) => `${uid}-${name.replace(/[^\w-]/g, '_')}`

const getVal = (field: PluginParamSchema): unknown => {
  const raw = props.values?.[field.name]
  if (raw !== undefined) return raw
  return props.useFieldDefault ? field.default : undefined
}

const isSelectField = (field: PluginParamSchema) =>
  Boolean((field.type === 'select' || (field.options && field.options.length > 0)) && field.options?.length)

const selectOptions = (field: PluginParamSchema) =>
  (field.options || []).map((opt) => ({
    label: opt.label,
    value: typeof opt.value === 'number' ? opt.value : String(opt.value ?? ''),
  }))

const getSelectValue = (field: PluginParamSchema): string | number => {
  const val = getVal(field)
  if (typeof val === 'number' || typeof val === 'string') return val
  if (val == null) return ''
  return String(val)
}

const onSelectUpdate = (field: PluginParamSchema, val: string | number) => {
  const matched = field.options?.find((opt) => String(opt.value) === String(val))
  emit('update-param', field.name, matched ? matched.value : val)
}
</script>

<template>
  <div class="space-y-2.5">
    <div
      v-for="field in schema"
      :key="field.name"
      class="flex flex-col gap-1"
    >
      <div class="flex items-baseline gap-1.5 flex-wrap text-[10px] text-[var(--sp-text-muted)]">
        <label
          :for="fieldId(field.name)"
          class="text-[11px] font-medium text-[var(--sp-text-secondary)] cursor-help"
          :title="field.name"
        >
          {{ field.label || field.name }}
        </label>
        <span
          v-if="field.required"
          class="text-[var(--sp-danger-text)] text-xs font-bold leading-none"
          :title="t('common.required')"
        >*</span>
        <span
          v-if="field.description"
          class="text-[10px] text-[var(--sp-text-muted)] truncate"
          :title="field.description"
        >
          - {{ field.description }}
        </span>
      </div>

      <label
        v-if="field.type === 'bool' || field.type === 'boolean'"
        class="inline-flex items-center gap-2 cursor-pointer mt-0.5"
      >
        <input
          :id="fieldId(field.name)"
          type="checkbox"
          :checked="Boolean(getVal(field))"
          class="ui-checkbox"
          @change="emit('update-param', field.name, ($event.target as HTMLInputElement).checked)"
        />
        <span class="text-[11px] text-[var(--sp-text-secondary)]">
          {{ getVal(field) ? t('common.enabled') : t('common.disabled') }}
        </span>
      </label>

      <CustomSelect
        v-else-if="isSelectField(field)"
        :id="fieldId(field.name)"
        :model-value="getSelectValue(field)"
        :options="selectOptions(field)"
        :aria-label="field.label || field.name"
        @update:model-value="(val) => onSelectUpdate(field, val)"
      />

      <input
        v-else-if="field.type === 'int' || field.type === 'number'"
        :id="fieldId(field.name)"
        type="number"
        :value="getVal(field) ?? ''"
        :placeholder="field.placeholder || String(field.default ?? '')"
        class="ui-input !h-8 !text-xs !px-2 w-full"
        @input="emit('update-param', field.name, ($event.target as HTMLInputElement).value === '' ? undefined : Number(($event.target as HTMLInputElement).value))"
      />

      <input
        v-else
        :id="fieldId(field.name)"
        type="text"
        :value="String(getVal(field) ?? '')"
        :placeholder="field.placeholder || String(field.default ?? '')"
        class="ui-input !h-8 !text-xs !px-2 w-full"
        @input="emit('update-param', field.name, ($event.target as HTMLInputElement).value)"
      />
    </div>
  </div>
</template>
