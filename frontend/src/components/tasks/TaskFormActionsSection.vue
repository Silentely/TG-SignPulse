<script setup lang="ts">
/**
 * 任务表单：动作序列编辑区块（支持拖拽排序、高级管道容错与宏变量注入）。
 */
import { ref, computed, onMounted } from 'vue'
import {
  Plus,
  Trash2,
  ArrowUp,
  ArrowDown,
  GripVertical,
  SlidersHorizontal,
  Sparkles,
  Play,
  CheckCircle2,
  AlertCircle,
  RefreshCw,
  Clock,
} from 'lucide-vue-next'
import Modal from '../Modal.vue'
import CustomSelect from '../CustomSelect.vue'
import type { TaskActionItem } from '../../lib/types'
import { useI18n } from '../../composables/useI18n'
import { getPlugins, testPlugin, type PluginInfo, type PluginTestResponse } from '../../lib/api'
import { withToken } from '../../lib/api/core'
import { getLocalizedErrorMessage } from '../../lib/types'
import {
  DEFAULT_REPLY_SUCCESS_PATTERNS,
  DEFAULT_REPLY_FAILURE_PATTERNS,
  DEFAULT_REPLY_RETRY_KEYWORDS,
} from '../../lib/task-form-utils'

const { t } = useI18n()
const expandedJevGoals = ref<Record<string, boolean>>({})

function setSemanticAssist(action: TaskActionItem, key: 'semantic_button' | 'semantic_result', event: Event) {
  const enabled = (event.target as HTMLInputElement).checked
  action[key] = { ...action[key], mode: enabled ? 'assist' : 'off' }
}

function setSemanticGoal(action: TaskActionItem, key: 'semantic_button' | 'semantic_result', event: Event) {
  action[key] = { mode: 'assist', ...action[key], goal: (event.target as HTMLInputElement).value }
}

function jevGoalExpanded(action: TaskActionItem, key: 'semantic_button' | 'semantic_result') {
  const stateKey = `${action.id}:${key}`
  return expandedJevGoals.value[stateKey] ?? Boolean(action[key]?.goal)
}

function toggleJevGoal(action: TaskActionItem, key: 'semantic_button' | 'semantic_result') {
  const stateKey = `${action.id}:${key}`
  expandedJevGoals.value[stateKey] = !jevGoalExpanded(action, key)
}

// 动作插件在线调试状态
const isActionDebugModalOpen = ref(false)
const debugAction = ref<TaskActionItem | null>(null)
const debugPluginInfo = ref<PluginInfo | null>(null)
const debugInputText = ref('')
const debugParams = ref<Record<string, unknown>>({})
const debugRunning = ref(false)
const debugResult = ref<PluginTestResponse | null>(null)

const openDebugModalForAction = (action: TaskActionItem) => {
  debugAction.value = action
  debugPluginInfo.value = getPluginInfo(action.value) || null
  debugResult.value = null
  debugInputText.value = ''
  debugParams.value = JSON.parse(JSON.stringify(action.params || {}))
  isActionDebugModalOpen.value = true
}

const applyDebugParamsToAction = () => {
  if (debugAction.value) {
    debugAction.value.params = JSON.parse(JSON.stringify(debugParams.value))
    isActionDebugModalOpen.value = false
  }
}

