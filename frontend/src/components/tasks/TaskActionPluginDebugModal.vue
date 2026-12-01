<script setup lang="ts">
/**
 * 动作内联插件调试弹窗：支持模拟消息、参数编辑回写及实时日志回显。
 */
import { ref, watch } from 'vue'
import { Play, CheckCircle2, AlertCircle, RefreshCw, Clock } from 'lucide-vue-next'
import Modal from '../Modal.vue'
import type { TaskActionItem } from '../../lib/types'
import { getLocalizedErrorMessage } from '../../lib/types'
import { testPlugin, type PluginInfo, type PluginTestResponse } from '../../lib/api'
import { withToken } from '../../lib/api/core'
import { useI18n } from '../../composables/useI18n'

const props = defineProps<{
  isOpen: boolean
  action: TaskActionItem | null
  pluginInfo: PluginInfo | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
}>()

const { t } = useI18n()

const debugInputText = ref('')
const debugParams = ref<Record<string, unknown>>({})
const debugRunning = ref(false)
const debugResult = ref<PluginTestResponse | null>(null)

watch(
  () => [props.isOpen, props.action] as const,
  ([open, act]) => {
    if (open && act) {
      debugResult.value = null
      debugInputText.value = ''
      debugParams.value = JSON.parse(JSON.stringify(act.params || {}))
    }
  },
)

const applyDebugParamsToAction = () => {
  if (props.action) {
    props.action.params = JSON.parse(JSON.stringify(debugParams.value))
    emit('close')
  }
}

const runActionPluginTest = async () => {
  if (!props.action?.value) return
  debugRunning.value = true
  debugResult.value = null
  try {
    const res = await withToken((token) =>
      testPlugin(
        String(props.action!.value),
        {
          text: debugInputText.value,
          params: debugParams.value,
          // 与任务正式执行一致：带上动作配置的超时
          timeout: props.action!.timeout ?? undefined,
        },
        token,
      ),
    )
    if (res) debugResult.value = res
  } catch (err: unknown) {
    const msg = getLocalizedErrorMessage(err, t)
    debugResult.value = {
      name: String(props.action!.value),
      success: false,
      handled: false,
      error: msg,
      logs: [`[error] ${msg}`],
      duration_ms: 0,
    }
  } finally {
    debugRunning.value = false
  }
}
</script>

