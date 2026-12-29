<script lang="ts">
import type { SignTaskChat } from '../../lib/api'
import type { RawTaskAction, TaskActionItem } from '../../lib/types'
import type { TargetChatDraft } from './TaskFormTargetSection.vue'
import { parseActions as parseActionsUtil, parseStepsToActions } from '../../lib/task-form-utils'
import { parseJoinChatFlowGraph } from '../../lib/task-join-chat-flow'

export interface ListenerFormState {
  keywords: string
  matchMode: string
  pushChannel: string
  forwardChatId: string
  forwardThreadId: string
  barkUrl: string
  customUrl: string
  serverChanKey: string
  ignoreSelf: boolean
  timeWindowEnabled: boolean
  activeTimeStart: string
  activeTimeEnd: string
}

export interface AdaptiveFormState {
  enabled: boolean
  paddingSeconds: number
  patterns: string[]
}

export const createDefaultListenerState = (): ListenerFormState => ({
  keywords: '',
  matchMode: 'contains',
  pushChannel: 'continue',
  forwardChatId: '',
  forwardThreadId: '',
  barkUrl: '',
  customUrl: '',
  serverChanKey: '',
  ignoreSelf: true,
  timeWindowEnabled: false,
  activeTimeStart: '09:00',
  activeTimeEnd: '22:00',
})

export const createDefaultAdaptiveState = (): AdaptiveFormState => ({
  enabled: false,
  paddingSeconds: 30,
  patterns: [],
})

export const toListenerPayloadFields = (listener: ListenerFormState) => ({
  listenerKeywords: listener.keywords,
  listenerMatchMode: listener.matchMode,
  listenerPushChannel: listener.pushChannel,
  listenerForwardChatId: listener.forwardChatId,
  listenerForwardThreadId: listener.forwardThreadId,
  listenerBarkUrl: listener.barkUrl,
  listenerCustomUrl: listener.customUrl,
  listenerServerChanKey: listener.serverChanKey,
  listenerIgnoreSelf: listener.ignoreSelf,
  listenerTimeWindowEnabled: listener.timeWindowEnabled,
  listenerActiveTimeStart: listener.activeTimeStart,
  listenerActiveTimeEnd: listener.activeTimeEnd,
})

export const parseableRawActions = (raw: Pick<SignTaskChat, 'actions' | 'steps' | 'flow_graph'> | undefined): TaskActionItem[] | null => {
  if (!raw) return null
  if (raw.flow_graph) return parseJoinChatFlowGraph(raw.flow_graph)
  if (Array.isArray(raw.actions) && raw.actions.length > 0) {
    const la = (raw.actions as RawTaskAction[]).find((a) => a.action === 8)
    if (la) {
      return Array.isArray(la.continue_actions) && la.continue_actions.length > 0
        ? parseActionsUtil(la.continue_actions as RawTaskAction[])
        : []
    }
    return parseActionsUtil(raw.actions as RawTaskAction[])
  }
  return Array.isArray(raw.steps) ? parseStepsToActions(raw.steps) : null
}

/** 从首目标会话回填监听与动作状态，返回是否应启用流程编辑器 */
export const hydrateFlowFromPrimaryChat = (
  primary: SignTaskChat,
  listener: ListenerFormState,
  setActions: (items: TaskActionItem[]) => void,
): boolean => {
  if (primary.flow_graph) {
    const parsed = parseJoinChatFlowGraph(primary.flow_graph)
    if (parsed) setActions(parsed)
    return Boolean(parsed)
  }
  const applyRawActions = (raw: RawTaskAction[]) => {
    const parsed = parseActionsUtil(raw)
    if (parsed.length > 0) setActions(parsed)
  }
  const la = primary.actions?.find((a: RawTaskAction) => a.action === 8)
  if (la) {
    listener.keywords = Array.isArray(la.keywords) ? la.keywords.join('\n') : ''
    listener.matchMode = la.match_mode || 'contains'
    listener.pushChannel = la.push_channel || 'continue'
    listener.forwardChatId = la.forward_chat_id ? String(la.forward_chat_id) : ''
    listener.forwardThreadId = la.forward_message_thread_id ? String(la.forward_message_thread_id) : ''
    listener.barkUrl = la.bark_url || ''
    listener.customUrl = la.custom_url || ''
    listener.serverChanKey = la.server_chan_send_key || ''
    listener.ignoreSelf = la.ignore_self !== false
    const hasWindow = !!(la.active_time_start && la.active_time_end)
    listener.timeWindowEnabled = hasWindow
    if (hasWindow) {
      listener.activeTimeStart = String(la.active_time_start)
      listener.activeTimeEnd = String(la.active_time_end)
    }
    if (la.continue_actions) applyRawActions(la.continue_actions)
    return true
  }
  if (primary.steps) {
    const parsedSteps = parseStepsToActions(primary.steps)
    if (parsedSteps && parsedSteps.length > 0) {
      setActions(parsedSteps)
      return true
    }
    if (primary.actions) {
      applyRawActions(primary.actions)
      return true
    }
    return false
  }
  if (primary.actions) {
    applyRawActions(primary.actions)
    return true
  }
  return false
}

