<script setup lang="ts">
/**
 * 动作步骤子表单：自定义插件选择、参数 schema 配置与超时设置。
 */
import { ref } from 'vue'
import { SlidersHorizontal, Play } from 'lucide-vue-next'
import CustomSelect from '../CustomSelect.vue'
import type { TaskActionItem } from '../../lib/types'
import type { PluginInfo } from '../../lib/api'
import { useI18n } from '../../composables/useI18n'

const props = defineProps<{
  action: TaskActionItem
  availablePlugins: PluginInfo[]
  pluginInfo: PluginInfo | null
}>()

const emit = defineEmits<{
  (e: 'debug', action: TaskActionItem): void
}>()

const { t } = useI18n()
const manualPluginMode = ref(false)

const getPluginOptions = (actionValue?: string) => {
  const opts = props.availablePlugins.map((p) => ({
    label: p.description ? `${p.name} (${p.description})` : p.name,
    value: p.name,
  }))
  if (actionValue && !opts.some((o) => o.value === actionValue)) {
    opts.unshift({
      label: `${actionValue} (${t('taskForm.customPlugin')})`,
      value: actionValue,
    })
  }
  opts.push({
    label: `✍️ ${t('taskForm.pluginManualInput')}`,
    value: '__manual__',
  })
  return opts
}

const onPluginSelect = (val: string | number) => {
  const str = String(val)
  if (str === '__manual__') {
    manualPluginMode.value = true
  } else {
    props.action.value = str
    const matched = props.availablePlugins.find((p) => p.name === str)
    if (matched?.mode) {
      props.action.mode = matched.mode
    }
  }
}

const getParamValue = (key: string, fallback: unknown) => {
  if (!props.action.params) return fallback
  return props.action.params[key] !== undefined ? props.action.params[key] : fallback
}

const setParamValue = (key: string, val: unknown) => {
  if (!props.action.params) {
    props.action.params = {}
  }
  props.action.params[key] = val
}
</script>

