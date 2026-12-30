<script setup lang="ts">
/**
 * 任务表单：动作序列编辑区块（支持拖拽排序、高级管道容错、自适应冷却调度与插件在线调试）。
 */
import { ref, computed, onMounted, useId } from 'vue'
import { Accessibility } from '@dnd-kit/dom'
import { Plus } from '@lucide/vue'
import { DragDropProvider, type DragDropProviderProps, type DragEndEvent, type DragOverEvent, type DragStartEvent } from '@dnd-kit/vue'
import { isSortable } from '@dnd-kit/vue/sortable'
import TaskActionStepCard from './TaskActionStepCard.vue'
import TaskActionPluginDebugModal from './TaskActionPluginDebugModal.vue'
import MotionCollapse from '../motion/MotionCollapse.vue'
import type { TaskActionItem } from '../../lib/types'
import { useI18n } from '../../composables/useI18n'
import { getPlugins, type PluginInfo } from '../../lib/api'
import { withToken } from '../../lib/api/core'

const props = withDefaults(
  defineProps<{
    account?: string
    chatId?: number
    chatName?: string
    threadId?: number
    multiTargetBlocked?: boolean
    actions: TaskActionItem[]
    /** 步骤编号展示：listen 为 04，定时为 03 */
    stepNum: string
    /** 是否允许选用自定义插件（默认为 true）。 */
    allowCustomPlugin?: boolean
    allowJoinChat?: boolean
    allowAiGroupReply?: boolean
    adaptiveScheduleEnabled?: boolean
    adaptiveSchedulePaddingSeconds?: number
    adaptiveSchedulePatterns?: string[]
  }>(),
  {
    allowCustomPlugin: true,
    allowJoinChat: true,
    allowAiGroupReply: true,
  },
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

const { t } = useI18n()
const dragInstructionsId = useId()

const availablePlugins = ref<PluginInfo[]>([])

// 动作插件在线调试状态
const isActionDebugModalOpen = ref(false)
const debugAction = ref<TaskActionItem | null>(null)

onMounted(async () => {
  try {
    availablePlugins.value = (await withToken((token) => getPlugins(token))) ?? []
  } catch {
    // 降级为空列表
  }
})

// 插件名 → PluginInfo 索引：避免列表渲染期 O(n×m) 线性查找
const pluginInfoByName = computed(() => {
  const map = new Map<string, PluginInfo>()
  for (const p of availablePlugins.value) map.set(p.name, p)
  return map
})

const getPluginInfo = (name?: string) => {
  if (!name) return null
  return pluginInfoByName.value.get(name) || null
}

const debugPluginInfo = computed(() => getPluginInfo(debugAction.value?.value))

const openDebugModalForAction = (action: TaskActionItem) => {
  debugAction.value = action
  isActionDebugModalOpen.value = true
}

const MESSAGE_SENDING_ACTIONS = new Set([
  'send_text', 'send_dice', 'vision_send', 'calc_send', 'poetry_reply', 'bot_cmd',
])

const hasPrecedingMessageAction = (idx: number) =>
  props.actions.slice(0, idx).some((item) => MESSAGE_SENDING_ACTIONS.has(item.type))

const accessibility = Accessibility.configure({
  announcements: {
    dragstart: ({ operation: { source } }: DragStartEvent) => {
      if (isSortable(source)) return t('taskForm.dragPickedUp', { pos: source.initialIndex + 1 })
    },
    dragover: ({ operation: { source, target } }: DragOverEvent) => {
      if (isSortable(source) && isSortable(target) && source.index !== target.index) {
        return t('taskForm.dragMoved', { from: source.initialIndex + 1, to: target.index + 1 })
      }
    },
    dragend: ({ operation: { source }, canceled }: DragEndEvent) => {
      if (!isSortable(source)) return
      return canceled
        ? t('taskForm.dragCanceled', { pos: source.initialIndex + 1 })
        : t('taskForm.dragDropped', { pos: source.index + 1 })
    },
  },
})

const dndPlugins: DragDropProviderProps['plugins'] = (defaults) =>
  defaults.map((plugin) => (plugin === Accessibility ? accessibility : plugin))

const onDndDragEnd = ({ canceled, operation: { source } }: DragEndEvent) => {
  if (canceled || !isSortable(source)) return
  const { initialIndex, index, id } = source
  if (initialIndex !== index && props.actions[initialIndex]?.id === id && props.actions[index]) {
    emit('reorder', initialIndex, index)
  }
}
</script>

<template>
  <div class="ui-form-section !bg-[var(--sp-bg-elevated)]">
    <div class="ui-form-step mb-4">
      <span class="ui-form-step-num">{{ stepNum }}</span>
      <h4 class="ui-form-step-title !text-[var(--sp-text)]">{{ t('taskForm.actionSequence') }}</h4>
    </div>

    <div class="space-y-2">
      <span :id="dragInstructionsId" hidden>{{ t('taskForm.dragInstructions') }}</span>
      <DragDropProvider :plugins="dndPlugins" @drag-end="onDndDragEnd">
        <TaskActionStepCard
          v-for="(action, idx) in actions"
          :key="action.id"
          :action="action"
          :account="account"
          :chat-id="chatId"
          :chat-name="chatName"
          :thread-id="threadId"
          :multi-target-blocked="multiTargetBlocked"
          :has-preceding-message-action="action.type === 'ai_group_reply' && hasPrecedingMessageAction(idx)"
          :index="idx"
          :drag-instructions-id="dragInstructionsId"
          :total="actions.length"
          :allow-custom-plugin="props.allowCustomPlugin"
          :allow-join-chat="props.allowJoinChat"
          :allow-ai-group-reply="props.allowAiGroupReply"
          :available-plugins="availablePlugins"
          :plugin-info="getPluginInfo(action.value)"
          @move="(i, delta) => emit('move', i, delta)"
          @remove="(i) => emit('remove', i)"
          @debug-plugin="openDebugModalForAction"
        />
      </DragDropProvider>

      <!-- 添加动作按钮 -->
      <button
        type="button"
        class="flex items-center gap-1.5 px-3 py-2.5 text-xs text-[var(--sp-text-muted)] hover:text-[var(--sp-info-text)] border border-dashed border-[var(--sp-border-strong)] hover:border-[var(--sp-info)]/60 hover:bg-[var(--sp-info-soft)] transition-colors w-full justify-center rounded-[var(--sp-radius)] cursor-pointer"
        @click="emit('add')"
      >
        <Plus class="w-3.5 h-3.5" /> {{ t('taskForm.addAction') }}
      </button>
    </div>

    <!-- 自适应动态冷却调度 (Adaptive Cooldown Rescheduling) -->
    <div class="mt-4 pt-3 border-t border-[var(--sp-border)] space-y-3">
      <div class="flex items-center justify-between">
        <div class="flex flex-col">
          <span class="text-xs font-semibold text-[var(--sp-text)]">
            {{ t('taskForm.adaptiveSchedule') }}
          </span>
          <span class="text-[11px] text-[var(--sp-text-muted)]">
            {{ t('taskForm.adaptiveScheduleDesc') }}
          </span>
        </div>
        <input
          type="checkbox"
          :checked="adaptiveScheduleEnabled"
          class="ui-checkbox h-4 w-4 cursor-pointer"
          @change="emit('update:adaptiveScheduleEnabled', ($event.target as HTMLInputElement).checked)"
        />
      </div>

      <MotionCollapse :open="Boolean(adaptiveScheduleEnabled)">
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-1">
          <div class="flex flex-col gap-1">
            <span class="text-[11px] font-medium text-[var(--sp-text-secondary)]">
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
            <span class="text-[11px] font-medium text-[var(--sp-text-secondary)]">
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
      </MotionCollapse>
    </div>
  </div>

  <!-- 动作内联插件调试弹窗 -->
  <TaskActionPluginDebugModal
    :is-open="isActionDebugModalOpen"
    :action="debugAction"
    :plugin-info="debugPluginInfo"
    @close="isActionDebugModalOpen = false"
  />
</template>