/** 无损合并编辑后的目标会话与局部流程草稿，保留未改动目标的扩展字段 */
export const mergeUpdatedTargetChats = (
  targetChats: TargetChatDraft[],
  originalTargets: Map<number, SignTaskChat>,
  initialTargets: Map<number, TargetChatDraft>,
  flowDrafts: Map<number, Partial<SignTaskChat>>,
  fallbackChats: SignTaskChat[],
): SignTaskChat[] =>
  targetChats.flatMap((draft) => {
    const raw = originalTargets.get(draft.id)
    const initial = initialTargets.get(draft.id)
    if (!raw || !initial) {
      // 新增目标：按 chat_id + thread 匹配序列化结果，避免空草稿导致索引错位或写入 null。
      const threadId = draft.messageThreadId ? Number(draft.messageThreadId) : undefined
      const base = fallbackChats.find(
        (chat) => chat.chat_id === draft.chatId && (chat.message_thread_id ?? undefined) === threadId,
      )
      if (!base) return []
      // 已保存自身流程草稿（含独立动作/确认）时优先使用该草稿而不是当前共享动作。
      const flow = flowDrafts.get(draft.id)
      if (!flow) return [base]
      const merged = { ...base }
      for (const key of ['actions', 'steps', 'flow_graph', 'initial_step_id'] as const) delete merged[key]
      Object.assign(merged, flow)
      return [merged]
    }
    const updated = { ...raw }
    if (draft.chatId !== initial.chatId) updated.chat_id = draft.chatId
    if (draft.resolvedTarget !== initial.resolvedTarget) {
      updated.resolved_target = draft.resolvedTarget
    }
    if (draft.chatName !== initial.chatName) updated.name = draft.chatName
    if (draft.messageThreadId !== initial.messageThreadId) {
      updated.message_thread_id = draft.messageThreadId ? Number(draft.messageThreadId) : undefined
    }
    if (draft.senderFilter !== initial.senderFilter) updated.sender_filter = draft.senderFilter.trim() || undefined
    if (draft.sourceAccount !== initial.sourceAccount) updated.source_account = draft.sourceAccount || undefined
    const flow = flowDrafts.get(draft.id)
    if (flow) {
      for (const key of ['actions', 'steps', 'flow_graph', 'initial_step_id'] as const) delete updated[key]
      Object.assign(updated, flow)
    }
    return [updated]
  })
</script>

<script setup lang="ts">
/**
 * 任务表单：执行流程区块（高阶流程无损保留提示 / 03 关键词监听 / 动作序列与自适应冷却）。
 */
import TaskFormListenSection from './TaskFormListenSection.vue'
import TaskFormActionsSection from './TaskFormActionsSection.vue'
import { useI18n } from '../../composables/useI18n'
import { nextActionId } from '../../lib/task-form-utils'

defineProps<{
  account?: string
  chatId?: number
  chatName?: string
  threadId?: number
  multiTargetBlocked?: boolean
  scheduleMode: 'scheduled' | 'listen'
  editingExisting: boolean
  canEditTargetFlow: boolean
  flowEditorEnabled: boolean
  preservedTargetLabel: string
  listener: ListenerFormState
  adaptive: AdaptiveFormState
}>()

const actions = defineModel<TaskActionItem[]>('actions', { required: true })

const emit = defineEmits<{
  (e: 'patch-listener', patch: Partial<ListenerFormState>): void
  (e: 'patch-adaptive', patch: Partial<AdaptiveFormState>): void
}>()