<template>
  <div class="flex flex-col gap-1.5 w-full">
    <div v-if="!manualPluginMode && availablePlugins.length > 0" class="w-full">
      <CustomSelect
        :model-value="action.value"
        :options="getPluginOptions(action.value)"
        :placeholder="t('taskForm.pluginSelectPlaceholder')"
        className="w-full"
        @update:model-value="onPluginSelect"
      />
    </div>
    <div v-else class="flex items-center gap-2 w-full">
      <input
        v-model="action.value"
        :aria-label="t('taskForm.customPlugin')"
        :placeholder="t('taskForm.customPluginPlaceholder')"
        class="ui-input !h-9 !text-xs !px-2 flex-1"
      />
      <button
        v-if="availablePlugins.length > 0"
        type="button"
        class="shrink-0 text-[11px] text-[var(--sp-info-text)] hover:underline px-1 py-1 cursor-pointer"
        @click="manualPluginMode = false"
      >
        {{ t('taskForm.switchPluginSelect') }}
      </button>
    </div>

    <!-- 插件基本信息提示与在线调试快捷按钮 -->
    <div
      v-if="pluginInfo"
      class="flex items-center justify-between gap-1.5 text-[11px] text-[var(--sp-info-text)] px-0.5"
    >
      <div class="flex items-center gap-1.5 truncate">
        <span class="font-medium truncate">✧ {{ pluginInfo.description || action.value }}</span>
        <span class="shrink-0 text-[10px] px-1 py-0.5 rounded bg-[var(--sp-info-soft)] text-[var(--sp-info-text)] font-mono">
          {{ pluginInfo.mode }}
        </span>
        <span
          v-if="pluginInfo.version"
          class="shrink-0 text-[10px] px-1 py-0.5 rounded bg-[var(--sp-accent-soft)] text-[var(--sp-violet)] font-mono"
        >
          v{{ pluginInfo.version }}
        </span>
      </div>
      <button
        type="button"
        class="shrink-0 text-[11px] text-[var(--sp-info-text)] inline-flex items-center gap-1 font-medium px-2 py-0.5 rounded bg-[var(--sp-info-soft)] hover:bg-[var(--sp-accent-soft)] border border-[var(--sp-info)]/30 transition-colors cursor-pointer"
        :title="t('taskForm.debugPluginTip')"
        @click="emit('debug', action)"
      >
        <Play class="w-2.5 h-2.5 fill-current" />
        <span>{{ t('taskForm.debugPlugin') }}</span>
      </button>
    </div>

    <!-- 参数配置区域 (若插件声明了 params_schema) -->
    <div
      v-if="pluginInfo?.params_schema?.length"
      class="mt-1.5 p-2.5 bg-[var(--sp-surface)] border border-[var(--sp-border)] rounded-[var(--sp-radius)] flex flex-col gap-2.5"
    >
      <div class="text-[11px] font-medium text-[var(--sp-text-secondary)] flex items-center justify-between">
        <span class="flex items-center gap-1.5 font-semibold text-[var(--sp-text)]">
          <SlidersHorizontal class="w-3.5 h-3.5 text-[var(--sp-info)]" />
          <span>{{ t('taskForm.pluginParams') }}</span>
        </span>
      </div>
      <div
        v-for="field in pluginInfo.params_schema"
        :key="field.name"
        class="flex flex-col gap-1 text-xs"
      >
        <div class="flex items-baseline gap-1.5 flex-wrap">
          <label
            class="text-[11px] text-[var(--sp-text-secondary)] font-medium cursor-help"
            :title="field.name"
          >
            {{ field.label || field.name }}
          </label>
          <span v-if="field.required" class="text-[var(--sp-danger)] text-xs font-bold leading-none" title="必填">*</span>
          <span v-if="field.description" class="text-[10px] text-[var(--sp-text-muted)] truncate" :title="field.description">
            - {{ field.description }}
          </span>
        </div>

        <!-- 布尔开关 (兼容 bool / boolean) -->
        <label v-if="field.type === 'bool' || field.type === 'boolean'" class="inline-flex items-center gap-2 cursor-pointer mt-0.5">
          <input
            type="checkbox"
            :checked="Boolean(getParamValue(field.name, field.default))"
            class="ui-checkbox h-3.5 w-3.5"
            @change="setParamValue(field.name, ($event.target as HTMLInputElement).checked)"
          />
          <span class="text-[11px] text-[var(--sp-text-secondary)]">
            {{ getParamValue(field.name, field.default) ? t('common.enabled') : t('common.disabled') }}
          </span>
        </label>

        <!-- 下拉选择 (当类型为 select 或提供 options 时) -->
        <select
          v-else-if="(field.type === 'select' || (field.options && field.options.length > 0)) && field.options"
          :value="getParamValue(field.name, field.default)"
          class="ui-input !h-8 !text-xs !px-2 w-full bg-[var(--sp-surface)]"
          @change="setParamValue(field.name, ($event.target as HTMLSelectElement).value)"
        >
          <option
            v-for="opt in field.options"
            :key="String(opt.value)"
            :value="opt.value"
          >
            {{ opt.label }}
          </option>
        </select>

        <!-- 数值输入 (兼容 int / number) -->
        <input
          v-else-if="field.type === 'int' || field.type === 'number'"
          type="number"
          :value="getParamValue(field.name, field.default)"
          :placeholder="field.placeholder || String(field.default ?? '')"
          class="ui-input !h-8 !text-xs !px-2 w-full"
          @input="setParamValue(field.name, ($event.target as HTMLInputElement).value === '' ? undefined : Number(($event.target as HTMLInputElement).value))"
        />

        <!-- 字符串/文本输入 -->
        <input
          v-else
          type="text"
          :value="String(getParamValue(field.name, field.default) ?? '')"
          :placeholder="field.placeholder || String(field.default ?? '')"
          class="ui-input !h-8 !text-xs !px-2 w-full"
          @input="setParamValue(field.name, ($event.target as HTMLInputElement).value)"
        />
      </div>
    </div>

    <!-- 插件超时设置 -->
    <div v-if="pluginInfo" class="flex items-center gap-2 text-xs pt-1">
      <span class="text-[11px] text-[var(--sp-text-muted)] whitespace-nowrap">{{ t('taskForm.pluginTimeout') }}:</span>
      <input
        type="number"
        min="1"
        max="300"
        :value="action.timeout ?? ''"
        :placeholder="t('taskForm.pluginTimeoutPlaceholder')"
        class="ui-input !h-7 !w-28 !text-xs !px-2"
        @input="action.timeout = ($event.target as HTMLInputElement).value ? Math.min(Number(($event.target as HTMLInputElement).value), 300) : undefined"
      />
    </div>
  </div>
</template>