const runActionPluginTest = async () => {
  if (!debugAction.value?.value) return
  debugRunning.value = true
  debugResult.value = null
  try {
    const res = await withToken((token) =>
      testPlugin(
        String(debugAction.value!.value),
        {
          text: debugInputText.value,
          params: debugParams.value,
          // 与任务正式执行一致：带上动作配置的超时
          timeout: debugAction.value!.timeout ?? undefined,
        },
        token,
      ),
    )
    if (res) debugResult.value = res
  } catch (err: unknown) {
    const msg = getLocalizedErrorMessage(err, t)
    debugResult.value = {
      name: String(debugAction.value!.value),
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

const availablePlugins = ref<PluginInfo[]>([])
const manualPluginMode = ref<Record<number, boolean>>({})
const expandedAdvanced = ref<Record<number, boolean>>({})
const draggedIdx = ref<number | null>(null)
const dragOverIdx = ref<number | null>(null)

const toggleAdvanced = (actionId: number) => {
  expandedAdvanced.value[actionId] = !expandedAdvanced.value[actionId]
}

const onDragStart = (idx: number, e: DragEvent) => {
  draggedIdx.value = idx
  if (e.dataTransfer) {
    e.dataTransfer.effectAllowed = 'move'
    e.dataTransfer.setData('text/plain', String(idx))
  }
}

const onDragOver = (idx: number, e: DragEvent) => {
  e.preventDefault()
  dragOverIdx.value = idx
}

const onDragLeave = () => {
  dragOverIdx.value = null
}

const onDrop = (targetIdx: number) => {
  if (draggedIdx.value !== null && draggedIdx.value !== targetIdx) {
    emit('reorder', draggedIdx.value, targetIdx)
  }
  draggedIdx.value = null
  dragOverIdx.value = null
}

const MACRO_PRESETS = [
  { label: '{{ date }}', desc: '当前日期 (YYYY-MM-DD)' },
  { label: '{{ time }}', desc: '当前时间 (HH:MM:SS)' },
  { label: '{{ prev_output }}', desc: '上一动作产出' },
  { label: '{{ random_int(1, 100) }}', desc: '随机整数' },
  { label: '{{ account.name }}', desc: '当前账号名' },
  { label: '{dict:name}', desc: '素材字典随机取词 (例: {dict:greetings})' },
  { label: '{dict:name:round_robin}', desc: '素材字典轮询取词 (例: {dict:checkin:round_robin})' },
]

const insertMacro = (action: TaskActionItem, macro: string) => {
  if (action.type === 'send_text' || action.type === 'click_text_button') {
    action.value = (action.value || '') + macro
  } else if (['vision_send', 'vision_click', 'calc_send', 'calc_click'].includes(action.type)) {
    action.aiPrompt = (action.aiPrompt || '') + macro
  }
}

onMounted(async () => {
  try {
    availablePlugins.value = await withToken((token) => getPlugins(token)) ?? []
  } catch {
    // 降级为空列表
  }
})

// 插件名 → PluginInfo 索引：模板每行会多次按名查询，find 是 O(n)，
// 动作多 + 插件多时单次渲染开销随 n×m 线性放大
const pluginInfoByName = computed(() => {
  const map = new Map<string, PluginInfo>()
  for (const p of availablePlugins.value) map.set(p.name, p)
  return map
})

const getPluginInfo = (name?: string) => {
  if (!name) return null
  return pluginInfoByName.value.get(name) || null
}

const getParamValue = (action: TaskActionItem, key: string, fallback: unknown) => {
  if (!action.params) return fallback
  return action.params[key] !== undefined ? action.params[key] : fallback
}

const setParamValue = (action: TaskActionItem, key: string, val: unknown) => {
  if (!action.params) {
    action.params = {}
  }
  action.params[key] = val
}

// 预设骰子/游戏表情
const DICE_PRESETS = [
  { label: '🎲 骰子 (Dice)', value: '🎲' },
  { label: '🎯 飞镖 (Dart)', value: '🎯' },
  { label: '🏀 篮球 (Basketball)', value: '🏀' },
  { label: '⚽ 足球 (Football)', value: '⚽' },
  { label: '🎳 保龄球 (Bowling)', value: '🎳' },
  { label: '🎰 老虎机 (Slot)', value: '🎰' },
]

const diceSelectOptions = computed(() => [
  ...DICE_PRESETS,
  { label: t('taskForm.diceCustom'), value: '__custom__' },
])

const isKnownDice = (val?: string) => {
  const target = val || '🎲'
  return DICE_PRESETS.some(d => d.value === target)
}

const getDiceModelValue = (val?: string) => {
  if (!val) return '🎲'
  return isKnownDice(val) ? val : '__custom__'
}

const onDiceSelect = (action: TaskActionItem, val: string | number) => {
  const str = String(val)
  if (str === '__custom__') {
    if (isKnownDice(action.value)) {
      action.value = ''
    }
  } else {
    action.value = str
  }
}

// 插件下拉选项
const getPluginOptions = (actionValue?: string) => {
  const opts = availablePlugins.value.map(p => ({
    label: p.description ? `${p.name} (${p.description})` : p.name,
    value: p.name,
  }))
  if (actionValue && !opts.some(o => o.value === actionValue)) {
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

const onPluginSelect = (action: TaskActionItem, val: string | number) => {
  const str = String(val)
  if (str === '__manual__') {
    manualPluginMode.value[action.id] = true
  } else {
    action.value = str
    const info = getPluginInfo(str)
    if (info?.mode) {
      action.mode = info.mode
    }
  }
}


const getPatternsText = (patterns?: string[]) => (Array.isArray(patterns) ? patterns.join('\n') : '')

const setSuccessPatterns = (action: TaskActionItem, val: string) => {
  action.reply_success_patterns = val.split('\n')
}

const cleanSuccessPatterns = (action: TaskActionItem) => {
  if (action.reply_success_patterns) {
    action.reply_success_patterns = action.reply_success_patterns.map((s) => s.trim()).filter(Boolean)
  }
}

const setFailurePatterns = (action: TaskActionItem, val: string) => {
  action.reply_failure_patterns = val.split('\n')
}

const cleanFailurePatterns = (action: TaskActionItem) => {
  if (action.reply_failure_patterns) {
    action.reply_failure_patterns = action.reply_failure_patterns.map((s) => s.trim()).filter(Boolean)
  }
}

const setRetryKeywords = (action: TaskActionItem, val: string) => {
  action.reply_retry_keywords = val.split('\n')
}

const cleanRetryKeywords = (action: TaskActionItem) => {
  if (action.reply_retry_keywords) {
    action.reply_retry_keywords = action.reply_retry_keywords.map((s) => s.trim()).filter(Boolean)
  }
}

const hasValidPatterns = (arr?: string[]) => Array.isArray(arr) && arr.some((s) => s.trim().length > 0)

const onToggleWaitForReply = (action: TaskActionItem, checked: boolean) => {
  action.wait_for_reply = checked
  if (checked) {
    if (!hasValidPatterns(action.reply_success_patterns)) {
      action.reply_success_patterns = [...DEFAULT_REPLY_SUCCESS_PATTERNS]
    }
    if (!hasValidPatterns(action.reply_failure_patterns)) {
      action.reply_failure_patterns = [...DEFAULT_REPLY_FAILURE_PATTERNS]
    }
    if (action.reply_timeout_seconds === undefined) {
      action.reply_timeout_seconds = 90
    }
    if (!hasValidPatterns(action.reply_retry_keywords)) {
      action.reply_retry_keywords = [...DEFAULT_REPLY_RETRY_KEYWORDS]
    }
    if (action.reply_retry_interval === undefined) {
      action.reply_retry_interval = 10
    }
    if (action.reply_retry_max_attempts === undefined) {
      action.reply_retry_max_attempts = 3
    }
  }
}

const props = withDefaults(
  defineProps<{
    actions: TaskActionItem[]
    /** 步骤编号展示：listen 为 04，定时为 03 */
    stepNum: string
    /** 是否允许选用自定义插件（默认为 true）。 */
    allowCustomPlugin?: boolean
    adaptiveScheduleEnabled?: boolean
    adaptiveSchedulePaddingSeconds?: number
    adaptiveSchedulePatterns?: string[]
  }>(),
  {
    allowCustomPlugin: true,
  }
)

const emit = defineEmits<{
  (e: 'add'): void
  (e: 'remove', idx: number): void
  (e: 'move', idx: number, delta: number): void
  (e: 'reorder', from: number, to: number): void
  (e: 'update:adaptiveScheduleEnabled', val: boolean): void
  (e: 'update:adaptiveSchedulePaddingSeconds', val: number): void
  (e: 'update:adaptiveSchedulePatterns', val: string[]): void
}>()
</script>

<template>
  <div class="ui-form-section !bg-[var(--sp-bg-elevated)]">
    <div class="ui-form-step mb-4">
      <span class="ui-form-step-num">{{ stepNum }}</span>
      <h4 class="ui-form-step-title !text-[var(--sp-text)]">{{ t('taskForm.actionSequence') }}</h4>
    </div>
    <div class="space-y-2">
      <div
        v-for="(action, idx) in actions"
        :key="action.id"
        class="border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] rounded-[var(--sp-radius)] transition-all hover:border-[var(--sp-border-strong)]"
        :class="{
          'opacity-40 border-dashed !border-[var(--sp-accent)]': draggedIdx === idx,
          '!border-[var(--sp-accent)] ring-1 ring-[var(--sp-accent)]': dragOverIdx === idx && draggedIdx !== idx
        }"
        @dragover="onDragOver(idx, $event)"
        @dragleave="onDragLeave"
        @drop="onDrop(idx)"
      >
        <div class="flex items-start gap-2 p-2 sm:p-3">
          <!-- 拖拽把手 -->
          <div
            class="shrink-0 pt-2 cursor-grab active:cursor-grabbing text-[var(--sp-text-muted)] hover:text-[var(--sp-accent)] transition-colors"
            draggable="true"
            title="拖拽以重新排序"
            @dragstart="onDragStart(idx, $event)"
          >
            <GripVertical class="w-4 h-4" />
          </div>

          <!-- 动作类型下拉 -->
          <div class="shrink-0 w-[120px] sm:w-[140px] pt-0.5">
            <CustomSelect
              v-model="action.type"
              :options="[
                { label: t('taskForm.sendText'), value: 'send_text' },
                { label: t('taskForm.clickButton'), value: 'click_text_button' },
                { label: t('taskForm.sendDice'), value: 'send_dice' },
                { label: t('taskForm.botCmd'), value: 'bot_cmd' },
                { label: t('taskForm.delay'), value: 'delay' },
                { label: t('taskForm.aiVision'), value: '_ai_vision', disabled: true },
                { label: t('taskForm.visionSend'), value: 'vision_send', indent: true },
                { label: t('taskForm.visionClick'), value: 'vision_click', indent: true },
                { label: t('taskForm.aiCalc'), value: '_ai_calc', disabled: true },
                { label: t('taskForm.calcSend'), value: 'calc_send', indent: true },
                { label: t('taskForm.calcClick'), value: 'calc_click', indent: true },
                { label: t('taskForm.customPlugin'), value: 'custom_plugin', disabled: props.allowCustomPlugin === false },
              ]"
              className="w-full"
            />
          </div>

          <!-- 动作具体输入/配置区 -->
          <div class="flex-1 min-w-0">
            <!-- 1. 发送文本 -->
            <input
              v-if="action.type === 'send_text'"
              v-model="action.value"
              :aria-label="t('taskForm.inputText')"
              :placeholder="t('taskForm.textPlaceholder')"
              class="ui-input !h-9 !text-xs !px-2 w-full"
            />

            <!-- 2. 点击按钮 -->
            <div v-else-if="action.type === 'click_text_button'" class="flex flex-col gap-1 w-full">
              <input
                v-model="action.value"
                :aria-label="t('taskForm.buttonText')"
                :placeholder="t('taskForm.buttonPlaceholder')"
                class="ui-input !h-9 !text-xs !px-2 w-full"
              />
              <div class="text-[11px] text-[var(--sp-text-muted)] dark:text-[var(--sp-text-secondary)] flex items-center gap-1 px-0.5">
                <span class="text-sky-500 shrink-0">💡</span>
                <span>{{ t('taskForm.buttonHint') }}</span>
              </div>
            </div>

            <!-- 3. 发送骰子/表情 -->
            <div v-else-if="action.type === 'send_dice'" class="flex flex-col gap-1 w-full">
              <div class="flex items-center gap-2">
                <div class="w-44 shrink-0">
                  <CustomSelect
                    :model-value="getDiceModelValue(action.value)"
                    :options="diceSelectOptions"
                    @update:model-value="(val) => onDiceSelect(action, val)"
                  />
                </div>
                <input
                  v-if="!isKnownDice(action.value)"
                  v-model="action.value"
                  :aria-label="t('taskForm.inputDice')"
                  :placeholder="t('taskForm.dicePlaceholder')"
                  class="ui-input !h-9 !text-xs !px-2 flex-1"
                />
              </div>
              <div class="text-[11px] text-[var(--sp-text-muted)] dark:text-[var(--sp-text-secondary)] flex items-center gap-1 px-0.5">
                <span class="text-sky-500 shrink-0">💡</span>
                <span>{{ t('taskForm.sendDiceHint') }}</span>
              </div>
            </div>

            <!-- 4. 延迟 -->
            <input
              v-else-if="action.type === 'delay'"
              v-model="action.value"
              :aria-label="t('taskForm.inputDelay')"
              :placeholder="t('taskForm.delayPlaceholder')"
              class="ui-input !h-9 !text-xs !px-2 w-full"
            />

            <!-- 5. 触发 Bot 命令 -->
            <template v-else-if="action.type === 'bot_cmd'">
              <input
                v-model="action.value"
                :aria-label="t('taskForm.inputBotUsername')"
                :placeholder="t('taskForm.botUsernamePlaceholder')"
                class="ui-input !h-9 !text-xs !px-2 w-full"
              />
              <input
                v-model="action.commandPrefix"
                :aria-label="t('taskForm.inputCommandPrefix')"
                :placeholder="t('taskForm.commandPrefixPlaceholder')"
                class="ui-input !h-9 !text-xs !px-2 mt-1 w-full"
              />
            </template>

            <!-- 6. 自定义插件 -->
            <div v-else-if="action.type === 'custom_plugin'" class="flex flex-col gap-1.5 w-full">
              <div v-if="!manualPluginMode[action.id] && availablePlugins.length > 0" class="w-full">
                <CustomSelect
                  :model-value="action.value"
                  :options="getPluginOptions(action.value)"
                  :placeholder="t('taskForm.pluginSelectPlaceholder')"
                  className="w-full"
                  @update:model-value="(val) => onPluginSelect(action, val)"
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
                  class="shrink-0 text-[11px] text-sky-600 dark:text-sky-400 hover:underline px-1 py-1"
                  @click="manualPluginMode[action.id] = false"
                >
                  {{ t('taskForm.switchPluginSelect') }}
                </button>
              </div>

              <!-- 插件基本信息提示与在线调试快捷按钮 -->
              <div
                v-if="getPluginInfo(action.value)"
                class="flex items-center justify-between gap-1.5 text-[11px] text-sky-600 dark:text-sky-400 px-0.5"
              >
                <div class="flex items-center gap-1.5 truncate">
                  <span class="font-medium truncate">✧ {{ getPluginInfo(action.value)?.description || action.value }}</span>
                  <span class="shrink-0 text-[10px] px-1 py-0.5 rounded bg-sky-100 dark:bg-sky-950 text-sky-700 dark:text-sky-300 font-mono">
                    {{ getPluginInfo(action.value)?.mode }}
                  </span>
                  <span
                    v-if="getPluginInfo(action.value)?.version"
                    class="shrink-0 text-[10px] px-1 py-0.5 rounded bg-purple-100 dark:bg-purple-950/60 text-purple-700 dark:text-purple-300 font-mono"
                  >
                    v{{ getPluginInfo(action.value)?.version }}
                  </span>
                </div>
                <button
                  type="button"
                  class="shrink-0 text-[11px] text-sky-600 dark:text-sky-400 hover:text-sky-700 dark:hover:text-sky-300 inline-flex items-center gap-1 font-medium px-2 py-0.5 rounded bg-sky-50 dark:bg-sky-950/80 hover:bg-sky-100 dark:hover:bg-sky-900/60 border border-sky-200 dark:border-sky-800/60 transition-colors"
                  :title="t('taskForm.debugPluginTip')"
                  @click="openDebugModalForAction(action)"
                >
                  <Play class="w-2.5 h-2.5 fill-current" />
                  <span>{{ t('taskForm.debugPlugin') }}</span>
                </button>
              </div>

              <!-- 参数配置区域 (若插件声明了 params_schema) -->
              <div
                v-if="getPluginInfo(action.value)?.params_schema?.length"
                class="mt-1.5 p-2.5 bg-[var(--sp-surface-subtle)] bg-[var(--sp-surface)]/[0.02] border border-[var(--sp-border)] dark:border-[var(--sp-border)] rounded-[var(--sp-radius)] flex flex-col gap-2.5"
              >
                <div class="text-[11px] font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)] flex items-center justify-between">
                  <span class="flex items-center gap-1.5 font-semibold text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">
                    <SlidersHorizontal class="w-3.5 h-3.5 text-sky-500" />
                    <span>{{ t('taskForm.pluginParams') }}</span>
                  </span>
                </div>
                <div
                  v-for="field in getPluginInfo(action.value)?.params_schema"
                  :key="field.name"
                  class="flex flex-col gap-1 text-xs"
                >
                  <div class="flex items-baseline gap-1.5 flex-wrap">
                    <label
                      class="text-[11px] text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)] font-medium cursor-help"
                      :title="field.name"
                    >
                      {{ field.label || field.name }}
                    </label>
                    <span v-if="field.required" class="text-rose-500 text-xs font-bold leading-none" title="必填">*</span>
                    <span v-if="field.description" class="text-[10px] text-[var(--sp-text-muted)] dark:text-[var(--sp-text-secondary)] truncate" :title="field.description">
                      - {{ field.description }}
                    </span>
                  </div>

                  <!-- 布尔开关 (兼容 bool / boolean) -->
                  <label v-if="field.type === 'bool' || field.type === 'boolean'" class="inline-flex items-center gap-2 cursor-pointer mt-0.5">
                    <input
                      type="checkbox"
                      :checked="Boolean(getParamValue(action, field.name, field.default))"
                      class="rounded text-sky-600 focus:ring-sky-500 h-3.5 w-3.5"
                      @change="setParamValue(action, field.name, ($event.target as HTMLInputElement).checked)"
                    />
                    <span class="text-[11px] text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
                      {{ getParamValue(action, field.name, field.default) ? t('common.enabled') : t('common.disabled') }}
                    </span>
                  </label>

                  <!-- 下拉选择 (当类型为 select 或提供 options 时) -->
                  <select
                    v-else-if="(field.type === 'select' || (field.options && field.options.length > 0)) && field.options"
                    :value="getParamValue(action, field.name, field.default)"
                    class="ui-input !h-8 !text-xs !px-2 w-full bg-[var(--sp-surface)] dark:bg-[var(--sp-surface-elevated)]"
                    @change="setParamValue(action, field.name, ($event.target as HTMLSelectElement).value)"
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
                    :value="getParamValue(action, field.name, field.default)"
                    :placeholder="field.placeholder || String(field.default ?? '')"
                    class="ui-input !h-8 !text-xs !px-2 w-full"
                    @input="setParamValue(action, field.name, ($event.target as HTMLInputElement).value === '' ? undefined : Number(($event.target as HTMLInputElement).value))"
                  />

                  <!-- 字符串/文本输入 -->
                  <input
                    v-else
                    type="text"
                    :value="String(getParamValue(action, field.name, field.default) ?? '')"
                    :placeholder="field.placeholder || String(field.default ?? '')"
                    class="ui-input !h-8 !text-xs !px-2 w-full"
                    @input="setParamValue(action, field.name, ($event.target as HTMLInputElement).value)"
                  />
                </div>
              </div>

              <!-- 插件超时设置 -->
              <div v-if="getPluginInfo(action.value)" class="flex items-center gap-2 text-xs pt-1">
                <span class="text-[11px] text-[var(--sp-text-muted)] dark:text-[var(--sp-text-secondary)] whitespace-nowrap">{{ t('taskForm.pluginTimeout') }}:</span>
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

            <!-- 7. AI 识图 / AI 计算 动作 -->
            <div
              v-else-if="['vision_send', 'vision_click', 'calc_send', 'calc_click'].includes(action.type)"
              class="flex flex-col gap-1 w-full"
            >
              <input
                v-model="action.aiPrompt"
                :aria-label="t('taskForm.inputAiPrompt')"
                :placeholder="t('taskForm.aiPromptPlaceholder')"
                class="ui-input !h-9 !text-xs !px-2 w-full"
              />
              <div class="text-[11px] text-[var(--sp-text-muted)] dark:text-[var(--sp-text-secondary)] flex items-center gap-1 px-0.5">
                <span class="text-sky-500 shrink-0">💡</span>
                <span v-if="action.type === 'vision_send'">{{ t('taskForm.visionSendHint') }}</span>
                <span v-else-if="action.type === 'vision_click'">{{ t('taskForm.visionClickHint') }}</span>
                <span v-else-if="action.type === 'calc_send'">{{ t('taskForm.calcSendHint') }}</span>
                <span v-else-if="action.type === 'calc_click'">{{ t('taskForm.calcClickHint') }}</span>
              </div>
            </div>

            <span v-else class="h-9 flex items-center text-xs text-[var(--sp-text-muted)] px-2">-</span>
          </div>

          <!-- 操作按钮：高级设置/上移/下移/删除 -->
          <div class="flex items-center gap-0.5 shrink-0 pt-0.5">
            <button
              v-if="action.type !== 'delay'"
              type="button"
              class="p-1.5 text-[var(--sp-text-muted)] hover:text-sky-600 dark:hover:text-sky-400 hover:bg-sky-50 dark:hover:bg-sky-950/30 rounded-sm transition-colors"
              :class="{ '!text-sky-600 dark:!text-sky-400 bg-sky-50/80 dark:bg-sky-950/40': expandedAdvanced[action.id] || action.continue_on_error || action.skip_if_matched || action.stop_flow_on_terminal || action.wait_for_reply }"
              :title="expandedAdvanced[action.id] ? t('taskForm.collapseOptions') : t('taskForm.advancedActionOptions')"
              @click="toggleAdvanced(action.id)"
            >
              <SlidersHorizontal class="w-3.5 h-3.5" />
            </button>
            <button
              type="button"
              class="p-1.5 text-[var(--sp-text-muted)] hover:text-[var(--sp-text-secondary)] dark:hover:text-[var(--sp-text)] hover:bg-[var(--sp-surface-muted)] bg-[var(--sp-surface)]/[0.05] rounded-sm transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
              :aria-label="t('taskForm.moveUp')"
              :title="t('taskForm.moveUp')"
              :disabled="idx === 0"
              @click="emit('move', idx, -1)"
            >
              <ArrowUp class="w-3.5 h-3.5" />
            </button>
            <button
              type="button"
              class="p-1.5 text-[var(--sp-text-muted)] hover:text-[var(--sp-text-secondary)] dark:hover:text-[var(--sp-text)] hover:bg-[var(--sp-surface-muted)] bg-[var(--sp-surface)]/[0.05] rounded-sm transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
              :aria-label="t('taskForm.moveDown')"
              :title="t('taskForm.moveDown')"
              :disabled="idx === actions.length - 1"
              @click="emit('move', idx, 1)"
            >
              <ArrowDown class="w-3.5 h-3.5" />
            </button>
            <button
              type="button"
              class="p-1.5 text-[var(--sp-text-muted)] hover:text-rose-500 hover:bg-rose-50 dark:hover:bg-rose-500/10 rounded-sm transition-colors"
              :aria-label="t('taskForm.removeAction')"
              :title="t('taskForm.removeAction')"
              @click="emit('remove', idx)"
            >
              <Trash2 class="w-3.5 h-3.5" />
            </button>
          </div>
        </div>

        <!-- 高级管道配置抽屉：容错继续、条件跳过与宏变量 -->
        <div
          v-if="expandedAdvanced[action.id] && action.type !== 'delay'"
          class="border-t border-[var(--sp-border)] dark:border-[var(--sp-border)] p-2.5 sm:px-3 sm:py-2.5 bg-[var(--sp-surface)] dark:bg-black/20 flex flex-col gap-2 text-xs"
        >
          <div v-if="action.type === 'click_text_button'" class="flex flex-col gap-2">
            <label class="flex items-center gap-2">
              <input type="checkbox" :checked="(action.semantic_button?.mode ?? 'assist') === 'assist'" @change="setSemanticAssist(action, 'semantic_button', $event)" />
              {{ t('taskForm.jevButtonAssist') }}
            </label>
            <span class="text-[var(--sp-text-muted)]">{{ t('taskForm.jevButtonDefaultHint') }}</span>
            <button v-if="(action.semantic_button?.mode ?? 'assist') === 'assist'" type="button" class="self-start text-sky-700 dark:text-sky-400 hover:underline" @click="toggleJevGoal(action, 'semantic_button')">
              {{ jevGoalExpanded(action, 'semantic_button') ? t('taskForm.jevHideGoal') : t('taskForm.jevEditGoal') }}
            </button>
            <input v-if="(action.semantic_button?.mode ?? 'assist') === 'assist' && jevGoalExpanded(action, 'semantic_button')" :value="action.semantic_button?.goal ?? ''" @input="setSemanticGoal(action, 'semantic_button', $event)" :aria-label="t('taskForm.jevButtonGoal')" :placeholder="t('taskForm.jevButtonGoal')" class="ui-input" />
          </div>
          <div v-if="action.wait_for_reply" class="flex flex-col gap-2">
            <label class="flex items-center gap-2">
              <input type="checkbox" :checked="(action.semantic_result?.mode ?? 'assist') === 'assist'" @change="setSemanticAssist(action, 'semantic_result', $event)" />
              {{ t('taskForm.jevResultAssist') }}
            </label>
            <span class="text-[var(--sp-text-muted)]">{{ t('taskForm.jevResultDefaultHint') }}</span>
            <button v-if="(action.semantic_result?.mode ?? 'assist') === 'assist'" type="button" class="self-start text-sky-700 dark:text-sky-400 hover:underline" @click="toggleJevGoal(action, 'semantic_result')">
              {{ jevGoalExpanded(action, 'semantic_result') ? t('taskForm.jevHideGoal') : t('taskForm.jevEditGoal') }}
            </button>
            <input v-if="(action.semantic_result?.mode ?? 'assist') === 'assist' && jevGoalExpanded(action, 'semantic_result')" :value="action.semantic_result?.goal ?? ''" @input="setSemanticGoal(action, 'semantic_result', $event)" :aria-label="t('taskForm.jevResultGoal')" :placeholder="t('taskForm.jevResultGoal')" class="ui-input" />
          </div>
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <!-- 容错继续开关 -->
            <label class="flex items-start gap-2 cursor-pointer">
              <input
                type="checkbox"
                v-model="action.continue_on_error"
                class="rounded text-sky-600 focus:ring-sky-500 h-3.5 w-3.5 mt-0.5"
              />
              <div class="flex flex-col">
                <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">{{ t('taskForm.continueOnError') }}</span>
                <span class="text-[11px] text-[var(--sp-text-muted)] leading-snug">{{ t('taskForm.continueOnErrorDesc') }}</span>
              </div>
            </label>

            <!-- 终态停止流程开关 -->
            <label class="flex items-start gap-2 cursor-pointer">
              <input
                type="checkbox"
                v-model="action.stop_flow_on_terminal"
                class="rounded text-sky-600 focus:ring-sky-500 h-3.5 w-3.5 mt-0.5"
              />
              <div class="flex flex-col">
                <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">{{ t('taskForm.stopFlowOnTerminal') }}</span>
                <span class="text-[11px] text-[var(--sp-text-muted)] leading-snug">{{ t('taskForm.stopFlowOnTerminalDesc') }}</span>
              </div>
            </label>

            <!-- 条件跳过输入 -->
            <div class="flex flex-col gap-1">
              <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">{{ t('taskForm.skipIfMatched') }}</span>
              <input
                v-model="action.skip_if_matched"
                :placeholder="t('taskForm.skipIfMatchedPlaceholder')"
                class="ui-input !h-7 !text-xs !px-2 w-full"
              />
              <span class="text-[10px] text-[var(--sp-text-muted)]">{{ t('taskForm.skipIfMatchedDesc') }}</span>
            </div>
          </div>


          <!-- 等待机器人回复确认 (支持所有交互动作) -->
          <div
            class="pt-2 border-t border-[var(--sp-border)] dark:border-[var(--sp-border)] flex flex-col gap-2.5"
          >
            <label class="flex items-start gap-2 cursor-pointer">
              <input
                type="checkbox"
                :checked="Boolean(action.wait_for_reply)"
                class="rounded text-sky-600 focus:ring-sky-500 h-3.5 w-3.5 mt-0.5"
                @change="onToggleWaitForReply(action, ($event.target as HTMLInputElement).checked)"
              />
              <div class="flex flex-col">
                <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">
                  {{ t('taskForm.waitForReply') }}
                </span>
                <span class="text-[11px] text-[var(--sp-text-muted)] leading-snug">
                  {{ t('taskForm.waitForReplyDesc') }}
                </span>
              </div>
            </label>

            <!-- 展开回复确认规则设置 -->
            <div
              v-if="action.wait_for_reply"
              class="ml-5 p-2.5 rounded bg-[var(--sp-surface-subtle)] bg-[var(--sp-surface)]/[0.03] border border-[var(--sp-border)] flex flex-col gap-2.5"
            >
              <div class="flex flex-col gap-1">
                <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">
                  {{ t('taskForm.replySuccessPatterns') }}
                </span>
                <textarea
                  :value="getPatternsText(action.reply_success_patterns)"
                  :placeholder="t('taskForm.replySuccessPatternsPlaceholder')"
                  rows="2"
                  class="ui-input !h-auto !py-1 !text-xs !px-2 w-full font-mono"
                  @input="setSuccessPatterns(action, ($event.target as HTMLTextAreaElement).value)"
                  @blur="cleanSuccessPatterns(action)"
                />
              </div>

              <div class="flex flex-col gap-1">
                <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">
                  {{ t('taskForm.replyFailurePatterns') }}
                </span>
                <textarea
                  :value="getPatternsText(action.reply_failure_patterns)"
                  :placeholder="t('taskForm.replyFailurePatternsPlaceholder')"
                  rows="3"
                  class="ui-input !h-auto !py-1 !text-xs !px-2 w-full font-mono"
                  @input="setFailurePatterns(action, ($event.target as HTMLTextAreaElement).value)"
                  @blur="cleanFailurePatterns(action)"
                />
              </div>

              <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
                <div class="flex flex-col gap-1">
                  <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">
                    {{ t('taskForm.replyTimeout') }}
                  </span>
                  <input
                    v-model.number="action.reply_timeout_seconds"
                    type="number"
                    min="30"
                    max="3600"
                    :placeholder="t('taskForm.replyTimeoutPlaceholder')"
                    class="ui-input !h-7 !text-xs !px-2 w-full"
                  />
                </div>
                <div class="flex flex-col gap-1">
                  <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">
                    {{ t('taskForm.replyRetryInterval') }}
                  </span>
                  <input
                    v-model.number="action.reply_retry_interval"
                    type="number"
                    min="1"
                    max="300"
                    :placeholder="t('taskForm.replyRetryIntervalPlaceholder')"
                    class="ui-input !h-7 !text-xs !px-2 w-full"
                  />
                </div>
                <div class="flex flex-col gap-1">
                  <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">
                    {{ t('taskForm.replyRetryMaxAttempts') }}
                  </span>
                  <input
                    v-model.number="action.reply_retry_max_attempts"
                    type="number"
                    min="0"
                    max="10"
                    :placeholder="t('taskForm.replyRetryMaxAttemptsPlaceholder')"
                    class="ui-input !h-7 !text-xs !px-2 w-full"
                  />
                </div>
              </div>

              <div class="flex flex-col gap-1">
                <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">
                  {{ t('taskForm.replyRetryKeywords') }}
                </span>
                <textarea
                  :value="getPatternsText(action.reply_retry_keywords)"
                  :placeholder="t('taskForm.replyRetryKeywordsPlaceholder')"
                  rows="2"
                  class="ui-input !h-auto !py-1 !text-xs !px-2 w-full font-mono"
                  @input="setRetryKeywords(action, ($event.target as HTMLTextAreaElement).value)"
                  @blur="cleanRetryKeywords(action)"
                />
              </div>
            </div>
          </div>

          <!-- 宏变量快速填入 -->
          <div class="flex flex-wrap items-center gap-1.5 pt-1 border-t border-[var(--sp-border)] dark:border-[var(--sp-border)]">
            <span class="text-[11px] text-[var(--sp-text-muted)] flex items-center gap-1">
              <Sparkles class="w-3 h-3 text-amber-500" />
              {{ t('taskForm.macroHelper') }}:
            </span>
            <button
              v-for="m in MACRO_PRESETS"
              :key="m.label"
              type="button"
              class="px-1.5 py-0.5 text-[10px] font-mono bg-sky-50 dark:bg-sky-950/40 text-sky-700 dark:text-sky-300 border border-sky-200/60 dark:border-sky-800/40 rounded hover:bg-sky-100 transition-colors"
              :title="m.desc"
              @click="insertMacro(action, m.label)"
            >
              {{ m.label }}
            </button>
          </div>
        </div>
      </div>

      <!-- 添加动作按钮 -->
      <button
        type="button"
        class="flex items-center gap-1.5 px-3 py-2.5 text-xs text-[var(--sp-text-muted)] hover:text-sky-600 dark:hover:text-sky-400 border border-dashed border-[var(--sp-border-strong)] dark:border-[var(--sp-border)] hover:border-sky-400/60 dark:hover:border-sky-500/40 hover:bg-sky-50/50 dark:hover:bg-sky-500/5 transition-colors w-full justify-center"
        @click="emit('add')"
      >
        <Plus class="w-3.5 h-3.5" /> {{ t('taskForm.addAction') }}
      </button>
    </div>

    <!-- 自适应动态冷却调度 (Adaptive Cooldown Rescheduling) -->
    <div class="mt-4 pt-3 border-t border-[var(--sp-border)] dark:border-[var(--sp-border)] space-y-3">
      <div class="flex items-center justify-between">
        <div class="flex flex-col">
          <span class="text-xs font-semibold text-[var(--sp-text-secondary)] dark:text-[var(--sp-text)]">
            {{ t('taskForm.adaptiveSchedule') }}
          </span>
          <span class="text-[11px] text-[var(--sp-text-muted)] dark:text-[var(--sp-text-secondary)]">
            {{ t('taskForm.adaptiveScheduleDesc') }}
          </span>
        </div>
        <input
          type="checkbox"
          :checked="adaptiveScheduleEnabled"
          class="rounded text-sky-600 focus:ring-sky-500 h-4 w-4 cursor-pointer"
          @change="emit('update:adaptiveScheduleEnabled', ($event.target as HTMLInputElement).checked)"
        />
      </div>

      <div v-if="adaptiveScheduleEnabled" class="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-1">
        <div class="flex flex-col gap-1">
          <span class="text-[11px] font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
            {{ t('taskForm.paddingSeconds') }}
          </span>
          <input
            type="number"
            min="0"
            max="86400"
            :value="adaptiveSchedulePaddingSeconds ?? 30"
            :placeholder="t('taskForm.paddingSecondsPlaceholder')"
            class="ui-input !h-8 !text-xs !px-2 w-full"
            @input="emit('update:adaptiveSchedulePaddingSeconds', Number(($event.target as HTMLInputElement).value) || 0)"
          />
          <span class="text-[10px] text-[var(--sp-text-muted)]">
            {{ t('taskForm.paddingSecondsHint') }}
          </span>
        </div>

        <div class="flex flex-col gap-1">
          <span class="text-[11px] font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
            {{ t('taskForm.customPatterns') }}
          </span>
          <input
            type="text"
            :value="(adaptiveSchedulePatterns || []).join(', ')"
            :placeholder="t('taskForm.customPatternsPlaceholder')"
            class="ui-input !h-8 !text-xs !px-2 w-full"
            @input="emit('update:adaptiveSchedulePatterns', ($event.target as HTMLInputElement).value.split(',').map(s => s.trim()).filter(Boolean))"
          />
          <span class="text-[10px] text-[var(--sp-text-muted)]">
            {{ t('taskForm.customPatternsHint') }}
          </span>
        </div>
      </div>
    </div>
  </div>

  <!-- 动作内联插件调试弹窗 -->
  <Modal
    :title="`${t('taskForm.debugPlugin')}: ${debugAction?.value ?? ''}`"
    :is-open="isActionDebugModalOpen"
    max-width-class="max-w-xl"
    z-index-class="z-[110]"
    @close="isActionDebugModalOpen = false"
  >
    <div v-if="debugAction" class="space-y-4 text-xs">
      <div class="flex items-center justify-between gap-2 text-[var(--sp-text-muted)] dark:text-[var(--sp-text-secondary)] text-[11px]">
        <span class="truncate">{{ debugPluginInfo?.description || debugAction.value }}</span>
        <span class="shrink-0 font-mono px-1.5 py-0.5 rounded text-[10px] bg-sky-100 dark:bg-sky-950 text-sky-700 dark:text-sky-300">
          {{ debugPluginInfo?.mode || 'reactive' }}
        </span>
      </div>

      <!-- 模式提示 -->
      <div
        class="p-2.5 rounded border text-[11px] leading-relaxed"
        :class="debugPluginInfo?.mode === 'active' ? 'border-emerald-200/70 bg-emerald-50/40 dark:border-emerald-900/50 dark:bg-emerald-950/20 text-emerald-800 dark:text-emerald-300' : 'border-sky-200/70 bg-sky-50/40 dark:border-sky-900/50 dark:bg-sky-950/20 text-sky-800 dark:text-sky-300'"
      >
        {{ debugPluginInfo?.mode === 'active' ? t('settings.pluginsPlaygroundModeActiveTip') : t('settings.pluginsPlaygroundModeReactiveTip') }}
      </div>

      <!-- 模拟触发消息 (仅 reactive 或提供时输入) -->
      <div v-if="debugPluginInfo?.mode !== 'active'" class="space-y-1">
        <label class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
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
      <div v-if="debugPluginInfo?.params_schema && debugPluginInfo.params_schema.length" class="p-3 bg-[var(--sp-surface-subtle)] bg-[var(--sp-surface)]/[0.02] border border-[var(--sp-border)] dark:border-[var(--sp-border)] rounded space-y-2">
        <div class="font-medium text-[11px] text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsTestParamsLabel') }}
        </div>
        <div
          v-for="field in debugPluginInfo.params_schema"
          :key="field.name"
          class="flex flex-col gap-1"
        >
          <div class="flex items-baseline gap-1.5 flex-wrap text-[10px] text-[var(--sp-text-muted)]">
            <span class="font-medium text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]" :title="field.name">{{ field.label || field.name }}</span>
            <span v-if="field.required" class="text-rose-500 text-xs font-bold leading-none" title="必填">*</span>
            <span v-if="field.description" class="text-[10px] text-[var(--sp-text-muted)] dark:text-[var(--sp-text-secondary)] truncate" :title="field.description">
              - {{ field.description }}
            </span>
          </div>
          <label v-if="field.type === 'bool' || field.type === 'boolean'" class="inline-flex items-center gap-2 cursor-pointer">
            <input
              type="checkbox"
              :checked="Boolean(debugParams[field.name])"
              class="rounded text-sky-600 focus:ring-sky-500 h-3.5 w-3.5"
              @change="debugParams[field.name] = ($event.target as HTMLInputElement).checked"
            />
            <span class="text-[11px] text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
              {{ debugParams[field.name] ? t('common.enabled') : t('common.disabled') }}
            </span>
          </label>
          <select
            v-else-if="(field.type === 'select' || (field.options && field.options.length > 0)) && field.options"
            :value="debugParams[field.name]"
            class="ui-input !h-8 !text-xs !px-2 w-full bg-[var(--sp-surface)] dark:bg-[var(--sp-surface-elevated)]"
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
          class="ui-btn-secondary !py-1 !px-2.5 !text-xs"
          @click="applyDebugParamsToAction"
        >
          {{ t('common.save') }}
        </button>

        <button
          type="button"
          class="ui-btn-primary !px-4 !py-1.5 !text-xs inline-flex items-center gap-1.5"
          :disabled="debugRunning"
          @click="runActionPluginTest"
        >
          <RefreshCw v-if="debugRunning" class="w-3.5 h-3.5 animate-spin" />
          <Play v-else class="w-3.5 h-3.5 fill-current" />
          {{ debugRunning ? t('settings.pluginsTestRunning') : t('settings.pluginsRunTest') }}
        </button>
      </div>

      <!-- 调试结果回显 -->
      <div v-if="debugResult" class="p-3 border rounded space-y-2 transition-all" :class="debugResult.success && debugResult.handled ? 'border-emerald-500/50 bg-emerald-50/20 dark:bg-emerald-950/20' : (debugResult.error ? 'border-red-500/50 bg-red-50/20 dark:bg-red-950/20' : 'border-amber-500/50 bg-amber-50/20 dark:bg-amber-950/20')">
        <div class="flex items-center justify-between gap-2 flex-wrap">
          <div class="flex items-center gap-1.5 font-medium">
            <CheckCircle2 v-if="debugResult.success && debugResult.handled" class="w-4 h-4 text-emerald-600 dark:text-emerald-400" />
            <AlertCircle v-else class="w-4 h-4 text-amber-600 dark:text-amber-400" />
            <span>{{ debugResult.handled ? t('settings.pluginsHandledTrue') : (debugResult.error ? t('settings.pluginsHandledError') : t('settings.pluginsHandledFalse')) }}</span>
          </div>
          <div class="flex items-center gap-1 text-[11px] text-[var(--sp-text-muted)] font-mono">
            <Clock class="w-3 h-3" />
            <span>{{ debugResult.duration_ms }} ms</span>
          </div>
        </div>

        <div v-if="debugResult.reply_text" class="p-2 bg-[var(--sp-surface)] dark:bg-black/30 rounded border border-[var(--sp-border)] dark:border-[var(--sp-border)]">
          <span class="text-[10px] text-[var(--sp-text-muted)] block mb-0.5">{{ t('settings.pluginsReplyOutput') }}</span>
          <div class="font-mono text-xs text-sky-600 dark:text-sky-300 font-semibold select-all">
            {{ debugResult.reply_text }}
          </div>
        </div>

        <div v-if="debugResult.logs && debugResult.logs.length" class="space-y-1">
          <span class="text-[10px] text-[var(--sp-text-muted)] block">{{ t('settings.pluginsLogsLabel') }}</span>
          <div class="p-2 bg-[var(--sp-terminal-bg)] text-[var(--sp-text)] rounded font-mono text-[11px] max-h-28 overflow-y-auto space-y-0.5 select-all">
            <div v-for="(log, idx) in debugResult.logs" :key="idx">{{ log }}</div>
          </div>
        </div>
      </div>
    </div>
  </Modal>
</template>
