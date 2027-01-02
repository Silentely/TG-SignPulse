<script setup lang="ts">
/**
 * 单个任务动作步骤卡片：包含动作类型选择、主输入区、排序/删除工具栏与高级管道抽屉。
 */
import { ref, computed } from 'vue'
import {
  Trash2,
  ArrowUp,
  ArrowDown,
  GripVertical,
  SlidersHorizontal,
  Sparkles,
} from '@lucide/vue'
import TaskDictTextInput from './TaskDictTextInput.vue'
import CustomSelect from '../CustomSelect.vue'
import TaskActionPluginConfig from './TaskActionPluginConfig.vue'
import TaskActionReplyRules from './TaskActionReplyRules.vue'
import TaskJoinChatConfig from './TaskJoinChatConfig.vue'
import SortableStepItem from './SortableStepItem.vue'
import MotionCollapse from '../motion/MotionCollapse.vue'
import type { TaskActionItem, TaskActionType } from '../../lib/types'
import { activeJoinReply } from '../../lib/task-join-chat-flow'
import type { PluginInfo } from '../../lib/api'
import TaskGroupReplyConfig from './TaskGroupReplyConfig.vue'
import { useI18n } from '../../composables/useI18n'

const props = withDefaults(defineProps<{
  action: TaskActionItem
  account?: string
  chatId?: number
  chatName?: string
  threadId?: number
  hasPrecedingMessageAction?: boolean
  multiTargetBlocked?: boolean
  index: number
  total: number
  allowCustomPlugin: boolean
  allowJoinChat?: boolean
  allowAiGroupReply?: boolean
  debugMode?: boolean
  firstMovableIndex?: number
  availablePlugins: PluginInfo[]
  pluginInfo: PluginInfo | null
  dragInstructionsId?: string
}>(), {
  allowJoinChat: true,
  allowAiGroupReply: true,
  firstMovableIndex: 0,
})

const emit = defineEmits<{
  (e: 'move', idx: number, delta: number): void
  (e: 'remove', idx: number): void
  (e: 'debug-plugin', action: TaskActionItem): void
}>()

const { t } = useI18n()

const expandedAdvanced = ref(false)
const expandedJevGoals = ref<Record<string, boolean>>({})
const handleElRef = ref<HTMLElement | null>(null)

const actionTypeOptions = computed(() => [
  { label: t('taskForm.sendText'), value: 'send_text' },
  { label: t('taskForm.clickButton'), value: 'click_text_button' },
  { label: t('taskForm.sendDice'), value: 'send_dice' },
  { label: t('taskForm.joinChat'), value: 'join_chat', disabled: props.allowJoinChat === false },
  { label: t('taskForm.botCmd'), value: 'bot_cmd', disabled: props.debugMode },
  { label: t('taskForm.delay'), value: 'delay' },
  { label: t('taskForm.aiVision'), value: '_ai_vision', group: true, disabled: true },
  { label: t('taskForm.visionSend'), value: 'vision_send', indent: true },
  { label: t('taskForm.visionClick'), value: 'vision_click', indent: true },
  { label: t('taskForm.aiCalc'), value: '_ai_calc', group: true, disabled: true },
  { label: t('taskForm.calcSend'), value: 'calc_send', indent: true },
  { label: t('taskForm.calcClick'), value: 'calc_click', indent: true },
  { label: t('taskForm.aiReply'), value: '_ai_reply', group: true, disabled: true },
  ...(props.allowAiGroupReply ? [{ label: t('taskForm.groupReply'), value: 'ai_group_reply', indent: true, disabled: props.debugMode }] : []),
  { label: t('taskForm.poetryReply'), value: 'poetry_reply', indent: true },
  { label: t('taskForm.customPlugin'), value: 'custom_plugin', disabled: props.allowCustomPlugin === false },
])

const configuredGroupReplies = new WeakSet<object>()