<template>
  <Modal
    :title="`${t('taskForm.debugPlugin')}: ${action?.value ?? ''}`"
    :is-open="isOpen"
    max-width-class="max-w-xl"
    z-index-class="z-[110]"
    @close="emit('close')"
  >
    <div v-if="action" class="space-y-4 text-xs">
      <div class="flex items-center justify-between gap-2 text-[var(--sp-text-muted)] text-[11px]">
        <span class="truncate">{{ pluginInfo?.description || action.value }}</span>
        <span class="shrink-0 font-mono px-1.5 py-0.5 rounded text-[10px] bg-[var(--sp-info-soft)] text-[var(--sp-info-text)]">
          {{ pluginInfo?.mode || 'reactive' }}
        </span>
      </div>

      <!-- 模式提示 -->
      <div
        class="p-2.5 rounded border text-[11px] leading-relaxed"
        :class="pluginInfo?.mode === 'active'
          ? 'border-[var(--sp-success)]/35 bg-[var(--sp-success-soft)] text-[var(--sp-success-text)]'
          : 'border-[var(--sp-info)]/35 bg-[var(--sp-info-soft)] text-[var(--sp-info-text)]'"
      >
        {{ pluginInfo?.mode === 'active' ? t('settings.pluginsPlaygroundModeActiveTip') : t('settings.pluginsPlaygroundModeReactiveTip') }}
      </div>

      <!-- 模拟触发消息 (仅 reactive 或提供时输入) -->
      <div v-if="pluginInfo?.mode !== 'active'" class="space-y-1">
        <label class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsTestInputLabel') }}
        </label>
        <textarea
          v-model="debugInputText"
          rows="2"
          class="ui-input !h-auto !py-1.5 !px-2.5 !text-xs w-full font-mono"
          :placeholder="t('settings.pluginsTestInputPlaceholder')"
        />
      </div>

      <!-- 参数调试配置 -->
      <div v-if="pluginInfo?.params_schema && pluginInfo.params_schema.length" class="p-3 bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] rounded space-y-2">
        <div class="font-medium text-[11px] text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsTestParamsLabel') }}
        </div>
        <div
          v-for="field in pluginInfo.params_schema"
          :key="field.name"
          class="flex flex-col gap-1"
        >
          <div class="flex items-baseline gap-1.5 flex-wrap text-[10px] text-[var(--sp-text-muted)]">
            <span class="font-medium text-[var(--sp-text-secondary)]" :title="field.name">{{ field.label || field.name }}</span>
            <span v-if="field.required" class="text-[var(--sp-danger)] text-xs font-bold leading-none" title="必填">*</span>
            <span v-if="field.description" class="text-[10px] text-[var(--sp-text-muted)] truncate" :title="field.description">
              - {{ field.description }}
            </span>
          </div>
          <label v-if="field.type === 'bool' || field.type === 'boolean'" class="inline-flex items-center gap-2 cursor-pointer">
            <input
              type="checkbox"
              :checked="Boolean(debugParams[field.name])"
              class="ui-checkbox h-3.5 w-3.5"
              @change="debugParams[field.name] = ($event.target as HTMLInputElement).checked"
            />
            <span class="text-[11px] text-[var(--sp-text-secondary)]">
              {{ debugParams[field.name] ? t('common.enabled') : t('common.disabled') }}
            </span>
          </label>
          <select
            v-else-if="(field.type === 'select' || (field.options && field.options.length > 0)) && field.options"
            :value="debugParams[field.name]"
            class="ui-input !h-8 !text-xs !px-2 w-full bg-[var(--sp-surface)]"
            @change="debugParams[field.name] = ($event.target as HTMLSelectElement).value"
          >
            <option
              v-for="opt in field.options"
              :key="String(opt.value)"
              :value="opt.value"
            >
              {{ opt.label }}
            </option>
          </select>
          <input
            v-else-if="field.type === 'int' || field.type === 'number'"
            type="number"
            :value="debugParams[field.name]"
            :placeholder="field.placeholder || String(field.default ?? '')"
            class="ui-input !h-8 !text-xs !px-2 w-full"
            @input="debugParams[field.name] = ($event.target as HTMLInputElement).value === '' ? undefined : Number(($event.target as HTMLInputElement).value)"
          />
          <input
            v-else
            type="text"
            :value="String(debugParams[field.name] ?? '')"
            :placeholder="field.placeholder || String(field.default ?? '')"
            class="ui-input !h-8 !text-xs !px-2 w-full"
            @input="debugParams[field.name] = ($event.target as HTMLInputElement).value"
          />
        </div>
      </div>

      <div class="flex items-center justify-between gap-2 pt-1">
        <button
          type="button"
          class="ui-btn-secondary !py-1 !px-2.5 !text-xs cursor-pointer"
          @click="applyDebugParamsToAction"
        >
          {{ t('common.save') }}
        </button>

        <button
          type="button"
          class="ui-btn-primary !px-4 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
          :disabled="debugRunning"
          @click="runActionPluginTest"
        >
          <RefreshCw v-if="debugRunning" class="w-3.5 h-3.5 animate-spin" />
          <Play v-else class="w-3.5 h-3.5 fill-current" />
          {{ debugRunning ? t('settings.pluginsTestRunning') : t('settings.pluginsRunTest') }}
        </button>
      </div>

      <!-- 调试结果回显 -->
      <div
        v-if="debugResult"
        class="p-3 border rounded space-y-2 transition-all"
        :class="debugResult.success && debugResult.handled
          ? 'border-[var(--sp-success)]/50 bg-[var(--sp-success-soft)]'
          : (debugResult.error ? 'border-[var(--sp-danger)]/50 bg-[var(--sp-danger-soft)]' : 'border-[var(--sp-warning)]/50 bg-[var(--sp-warning-soft)]')"
      >
        <div class="flex items-center justify-between gap-2 flex-wrap">
          <div class="flex items-center gap-1.5 font-medium">
            <CheckCircle2 v-if="debugResult.success && debugResult.handled" class="w-4 h-4 text-[var(--sp-success-text)]" />
            <AlertCircle v-else class="w-4 h-4 text-[var(--sp-warning-text)]" />
            <span>{{ debugResult.handled ? t('settings.pluginsHandledTrue') : (debugResult.error ? t('settings.pluginsHandledError') : t('settings.pluginsHandledFalse')) }}</span>
          </div>
          <div class="flex items-center gap-1 text-[11px] text-[var(--sp-text-muted)] font-mono">
            <Clock class="w-3 h-3" />
            <span>{{ debugResult.duration_ms }} ms</span>
          </div>
        </div>

        <div v-if="debugResult.reply_text" class="p-2 bg-[var(--sp-surface)] rounded border border-[var(--sp-border)]">
          <span class="text-[10px] text-[var(--sp-text-muted)] block mb-0.5">{{ t('settings.pluginsReplyOutput') }}</span>
          <div class="font-mono text-xs text-[var(--sp-info-text)] font-semibold select-all">
            {{ debugResult.reply_text }}
          </div>
        </div>

        <div v-if="debugResult.logs && debugResult.logs.length" class="space-y-1">
          <span class="text-[10px] text-[var(--sp-text-muted)] block">{{ t('settings.pluginsLogsLabel') }}</span>
          <div class="p-2 bg-[var(--sp-terminal-bg)] text-[var(--sp-terminal-text)] rounded font-mono text-[11px] max-h-28 overflow-y-auto space-y-0.5 select-all">
            <div v-for="(log, idx) in debugResult.logs" :key="idx">{{ log }}</div>
          </div>
        </div>
      </div>
    </div>
  </Modal>
</template>