const { t } = useI18n()

const addAction = () => {
  actions.value = [...actions.value, { id: nextActionId(), type: 'send_text', value: '', aiPrompt: '' }]
}
const removeAction = (i: number) => {
  const next = [...actions.value]
  next.splice(i, 1)
  actions.value = next
}
const moveAction = (i: number, d: number) => {
  if (i + d < 0 || i + d >= actions.value.length) return
  const next = [...actions.value]
  const item = next[i]
  next[i] = next[i + d]
  next[i + d] = item
  actions.value = next
}
const reorderAction = (from: number, to: number) => {
  if (from < 0 || from >= actions.value.length || to < 0 || to >= actions.value.length) return
  const next = [...actions.value]
  const [item] = next.splice(from, 1)
  next.splice(to, 0, item)
  actions.value = next
}
</script>

<template>
  <div v-if="editingExisting && !canEditTargetFlow && !flowEditorEnabled" class="ui-alert-info" data-testid="preserved-flow-summary">
    <p>{{ t('taskForm.preservedFlowSummary', { target: preservedTargetLabel }) }}</p>
    <p>{{ t('taskForm.advancedFlowPreserved') }}</p>
  </div>

  <!-- 03 关键词监听（仅 listen） -->
  <TaskFormListenSection
    v-if="scheduleMode === 'listen' && (!editingExisting || flowEditorEnabled)"
    :keywords="listener.keywords"
    :match-mode="listener.matchMode"
    :push-channel="listener.pushChannel"
    :ignore-self="listener.ignoreSelf"
    :time-window-enabled="listener.timeWindowEnabled"
    :active-time-start="listener.activeTimeStart"
    :active-time-end="listener.activeTimeEnd"
    :forward-chat-id="listener.forwardChatId"
    :forward-thread-id="listener.forwardThreadId"
    :bark-url="listener.barkUrl"
    :server-chan-key="listener.serverChanKey"
    :custom-url="listener.customUrl"
    @update:keywords="emit('patch-listener', { keywords: $event })"
    @update:match-mode="emit('patch-listener', { matchMode: $event })"
    @update:push-channel="emit('patch-listener', { pushChannel: $event })"
    @update:ignore-self="emit('patch-listener', { ignoreSelf: $event })"
    @update:time-window-enabled="emit('patch-listener', { timeWindowEnabled: $event })"
    @update:active-time-start="emit('patch-listener', { activeTimeStart: $event })"
    @update:active-time-end="emit('patch-listener', { activeTimeEnd: $event })"
    @update:forward-chat-id="emit('patch-listener', { forwardChatId: $event })"
    @update:forward-thread-id="emit('patch-listener', { forwardThreadId: $event })"
    @update:bark-url="emit('patch-listener', { barkUrl: $event })"
    @update:server-chan-key="emit('patch-listener', { serverChanKey: $event })"
    @update:custom-url="emit('patch-listener', { customUrl: $event })"
  />

  <!-- 动作序列 -->
  <TaskFormActionsSection
    v-if="(!editingExisting || flowEditorEnabled) && (scheduleMode === 'scheduled' || listener.pushChannel === 'continue')"
    :actions="actions"
    :account="account"
    :chat-id="chatId"
    :chat-name="chatName"
    :thread-id="threadId"
    :multi-target-blocked="multiTargetBlocked"
    :step-num="scheduleMode === 'listen' ? '04' : '03'"
    :allow-custom-plugin="true"
    :allow-join-chat="scheduleMode !== 'listen'"
    :allow-ai-group-reply="scheduleMode !== 'listen'"
    :adaptive-schedule-enabled="adaptive.enabled"
    :adaptive-schedule-padding-seconds="adaptive.paddingSeconds"
    :adaptive-schedule-patterns="adaptive.patterns"
    @update:adaptive-schedule-enabled="emit('patch-adaptive', { enabled: $event })"
    @update:adaptive-schedule-padding-seconds="emit('patch-adaptive', { paddingSeconds: $event })"
    @update:adaptive-schedule-patterns="emit('patch-adaptive', { patterns: $event })"
    @add="addAction"
    @remove="removeAction"
    @move="moveAction"
    @reorder="reorderAction"
  />
</template>