function selectActionType(value: string | number) {
  const nextType = value as TaskActionType
  if (nextType === props.action.type) return
  if (props.action.type === 'ai_group_reply') configuredGroupReplies.add(props.action)
  if (props.action.type === 'click_text_button') {
    delete props.action.matchMode
    delete props.action.buttonIndex
    delete props.action.debugButtonSource
  }
  if (nextType === 'join_chat' || props.action.type === 'join_chat') {
    props.action.value = ''
  }
  if (props.action.type === 'poetry_reply' && nextType !== 'poetry_reply') {
    delete props.action.replyMode
  }
  // 仅首次切换为 AI 群聊回复且尚未配置时给默认提醒天数；切换走再切回应保留用户自定义或留空关闭。
  if (nextType === 'ai_group_reply' && !configuredGroupReplies.has(props.action)) {
    props.action.remindAfterDays = 25
    configuredGroupReplies.add(props.action)
  }
  props.action.type = nextType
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
  return DICE_PRESETS.some((d) => d.value === target)
}

const getDiceModelValue = (val?: string) => {
  if (!val) return '🎲'
  return isKnownDice(val) ? val : '__custom__'
}

const onDiceSelect = (val: string | number) => {
  const str = String(val)
  if (str === '__custom__') {
    if (isKnownDice(props.action.value)) {
      props.action.value = ''
    }
  } else {
    props.action.value = str
  }
}

function setSemanticAssist(key: 'semantic_button' | 'semantic_result', event: Event) {
  const enabled = (event.target as HTMLInputElement).checked
  props.action[key] = { ...props.action[key], mode: enabled ? 'assist' : 'off' }
}

function setSemanticGoal(key: 'semantic_button' | 'semantic_result', event: Event) {
  props.action[key] = { mode: 'assist', ...props.action[key], goal: (event.target as HTMLInputElement).value }
}

function jevGoalExpanded(key: 'semantic_button' | 'semantic_result') {
  return expandedJevGoals.value[key] ?? Boolean(props.action[key]?.goal)
}

