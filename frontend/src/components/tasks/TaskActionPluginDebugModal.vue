<script setup lang="ts">
/**
 * 动作内联插件调试弹窗：支持模拟消息、参数编辑回写及实时日志回显。
 */
import { ref, watch } from 'vue'
import { Play, CheckCircle2, AlertCircle, RefreshCw, Clock } from '@lucide/vue'
import Modal from '../Modal.vue'
import PluginParamsSchemaForm from '../plugins/PluginParamsSchemaForm.vue'
import PluginStructuredResult from '../plugins/PluginStructuredResult.vue'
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
    variant="drawer"
    size="xl"
    z-index-class="z-[110]"
    :busy="debugRunning"
    @close="emit('close')"
    @shortcut-submit="runActionPluginTest"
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
      <div v-if="pluginInfo?.params_schema && pluginInfo.params_schema.length" class="p-3 bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] rounded space-y-2.5">
        <div class="font-medium text-[11px] text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsTestParamsLabel') }}
        </div>
        <PluginParamsSchemaForm
          :schema="pluginInfo.params_schema"
          :values="debugParams"
          @update-param="(k, v) => { debugParams[k] = v }"
        />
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

        <PluginStructuredResult v-if="debugResult.success" :outputs="debugResult.outputs" />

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

    <template #footer>
      <div class="flex items-center justify-between gap-2 w-full flex-wrap">
        <button
          type="button"
          class="ui-btn-secondary !py-1.5 !px-3 !text-xs cursor-pointer"
          :disabled="debugRunning"
          @click="applyDebugParamsToAction"
        >
          {{ t('common.save') }}
        </button>
        <div class="flex items-center gap-2">
          <button
            type="button"
            class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs cursor-pointer"
            :disabled="debugRunning"
            @click="emit('close')"
          >
            {{ t('common.close') }}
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
      </div>
    </template>
  </Modal>
</template>