function toggleJevGoal(key: 'semantic_button' | 'semantic_result') {
  expandedJevGoals.value[key] = !jevGoalExpanded(key)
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

const insertMacro = (macro: string) => {
  if (['send_text', 'click_text_button', 'join_chat'].includes(props.action.type)) {
    props.action.value = (props.action.value || '') + macro
  } else if (['vision_send', 'vision_click', 'calc_send', 'calc_click', 'poetry_reply'].includes(props.action.type)) {
    props.action.aiPrompt = (props.action.aiPrompt || '') + macro
  }
}

const supportsMacroInsert = computed(() =>
  ['send_text', 'click_text_button', 'join_chat', 'vision_send', 'vision_click', 'calc_send', 'calc_click', 'poetry_reply'].includes(props.action.type),
)

const hasActiveAdvancedOptions = computed(() =>
  expandedAdvanced.value ||
  Boolean(props.action.continue_on_error) ||
  Boolean(props.action.skip_if_matched) ||
  Boolean(props.action.stop_flow_on_terminal) ||
  Boolean(props.action.wait_for_reply),
)
</script>

<template>
  <SortableStepItem
    :id="action.id"
    :index="index"
    :handle="handleElRef"
    :key="dragInstructionsId && !debugMode ? 'sortable' : 'static'"
    :enabled="Boolean(dragInstructionsId) && !debugMode"
    v-slot="{ isDragging: isDndDragging, isDropTarget: isDndDropTarget }"
  >
    <div
      class="border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] rounded-[var(--sp-radius)] transition-[border-color,box-shadow,opacity,background-color] duration-150 hover:border-[var(--sp-border-strong)]"
      :class="{
        'opacity-85 shadow-[var(--sp-shadow-lg)] !border-[var(--sp-accent)] ring-1 ring-[var(--sp-accent)]/40 z-20 relative bg-[var(--sp-surface)]': isDndDragging,
        '!border-[var(--sp-accent)] ring-1 ring-[var(--sp-accent)]': isDndDropTarget && !isDndDragging,
      }"
    >
    <div
      class="flex items-start gap-2 p-2 sm:p-3"
      :class="{ 'flex-wrap': ['join_chat', 'ai_group_reply'].includes(action.type) || debugMode || action.type === 'send_text' }"
    >
      <!-- 拖拽把手（@dnd-kit/vue） -->
      <button
        v-if="dragInstructionsId && !debugMode"
        ref="handleElRef"
        type="button"
        class="sp-drag-handle shrink-0 mt-1.5 p-0.5 rounded-sm cursor-grab active:cursor-grabbing text-[var(--sp-text-muted)] hover:text-[var(--sp-accent)] transition-colors touch-none select-none"
        :title="t('taskForm.dragToReorder')"
        :aria-label="t('taskForm.dragToReorder')"
        :aria-roledescription="t('taskForm.dragRoleDescription')"
        :aria-describedby="dragInstructionsId"
      >
        <GripVertical class="w-4 h-4" />
      </button>

      <!-- 动作类型下拉 -->
      <div
        class="shrink-0 pt-0.5"
        :class="['join_chat', 'ai_group_reply'].includes(action.type)
          ? 'w-[148px] sm:w-[184px]'
          : (debugMode || action.type === 'send_text')
            ? 'w-[148px] sm:w-[152px]'
            : 'w-[132px] sm:w-[152px]'"
      >
        <CustomSelect
          :model-value="action.type"
          :options="actionTypeOptions"
          :min-dropdown-width="200"
          className="w-full"
          @update:model-value="selectActionType"
        />
      </div>

      <!-- 动作具体输入/配置区 -->
      <div
        class="flex-1 min-w-0"
        :class="{ 'order-last basis-full': ['join_chat', 'ai_group_reply'].includes(action.type), 'order-last basis-full sm:order-none sm:basis-0': (debugMode || action.type === 'send_text') && !['join_chat', 'ai_group_reply'].includes(action.type) }"
      >
        <!-- 1. 发送文本 -->
        <TaskDictTextInput v-if="action.type === 'send_text'" v-model="action.value" />

        <TaskGroupReplyConfig
          v-else-if="action.type === 'ai_group_reply'"
          :action="action"
          :account="account"
          :chat-id="chatId"
          :chat-name="chatName"
          :thread-id="threadId"
          :has-preceding-message-action="hasPrecedingMessageAction"
          :multi-target-blocked="multiTargetBlocked"
        />

        <!-- 2. 点击按钮 -->
        <div v-else-if="action.type === 'click_text_button'" class="flex flex-col gap-1 w-full">
          <input
            v-model="action.value"
            :aria-label="t('taskForm.buttonText')"
            :readonly="!!action.debugButtonSource"
            :placeholder="t('taskForm.buttonPlaceholder')"
            class="ui-input !h-9 !text-xs !px-2 w-full"
          />
          <div class="text-[11px] text-[var(--sp-text-muted)] flex items-center gap-1 px-0.5">
            <span class="text-[var(--sp-info)] shrink-0">💡</span>
            <span v-if="action.debugButtonSource">
              {{ t('taskDebug.boundButtonHint', { position: action.debugButtonSource.buttonIndex + 1 }) }}
            </span>
            <span v-else-if="action.buttonIndex != null">
              {{ t('taskDebug.savedButtonHint', { position: action.buttonIndex + 1 }) }}
            </span>
            <span v-else>{{ t(action.matchMode === 'exact' ? 'taskDebug.exactButtonHint' : 'taskForm.buttonHint') }}</span>
          </div>
        </div>

        <!-- 3. 发送骰子/表情 -->
        <div v-else-if="action.type === 'send_dice'" class="flex flex-col gap-1 w-full">
          <div class="flex items-center gap-2">
            <div class="w-44 shrink-0">
              <CustomSelect
                :model-value="getDiceModelValue(action.value)"
                :options="diceSelectOptions"
                @update:model-value="onDiceSelect"
              />
            </div>
            <input
              v-if="!isKnownDice(action.value)"
              v-model="action.value"
              :aria-label="t('taskForm.inputDice')"
              :placeholder="t('taskForm.dicePlaceholder')"
              class="ui-input !h-9 !text-xs !px-2 min-w-0 flex-1"
            />
          </div>
          <div class="text-[11px] text-[var(--sp-text-muted)] flex items-center gap-1 px-0.5">
            <span class="text-[var(--sp-info)] shrink-0">💡</span>
            <span>{{ t('taskForm.sendDiceHint') }}</span>
          </div>
        </div>

        <TaskJoinChatConfig v-else-if="action.type === 'join_chat'" :action="action" :allow-automatic="allowJoinChat && !debugMode" />

        <!-- 4. 延迟 -->
        <input
          v-else-if="action.type === 'delay'"
          v-model="action.value"
          :aria-label="t('taskForm.inputDelay')"
          :placeholder="t(debugMode ? 'taskDebug.delayRange' : 'taskForm.delayPlaceholder')"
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
        <TaskActionPluginConfig
          v-else-if="action.type === 'custom_plugin'"
          :action="action"
          :available-plugins="availablePlugins"
          :plugin-info="pluginInfo"
          @debug="emit('debug-plugin', $event)"
        />

        <!-- 7. AI 识图 / AI 计算 动作 -->
        <div
          v-else-if="['vision_send', 'vision_click', 'calc_send', 'calc_click', 'poetry_reply'].includes(action.type)"
          class="flex flex-col gap-1 w-full"
        >
          <div class="flex flex-col sm:flex-row gap-1.5 w-full">
            <CustomSelect
              v-if="action.type === 'poetry_reply'"
              :model-value="action.replyMode || 'auto'"
              :aria-label="t('taskForm.poetryReplyMode')"
              :options="[
                { label: t('taskForm.poetryReplyModeAuto'), value: 'auto' },
                { label: t('taskForm.poetryReplyModeText'), value: 'text' },
                { label: t('taskForm.poetryReplyModeButton'), value: 'button' },
              ]"
              class="sm:w-36 shrink-0"
              @update:model-value="(val) => { action.replyMode = String(val) as 'auto' | 'text' | 'button' }"
            />
            <input
              v-model="action.aiPrompt"
              :aria-label="t('taskForm.inputAiPrompt')"
              :placeholder="t('taskForm.aiPromptPlaceholder')"
              class="ui-input !h-9 !text-xs !px-2 w-full"
            />
          </div>
          <div class="text-[11px] text-[var(--sp-text-muted)] flex items-center gap-1 px-0.5">
            <span class="text-[var(--sp-info)] shrink-0">💡</span>
            <span v-if="action.type === 'vision_send'">{{ t('taskForm.visionSendHint') }}</span>
            <span v-else-if="action.type === 'vision_click'">{{ t('taskForm.visionClickHint') }}</span>
            <span v-else-if="action.type === 'calc_send'">{{ t('taskForm.calcSendHint') }}</span>
            <span v-else-if="action.type === 'calc_click'">{{ t('taskForm.calcClickHint') }}</span>
            <span v-else-if="action.type === 'poetry_reply'">{{ t('taskForm.poetryReplyHint') }}</span>
          </div>
        </div>

        <span v-else class="h-9 flex items-center text-xs text-[var(--sp-text-muted)] px-2">-</span>
      </div>

      <!-- 操作按钮：高级设置/上移/下移/删除 -->
      <div
        class="flex items-center gap-0.5 shrink-0 pt-0.5"
        :class="{
          'ml-auto': ['join_chat', 'ai_group_reply'].includes(action.type),
          'ml-auto sm:ml-0': (debugMode || action.type === 'send_text') && !['join_chat', 'ai_group_reply'].includes(action.type),
        }"
      >
        <button
          v-if="action.type !== 'delay'"
          type="button"
          class="p-1.5 text-[var(--sp-text-muted)] hover:text-[var(--sp-info-text)] hover:bg-[var(--sp-info-soft)] rounded-sm transition-colors cursor-pointer"
          :class="{ '!text-[var(--sp-info-text)] bg-[var(--sp-info-soft)]': hasActiveAdvancedOptions }"
          :title="expandedAdvanced ? t('taskForm.collapseOptions') : t('taskForm.advancedActionOptions')"
          :aria-label="expandedAdvanced ? t('taskForm.collapseOptions') : t('taskForm.advancedActionOptions')"
          @click="expandedAdvanced = !expandedAdvanced"
        >
          <SlidersHorizontal class="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          class="p-1.5 text-[var(--sp-text-muted)] hover:text-[var(--sp-text)] hover:bg-[var(--sp-surface-muted)] rounded-sm transition-colors disabled:opacity-30 disabled:cursor-not-allowed cursor-pointer"
          :aria-label="t('taskForm.moveUp')"
          :title="t('taskForm.moveUp')"
          :disabled="index <= firstMovableIndex"
          @click="emit('move', index, -1)"
        >
          <ArrowUp class="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          class="p-1.5 text-[var(--sp-text-muted)] hover:text-[var(--sp-text)] hover:bg-[var(--sp-surface-muted)] rounded-sm transition-colors disabled:opacity-30 disabled:cursor-not-allowed cursor-pointer"
          :aria-label="t('taskForm.moveDown')"
          :title="t('taskForm.moveDown')"
          :disabled="index === total - 1"
          @click="emit('move', index, 1)"
        >
          <ArrowDown class="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          class="p-1.5 text-[var(--sp-text-muted)] hover:text-[var(--sp-danger-text)] hover:bg-[var(--sp-danger-soft)] rounded-sm transition-colors cursor-pointer"
          :aria-label="t('taskForm.removeAction')"
          :title="t('taskForm.removeAction')"
          @click="emit('remove', index)"
        >
          <Trash2 class="w-3.5 h-3.5" />
        </button>
      </div>
    </div>

    <!-- 高级管道配置抽屉：语义辅助、容错继续、条件跳过、回复确认与宏变量（MotionCollapse 平滑让位） -->
    <MotionCollapse :open="expandedAdvanced && action.type !== 'delay'">
      <div class="border-t border-[var(--sp-border)] p-2.5 sm:px-3 sm:py-2.5 bg-[var(--sp-surface)] flex flex-col gap-2 text-xs">
      <div v-if="action.type === 'click_text_button' && !action.debugButtonSource" class="flex flex-col gap-2">
        <label class="flex items-center gap-2 cursor-pointer">
          <input
            type="checkbox"
            class="ui-checkbox h-3.5 w-3.5"
            :checked="(action.semantic_button?.mode ?? 'assist') === 'assist'"
            @change="setSemanticAssist('semantic_button', $event)"
          />
          {{ t('taskForm.jevButtonAssist') }}
        </label>
        <span class="text-[var(--sp-text-muted)]">{{ t('taskForm.jevButtonDefaultHint') }}</span>
        <button
          v-if="(action.semantic_button?.mode ?? 'assist') === 'assist'"
          type="button"
          class="self-start text-[var(--sp-info-text)] hover:underline cursor-pointer"
          @click="toggleJevGoal('semantic_button')"
        >
          {{ jevGoalExpanded('semantic_button') ? t('taskForm.jevHideGoal') : t('taskForm.jevEditGoal') }}
        </button>
        <input
          v-if="(action.semantic_button?.mode ?? 'assist') === 'assist' && jevGoalExpanded('semantic_button')"
          :value="action.semantic_button?.goal ?? ''"
          :aria-label="t('taskForm.jevButtonGoal')"
          :placeholder="t('taskForm.jevButtonGoal')"
          class="ui-input"
          @input="setSemanticGoal('semantic_button', $event)"
        />
      </div>

      <div v-if="action.wait_for_reply" class="flex flex-col gap-2">
        <label class="flex items-center gap-2 cursor-pointer">
          <input
            type="checkbox"
            class="ui-checkbox h-3.5 w-3.5"
            :checked="(action.semantic_result?.mode ?? 'assist') === 'assist'"
            @change="setSemanticAssist('semantic_result', $event)"
          />
          {{ t('taskForm.jevResultAssist') }}
        </label>
        <span class="text-[var(--sp-text-muted)]">{{ t('taskForm.jevResultDefaultHint') }}</span>
        <button
          v-if="(action.semantic_result?.mode ?? 'assist') === 'assist'"
          type="button"
          class="self-start text-[var(--sp-info-text)] hover:underline cursor-pointer"
          @click="toggleJevGoal('semantic_result')"
        >
          {{ jevGoalExpanded('semantic_result') ? t('taskForm.jevHideGoal') : t('taskForm.jevEditGoal') }}
        </button>
        <input
          v-if="(action.semantic_result?.mode ?? 'assist') === 'assist' && jevGoalExpanded('semantic_result')"
          :value="action.semantic_result?.goal ?? ''"
          :aria-label="t('taskForm.jevResultGoal')"
          :placeholder="t('taskForm.jevResultGoal')"
          class="ui-input"
          @input="setSemanticGoal('semantic_result', $event)"
        />
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <!-- 容错继续开关 -->
        <label class="flex items-start gap-2 cursor-pointer">
          <input
            v-model="action.continue_on_error"
            type="checkbox"
            class="ui-checkbox h-3.5 w-3.5 mt-0.5"
          />
          <div class="flex flex-col">
            <span class="font-medium text-[var(--sp-text)]">{{ t('taskForm.continueOnError') }}</span>
            <span class="text-[11px] text-[var(--sp-text-muted)] leading-snug">{{ t('taskForm.continueOnErrorDesc') }}</span>
          </div>
        </label>

        <!-- 终态停止流程开关 -->
        <label class="flex items-start gap-2 cursor-pointer">
          <input
            v-model="action.stop_flow_on_terminal"
            type="checkbox"
            class="ui-checkbox h-3.5 w-3.5 mt-0.5"
          />
          <div class="flex flex-col">
            <span class="font-medium text-[var(--sp-text)]">{{ t('taskForm.stopFlowOnTerminal') }}</span>
            <span class="text-[11px] text-[var(--sp-text-muted)] leading-snug">{{ t('taskForm.stopFlowOnTerminalDesc') }}</span>
          </div>
        </label>

        <!-- 条件跳过输入 -->
        <div class="flex flex-col gap-1">
          <span class="font-medium text-[var(--sp-text)]">{{ t('taskForm.skipIfMatched') }}</span>
          <input
            v-model="action.skip_if_matched"
            :placeholder="t('taskForm.skipIfMatchedPlaceholder')"
            class="ui-input !h-7 !text-xs !px-2 w-full"
          />
          <span class="text-[10px] text-[var(--sp-text-muted)]">{{ t('taskForm.skipIfMatchedDesc') }}</span>
        </div>
      </div>

      <!-- 等待机器人回复确认 -->
      <TaskActionReplyRules v-if="action.type !== 'ai_group_reply'" :action="action" />

      <!-- 宏变量快速填入 -->
      <div v-if="supportsMacroInsert && !activeJoinReply(action) && !action.debugButtonSource" class="flex flex-wrap items-center gap-1.5 pt-1 border-t border-[var(--sp-border)]">
        <span class="text-[11px] text-[var(--sp-text-muted)] flex items-center gap-1">
          <Sparkles class="w-3 h-3 text-[var(--sp-warning)]" />
          {{ t('taskForm.macroHelper') }}:
        </span>
        <button
          v-for="m in MACRO_PRESETS"
          :key="m.label"
          type="button"
          class="px-1.5 py-0.5 text-[10px] font-mono bg-[var(--sp-info-soft)] text-[var(--sp-info-text)] border border-[var(--sp-info)]/30 rounded hover:bg-[var(--sp-accent-soft)] transition-colors cursor-pointer"
          :title="m.desc"
          @click="insertMacro(m.label)"
        >
          {{ m.label }}
        </button>
      </div>
      </div>
    </MotionCollapse>
    </div>
  </SortableStepItem>
</template>
