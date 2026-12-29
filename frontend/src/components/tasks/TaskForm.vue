<script setup lang="ts">
import { provide, ref, reactive, shallowReactive, watch, onMounted, onUnmounted, computed } from 'vue'
import { listAccounts, getAccountChats, searchAccountChats } from '../../lib/api'
import { groupReplyConfigKey, groupReplyConsent, useGroupReplyConfig } from '../../composables/useGroupReplyConfig'
import { getAuthToken } from '../../lib/api/core'
import { useLatestResponseGuard } from '../../lib/latest-response'
import type { SignTask, AccountInfo, ChatInfo, CreateSignTaskRequest, UpdateSignTaskRequest, SignTaskChat } from '../../lib/api'
import TaskFormBasicSection from './TaskFormBasicSection.vue'
import TaskDebugPanel from './TaskDebugPanel.vue'
import TaskFormAdvancedSection, { shouldAutoExpandAdvanced } from './TaskFormAdvancedSection.vue'
import TaskFormTargetSection, { type TargetChatDraft } from './TaskFormTargetSection.vue'
import TaskFormFlowSection, {
  createDefaultListenerState,
  createDefaultAdaptiveState,
  toListenerPayloadFields,
  parseableRawActions,
  hydrateFlowFromPrimaryChat,
  mergeUpdatedTargetChats,
} from './TaskFormFlowSection.vue'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import type { ResolvedTaskTarget } from '../../lib/api'
import type { TaskActionItem } from '../../lib/types'
import { getErrorCode, getLocalizedErrorMessage } from '../../lib/types'
import { notifyApiError } from '../../lib/notify'
import { JOIN_CHAT_DAILY_LIMIT, JOIN_CHAT_MAX_INTERVAL_SECONDS, collectGroupReplyActions, joinChatValidation, nextActionId } from '../../lib/task-form-utils'
import { buildTaskFormPayload, buildTaskMetadataPatch, buildTargetFlowPatch, taskTargetKey } from '../../lib/task-form-payload'
import { activeJoinReply, joinReplyValidation } from '../../lib/task-join-chat-flow'
import { buildScheduleCron, parseTaskSchedule } from '../../lib/task-schedule'
import { devLog } from '../../lib/devLog'
import { isLinearDebugTarget } from '../../lib/task-debug-actions'

const { t } = useI18n()
const toast = useToast()

const props = defineProps<{
  initialTask?: SignTask
  /** 新建时预填关联账号（来自账号卡片深链） */
  preferAccount?: string | null
  /** 锁定任务名（仅真实「编辑已有任务」）；模板新建名称可改且需校验 */
  lockTaskName?: boolean
}>()
const emit = defineEmits<{
  'dirty-change': [dirty: boolean]
  'debug-task-created': []
  'debug-saving': [busy: boolean]
}>()

const targetSectionRef = ref<InstanceType<typeof TaskFormTargetSection> | null>(null)
const basicSectionRef = ref<InstanceType<typeof TaskFormBasicSection> | null>(null)
const accounts = ref<AccountInfo[]>([])
const selectedAccounts = ref<string[]>([])
const allAccountsMode = ref(false)
const accountOptions = computed(() => accounts.value.map((a) => ({ label: a.name, value: a.name })))
const scheduleMode = ref<'scheduled' | 'listen'>('scheduled')
const schedule = ref(parseTaskSchedule('08:00-19:00'))
const taskName = ref('')
const taskTags = ref<string[]>([])
const tagsInput = ref('')
const retryCount = ref(3)
const nextTaskOnSuccess = ref('')
const nextTaskDelaySeconds = ref<number | undefined>(2)
const showAdvanced = ref(false)
/** 新建多目标：shared=一任务多会话；split=按会话拆成独立任务 */
const createMode = ref<'shared' | 'split'>('shared')

const chatState = reactive({
  available: [] as ChatInfo[],
  search: '',
  searchResults: [] as ChatInfo[],
  searchLoading: false,
  refreshing: false,
  error: '',
  bulkSelectedIds: [] as number[],
})

const listener = reactive(createDefaultListenerState())
const adaptive = reactive(createDefaultAdaptiveState())
const actions = ref<TaskActionItem[]>([{ id: nextActionId(), type: 'send_text', value: '', aiPrompt: '' }])

let _chatDraftId = 0
const nextChatDraftId = () => ++_chatDraftId
const createEmptyDraft = (sourceAccount = ''): TargetChatDraft => ({
  id: nextChatDraftId(), chatId: 0, chatName: '', messageThreadId: '', senderFilter: '', sourceAccount,
})

const targetChats = ref<TargetChatDraft[]>([createEmptyDraft()])
const activeChatIndex = ref(0)
const activeChat = computed(() => targetChats.value[activeChatIndex.value] || targetChats.value[0])
const editingExisting = computed(() => Boolean(props.initialTask && props.lockTaskName))
const isEditing = computed(() => !!props.lockTaskName)
const draftReady = ref(false)
let initialDraft: CreateSignTaskRequest | undefined
const originalTargets = new Map<number, SignTaskChat>()
const initialTargets = new Map<number, TargetChatDraft>()
const flowDrafts = shallowReactive(new Map<number, Partial<SignTaskChat>>())
const flowEditorDrafts = new Map<number, { actions: TaskActionItem[]; listener: typeof listener }>()
const originalFlowSnapshots = new Map<number, string>()
const flowEditorEnabled = ref(false)
const activeRawTarget = computed(() => activeChat.value && originalTargets.get(activeChat.value.id))

const canEditTargetFlow = computed(() => {
  const raw = activeRawTarget.value
  return Boolean(raw && parseableRawActions(raw))
})
const flowEditorSnapshot = () => JSON.stringify({
  scheduleMode: scheduleMode.value,
  actions: actions.value.map(({ joinReply, ...action }) => {
    if (action.type === 'join_chat' && joinReply?.enabled) return { ...action, value: '', joinReply }
    return action
  }),
  listener,
})

/** 深拷贝并清除 AI 群聊回复的确认字段，用于新目标会话避免沿用旧群的确认。 */
const cloneConfirmableActions = (seed: TaskActionItem[]): TaskActionItem[] =>
  (JSON.parse(JSON.stringify(seed)) as TaskActionItem[]).map((action) => {
    action.id = nextActionId()
    if (action.type === 'ai_group_reply') {
      action.confirmedProvider = undefined
      action.confirmedModel = undefined
      action.confirmedEndpointFingerprint = undefined
      action.confirmedChatId = undefined
    }
    return action
  })

const loadTargetFlow = (draftId: number, raw: SignTaskChat) => {
  // 回填表单触发同步监听，临时关闭写入以避免产生未经编辑的流程草稿。
  flowEditorEnabled.value = false
  const draft = flowEditorDrafts.get(draftId)
  if (draft) {
    actions.value = draft.actions
    Object.assign(listener, draft.listener)
    flowEditorEnabled.value = true
    return
  }

  Object.assign(listener, createDefaultListenerState())
  actions.value = [{ id: nextActionId(), type: 'send_text', value: '', aiPrompt: '' }]
  flowEditorEnabled.value = hydrateFlowFromPrimaryChat(raw, listener, (items) => { actions.value = items })
  originalFlowSnapshots.set(draftId, flowEditorSnapshot())
}

watch(() => activeChat.value?.id, (draftId, previousId) => {
  if (!draftReady.value || !editingExisting.value) return
  if (previousId !== undefined && flowEditorEnabled.value) {
    flowEditorDrafts.set(previousId, { actions: actions.value, listener: { ...listener } })
  }
  const raw = activeRawTarget.value
  if (draftId !== undefined && raw && canEditTargetFlow.value) {
    loadTargetFlow(draftId, raw)
  } else if (draftId !== undefined && !raw) {
    // 编辑已有任务时新增的目标会话：没有原始流程，允许在新目标上编辑并确认动作。
    const existing = flowEditorDrafts.get(draftId)
    flowEditorEnabled.value = true
    Object.assign(listener, existing?.listener ?? createDefaultListenerState())
    const shared = scheduleMode.value === 'scheduled' || listener.pushChannel === 'continue'
      ? actions.value : []
    actions.value = existing?.actions ?? cloneConfirmableActions(shared)
  } else {
    flowEditorEnabled.value = false
  }
}, { flush: 'sync' })

type DebugSeed = InstanceType<typeof TaskDebugPanel>['$props']
const debugSeed = ref<Pick<DebugSeed, 'accounts' | 'initialAccount' | 'initialTarget' | 'initialActions' | 'schedule'>>()
const debugAllowed = computed(() => scheduleMode.value === 'scheduled'
  && (!editingExisting.value || flowEditorEnabled.value)
  && !activeChat.value?.messageThreadId
  && !activeChat.value?.senderFilter
  && !actions.value.some(action => action.type === 'ai_group_reply')
  && isLinearDebugTarget(activeRawTarget.value))
const debugTarget = computed(() => {
  const draft = activeChat.value
  if (!draft?.chatId || !selectedAccounts.value.includes(draft.sourceAccount) || targetSectionRef.value?.hasPendingTarget) return
  const confirmedAccount = draft.resolvedSourceAccount ?? initialTargets.get(draft.id)?.sourceAccount
  if (confirmedAccount !== undefined && confirmedAccount !== draft.sourceAccount) return
  return { id: draft.chatId, name: draft.chatName, resolved: draft.resolvedTarget }
})

const selectedChatId = computed({
  get: () => activeChat.value?.chatId ?? 0,
  set: (v: number) => {
    if (!activeChat.value || activeChat.value.chatId === v) return
    activeChat.value.chatId = v
    delete activeChat.value.resolvedTarget
    activeChat.value.resolvedSourceAccount = selectedAccount.value
  },
})
const selectedChatName = computed({
  get: () => activeChat.value?.chatName ?? '',
  set: (v: string) => { if (activeChat.value) activeChat.value.chatName = v },
})
const messageThreadId = computed({
  get: () => activeChat.value?.messageThreadId ?? '',
  set: (v: string) => { if (activeChat.value) activeChat.value.messageThreadId = v },
})
const senderFilter = computed({
  get: () => activeChat.value?.senderFilter ?? '',
  set: (v: string) => { if (activeChat.value) activeChat.value.senderFilter = v },
})
const selectedAccount = computed({
  get: () => activeChat.value?.sourceAccount || selectedAccounts.value[0] || '',
  set: (v: string) => { if (activeChat.value) activeChat.value.sourceAccount = v },
})

const openDebug = () => {
  if (!debugAllowed.value) return
  const list = [...selectedAccounts.value]
  debugSeed.value = {
    accounts: list,
    initialAccount: list.includes(selectedAccount.value) ? selectedAccount.value : list[0],
    initialTarget: debugTarget.value,
    initialActions: JSON.parse(JSON.stringify(actions.value)),
    schedule: { ...schedule.value, days: [...schedule.value.days] },
  }
}

const hydrateFromTask = (task: SignTask) => {
  createMode.value = 'shared'
  taskName.value = task.name || ''
  taskTags.value = Array.isArray(task.tags) ? [...task.tags] : []
  retryCount.value = task.retry_count ?? 3
  adaptive.enabled = Boolean(task.adaptive_schedule_enabled)
  adaptive.paddingSeconds = task.adaptive_schedule_padding_seconds ?? 30
  adaptive.patterns = Array.isArray(task.adaptive_schedule_patterns) ? [...task.adaptive_schedule_patterns] : []
  nextTaskOnSuccess.value = task.next_task_on_success || ''
  nextTaskDelaySeconds.value = task.next_task_delay_seconds ?? 2
  showAdvanced.value = shouldAutoExpandAdvanced(task)
  scheduleMode.value = task.execution_mode === 'listen' ? 'listen' : 'scheduled'
  schedule.value = parseTaskSchedule(task.execution_mode === 'range'
    ? `${task.range_start}-${task.range_end}`
    : (task.sign_at || '08:00-19:00'))

  const taskAccs = task.account_names?.length ? task.account_names : [task.account_name]
  if (taskAccs.includes('*')) {
    allAccountsMode.value = true
    selectedAccounts.value = accounts.value.map((a) => a.name)
  } else {
    allAccountsMode.value = false
    selectedAccounts.value = taskAccs.filter((a: string) => accounts.value.some((acc) => acc.name === a))
  }

  if (task.chats?.length > 0) {
    targetChats.value = task.chats.map((chat) => ({
      id: nextChatDraftId(),
      chatId: Number(chat.chat_id) || 0,
      chatName: chat.name || '',
      resolvedTarget: chat.resolved_target,
      messageThreadId: chat.message_thread_id ? String(chat.message_thread_id) : '',
      senderFilter: chat.sender_filter || '',
      sourceAccount: chat.source_account || selectedAccounts.value[0] || accounts.value[0]?.name || '',
    }))
    targetChats.value.forEach((draft, idx) => {
      originalTargets.set(draft.id, JSON.parse(JSON.stringify(task.chats[idx])))
      initialTargets.set(draft.id, { ...draft })
    })
    activeChatIndex.value = 0
    loadTargetFlow(targetChats.value[0].id, task.chats[0])
  } else if (selectedAccounts.value[0] || accounts.value[0]?.name) {
    targetChats.value[0].sourceAccount = selectedAccounts.value[0] || accounts.value[0]?.name || ''
  }
}

const loadAccounts = async () => {
  try {
    const res = await listAccounts(getAuthToken())
    accounts.value = res.accounts || []
    if (props.initialTask) {
      hydrateFromTask(props.initialTask)
    } else {
      const prefer = (props.preferAccount || '').trim()
      if (prefer && accounts.value.some((a) => a.name === prefer)) {
        allAccountsMode.value = false
        selectedAccounts.value = [prefer]
        targetChats.value[0].sourceAccount = prefer
      } else if (accounts.value.length > 0) {
        allAccountsMode.value = true
        selectedAccounts.value = accounts.value.map((a) => a.name)
        targetChats.value[0].sourceAccount = selectedAccounts.value[0] || ''
      }
    }
    initialDraft = JSON.parse(JSON.stringify(buildPayload()))
    draftReady.value = true
    baselineSnapshot.value = currentSnapshot.value
    if (selectedAccount.value) loadChats(selectedAccount.value)
  } catch (e: unknown) {
    baselineSnapshot.value = currentSnapshot.value
    devLog.error(getLocalizedErrorMessage(e, t))
    notifyApiError(e, 'taskForm.loadAccountsFailed')
  }
}

let loadChatsAbort: AbortController | null = null
let availableChatsAccount = ''
const loadChats = async (account: string, forceRefresh = false) => {
  if (loadChatsAbort) { loadChatsAbort.abort(); loadChatsAbort = null }
  const controller = new AbortController()
  loadChatsAbort = controller
  chatState.refreshing = true
  chatState.error = ''
  try {
    const result = await getAccountChats(getAuthToken(), account, forceRefresh, controller.signal)
    if (controller.signal.aborted || selectedAccount.value !== account) return
    chatState.available = result || []
    availableChatsAccount = account
  } catch (e: unknown) {
    if (controller.signal.aborted || selectedAccount.value !== account) return
    availableChatsAccount = ''
    chatState.error = getErrorCode(e) === 'ACCOUNT_SESSION_INVALID'
      ? t('taskForm.sessionInvalid')
      : t('taskForm.loadFailed')
    chatState.available = []
    if (forceRefresh) notifyApiError(e, 'taskForm.loadChatsFailed')
  } finally {
    if (loadChatsAbort === controller) { loadChatsAbort = null; chatState.refreshing = false }
  }
}
const refreshChats = async () => {
  if (!selectedAccount.value || chatState.refreshing) return
  await loadChats(selectedAccount.value, true)
}

watch(selectedAccounts, (accounts) => {
  for (const draft of targetChats.value) {
    if (accounts.includes(draft.sourceAccount)) continue
    if (draft.chatId) draft.resolvedSourceAccount ??= draft.sourceAccount
    draft.sourceAccount = accounts[0] || ''
  }
  if (!accounts.length) chatState.available = []
})
let searchTimer: ReturnType<typeof setTimeout> | undefined
const chatSearchGuard = useLatestResponseGuard()
const cancelChatSearch = () => {
  clearTimeout(searchTimer)
  searchTimer = undefined
  chatSearchGuard.invalidate()
  chatState.searchLoading = false
}

watch(selectedAccount, async (account) => {
  cancelChatSearch()
  chatState.search = ''
  chatState.searchResults = []
  chatState.bulkSelectedIds = []
  chatState.available = []
  availableChatsAccount = ''
  if (!account) {
    loadChatsAbort?.abort()
    chatState.refreshing = false
    return
  }
  await loadChats(account, false)
  if (chatState.available.length === 0 && account === selectedAccount.value) {
    await loadChats(account, true)
  }
})

watch(() => chatState.search, (value) => {
  cancelChatSearch()
  const query = value.trim()
  const account = selectedAccount.value
  if (!query || !account) {
    chatState.searchResults = []
    return
  }
  const seq = chatSearchGuard.next()
  const isCurrent = () => chatSearchGuard.isCurrent(seq) && selectedAccount.value === account
  searchTimer = setTimeout(async () => {
    if (!isCurrent()) return
    chatState.searchLoading = true
    try {
      const r = await searchAccountChats(getAuthToken(), account, query)
      if (isCurrent()) chatState.searchResults = r.items || []
    } catch (e: unknown) {
      if (isCurrent()) devLog.error('chat search failed', e)
    } finally {
      if (isCurrent()) chatState.searchLoading = false
    }
  }, 300)
})
onUnmounted(() => {
  cancelChatSearch()
  loadChatsAbort?.abort()
})

const selectChat = (c: ChatInfo) => {
  selectedChatId.value = c.id
  selectedChatName.value = c.title || c.username || String(c.id)
  chatState.search = ''
  chatState.searchResults = []
}
const confirmDirectTarget = (target: ResolvedTaskTarget) => {
  const draft = activeChat.value
  if (!draft || !selectedAccounts.value.includes(selectedAccount.value)) return
  if (target.id !== selectedChatId.value) messageThreadId.value = ''
  selectChat(target)
  draft.resolvedTarget = { username: target.username }
  draft.resolvedSourceAccount = selectedAccount.value
  draft.sourceAccount = selectedAccount.value
}
const firstTextAction = computed(() => actions.value.find(action => action.type === 'send_text'))
const startActionMode = computed(() => {
  if (editingExisting.value && !flowEditorEnabled.value) return
  if (scheduleMode.value === 'listen' && listener.pushChannel !== 'continue') return
  if (!firstTextAction.value) return 'add'
  return firstTextAction.value.value ? 'replace' : 'fill'
})
const applyStartCommand = (command: string) => {
  if (!startActionMode.value) return
  if (firstTextAction.value) firstTextAction.value.value = command
  else actions.value.push({ id: nextActionId(), type: 'send_text', value: command, aiPrompt: '' })
}
const addTargetChat = () => {
  targetChats.value.push(createEmptyDraft(selectedAccounts.value[0] || ''))
  activeChatIndex.value = targetChats.value.length - 1
}
const removeTargetChat = (idx: number) => {
  if (targetChats.value.length <= 1) return
  targetChats.value.splice(idx, 1)
  if (activeChatIndex.value >= targetChats.value.length) activeChatIndex.value = targetChats.value.length - 1
}
const toggleBulkChat = (chatId: number) => {
  const set = new Set(chatState.bulkSelectedIds)
  if (set.has(chatId)) set.delete(chatId); else set.add(chatId)
  chatState.bulkSelectedIds = Array.from(set)
}
const applyBulkPickedChats = () => {
  if (!chatState.bulkSelectedIds.length) { toast.error(t('taskForm.noChatSelected')); return }
  const existing = new Set(targetChats.value.map((c) => c.chatId).filter(Boolean))
  const source = selectedAccount.value
  if (!source || availableChatsAccount !== source || !selectedAccounts.value.includes(source)) return
  let added = 0
  for (const id of chatState.bulkSelectedIds) {
    if (existing.has(id)) continue
    const chat = chatState.available.find((c) => c.id === id)
    if (!chat) continue
    const draft: TargetChatDraft = {
      id: nextChatDraftId(), chatId: id, chatName: chat.title || chat.username || String(id),
      messageThreadId: '', senderFilter: '', sourceAccount: source, resolvedSourceAccount: source,
    }
    if (targetChats.value.length === 1 && !targetChats.value[0].chatId) targetChats.value[0] = draft
    else targetChats.value.push(draft)
    existing.add(id)
    added += 1
  }
  chatState.bulkSelectedIds = []
  if (added > 0) activeChatIndex.value = targetChats.value.length - 1
}

const buildPayload = () => {
  basicSectionRef.value?.syncTagsFromInput()
  return buildTaskFormPayload({
    taskName: taskName.value,
    selectedAccounts: selectedAccounts.value,
    allAccountsMode: allAccountsMode.value,
    scheduleMode: scheduleMode.value,
    timeRange: buildScheduleCron(schedule.value) ?? '',
    retryCount: retryCount.value,
    targetChats: targetChats.value,
    fallbackChatId: selectedChatId.value || 0,
    fallbackChatName: selectedChatName.value || '',
    fallbackThreadId: messageThreadId.value || '',
    fallbackSenderFilter: senderFilter.value || '',
    fallbackSourceAccount: selectedAccount.value || '',
    actions: actions.value,
    ...toListenerPayloadFields(listener),
    tags: taskTags.value,
    adaptiveScheduleEnabled: adaptive.enabled,
    adaptiveSchedulePaddingSeconds: adaptive.paddingSeconds,
    adaptiveSchedulePatterns: adaptive.patterns,
    nextTaskOnSuccess: nextTaskOnSuccess.value,
    nextTaskDelaySeconds: nextTaskDelaySeconds.value,
  })
}

const saveActiveFlowDraft = () => {
  if (!flowEditorEnabled.value || !activeChat.value) return
  if (editingExisting.value && flowEditorSnapshot() === originalFlowSnapshots.get(activeChat.value.id)) {
    flowDrafts.delete(activeChat.value.id)
    return
  }
  const chat = buildPayload().chats[0]
  if (chat) {
    flowDrafts.set(activeChat.value.id, {
      ...(chat.actions ? { actions: chat.actions } : {}),
      ...(chat.steps ? { steps: chat.steps } : {}),
      ...(chat.flow_graph ? { flow_graph: chat.flow_graph } : {}),
    })
  }
}
watch(actions, saveActiveFlowDraft, { deep: true, flush: 'sync' })
watch([scheduleMode, listener], saveActiveFlowDraft, { deep: true, flush: 'sync' })

const buildMetadataPatch = (): UpdateSignTaskRequest => {
  if (!props.initialTask || !initialDraft || !draftReady.value) throw new Error('Task draft is still loading')
  return buildTaskMetadataPatch(props.initialTask, buildPayload(), initialDraft)
}
const buildFlowPatch = (targetKey: string): UpdateSignTaskRequest | null => {
  if (!props.initialTask) return null
  const entry = [...originalTargets.entries()].find(([, chat]) => taskTargetKey(chat) === targetKey)
  const flow = entry && flowDrafts.get(entry[0])
  return flow ? buildTargetFlowPatch(props.initialTask, targetKey, flow) : null
}
const buildUpdatePatch = (): UpdateSignTaskRequest => {
  const patch = buildMetadataPatch()
  const chats = mergeUpdatedTargetChats(targetChats.value, originalTargets, initialTargets, flowDrafts, buildPayload().chats)
  if (JSON.stringify(chats) !== JSON.stringify(props.initialTask!.chats)) {
    patch.chats = chats
    patch.field_mask!.push('chats')
  }
  return patch
}
const groupReplyConfig = useGroupReplyConfig()
provide(groupReplyConfigKey, groupReplyConfig)
const groupReplyMultiTargetBlocked = computed(
  () => !editingExisting.value && targetChats.value.filter(({ chatId }) => Number.isFinite(chatId) && chatId !== 0).length > 1,
)

const validationSection = ref('task-section-basic')
const validateForSubmit = (): boolean => {
  validationSection.value = 'task-section-basic'
  if (!draftReady.value || (basicSectionRef.value && !basicSectionRef.value.validate())) return false

  const unconfirmed = targetChats.value.findIndex(draft => {
    if (!draft.sourceAccount || !selectedAccounts.value.includes(draft.sourceAccount)) return true
    const resolvedSource = draft.resolvedSourceAccount ?? initialTargets.get(draft.id)?.sourceAccount
    return resolvedSource !== undefined && resolvedSource !== draft.sourceAccount
  })
  if (unconfirmed >= 0 || targetSectionRef.value?.hasPendingTarget) {
    if (unconfirmed >= 0) activeChatIndex.value = unconfirmed
    validationSection.value = 'task-section-target'
    toast.error(t('taskForm.directTargetUnconfirmed'))
    return false
  }

  const currentActions = scheduleMode.value === 'scheduled' || listener.pushChannel === 'continue'
    ? actions.value : []
  const validTargets = targetChats.value.filter(({ chatId }) => Number.isFinite(chatId) && chatId !== 0)
  if (!editingExisting.value && validTargets.length > 1 && currentActions.some(action => action.type === 'ai_group_reply')) {
    validationSection.value = 'task-section-target'
    toast.error(t('taskForm.groupSingleTarget'))
    return false
  }
  // 校验其他会话及未保存的编辑草稿，包括切换到监听后被折叠的动作。
  const checkedTargets = editingExisting.value
    ? targetChats.value.map(({ id, chatId, messageThreadId }) => {
        const chat = originalTargets.get(id)
        const edited = id === activeChat.value?.id && flowEditorEnabled.value
        const draft = flowEditorDrafts.get(id)
        const editable = edited
          ? actions.value
          : (draft?.actions
            ?? (chat ? parseableRawActions(chat) : null)
            ?? (chat ? [] : cloneConfirmableActions(currentActions)))
        // 仅对无法被线性编辑器表示、且未在编辑器中改过的 flow_graph 补充校验其 AI 群聊回复节点。
        const flowReply = chat?.flow_graph && !edited && !draft ? collectGroupReplyActions(chat) : []
        return {
          actions: [...editable, ...flowReply],
          chatId,
          thread: messageThreadId ? Number(messageThreadId) : undefined,
          engine: chat?.execution_engine,
        }
      })
    : [{
        actions: currentActions,
        chatId: validTargets[0]?.chatId,
        thread: validTargets[0]?.messageThreadId ? Number(validTargets[0].messageThreadId) : undefined,
        engine: undefined,
      }]
  const isClassic = (engine?: string | null) => engine?.trim().toLowerCase() === 'v3'
  for (const { actions: checkedActions, engine, chatId, thread } of checkedTargets) {
    for (const action of checkedActions) {
      if (action.type === 'ai_group_reply') {
        const days = action.remindAfterDays
        if (scheduleMode.value === 'listen') {
          validationSection.value = 'task-section-flow'
          toast.error(t('taskForm.groupListenerUnavailable'))
          return false
        }
        if (thread != null && thread !== 0) {
          validationSection.value = 'task-section-target'
          toast.error(t('taskForm.groupTopicUnavailable'))
          return false
        }
        const expected = groupReplyConsent(groupReplyConfig.config.value, chatId)
        if (!expected || action.confirmedChatId !== expected.confirmedChatId ||
            action.confirmedProvider !== expected.confirmedProvider || action.confirmedModel !== expected.confirmedModel ||
            action.confirmedEndpointFingerprint !== expected.confirmedEndpointFingerprint ||
            (action.replyRequirement?.length ?? 0) > 500 ||
            (days != null && (!Number.isInteger(days) || days < 1 || days > 365))) {
          validationSection.value = 'task-section-flow'
          toast.error(t('taskForm.groupInvalid'))
          return false
        }
      }
      if (action.type !== 'join_chat') continue
      const errors = joinChatValidation(action)
      const reply = activeJoinReply(action)
      const replyErrors = reply && joinReplyValidation(reply)
      let message = ''
      if (scheduleMode.value === 'listen') message = t('taskForm.joinChatListenerUnavailable')
      else if (reply && (isClassic(engine) || isClassic(props.initialTask?.execution_engine))) message = t('taskForm.joinChatClassicUnavailable')
      else if (replyErrors?.command) message = t('taskForm.joinChatCommandRequired')
      else if (replyErrors?.senderId) message = t('taskForm.joinChatSenderInvalid')
      else if (!reply && errors.target) message = t('taskForm.joinChatTargetInvalid')
      else if (errors.dailyLimit) message = t('taskForm.joinChatDailyLimitInvalid', { max: JOIN_CHAT_DAILY_LIMIT })
      else if (errors.interval) message = t('taskForm.joinChatMinIntervalInvalid', { max: JOIN_CHAT_MAX_INTERVAL_SECONDS })
      if (message) {
        validationSection.value = 'task-section-flow'
        toast.error(message)
        return false
      }
    }
  }
  return true
}

const baselineSnapshot = ref<string | null>(null)
const currentSnapshot = computed(() => JSON.stringify({
  taskName: taskName.value, selectedAccounts: selectedAccounts.value, allAccountsMode: allAccountsMode.value,
  scheduleMode: scheduleMode.value, schedule: schedule.value, retryCount: retryCount.value,
  createMode: createMode.value, taskTags: taskTags.value, tagsInput: tagsInput.value,
  targetChats: targetChats.value.map(({ chatId, chatName, messageThreadId, senderFilter, sourceAccount, resolvedTarget }) => (
    { chatId, chatName, messageThreadId, senderFilter, sourceAccount, resolvedTarget }
  )),
  flow: editingExisting.value ? [...flowDrafts] : { actions: actions.value, listener: { ...listener } },
  adaptive: { ...adaptive },
  nextTaskOnSuccess: nextTaskOnSuccess.value, nextTaskDelaySeconds: nextTaskDelaySeconds.value,
}))
const isDirty = computed(() => baselineSnapshot.value !== null && (currentSnapshot.value !== baselineSnapshot.value || targetSectionRef.value?.hasPendingTarget === true))
const markClean = () => { baselineSnapshot.value = currentSnapshot.value }
watch(isDirty, (val) => { emit('dirty-change', val) }, { immediate: true })

defineExpose({ buildPayload, buildMetadataPatch, buildFlowPatch, buildUpdatePatch, createMode, validateForSubmit, validationSection, isDirty, markClean })
onMounted(() => { loadAccounts() })
</script>

<template>
  <div class="space-y-6 text-left">
    <!-- 01 基础信息 + 高级选项 -->
    <section id="task-section-basic">
      <TaskFormBasicSection
        ref="basicSectionRef"
        v-model:task-name="taskName"
        v-model:selected-accounts="selectedAccounts"
        v-model:all-accounts-mode="allAccountsMode"
        v-model:schedule-mode="scheduleMode"
        v-model:schedule="schedule"
        v-model:task-tags="taskTags"
        v-model:tags-input="tagsInput"
        :account-options="accountOptions"
        :lock-task-name="props.lockTaskName"
      >
        <TaskFormAdvancedSection
          v-model:show-advanced="showAdvanced"
          v-model:retry-count="retryCount"
          v-model:next-task-on-success="nextTaskOnSuccess"
          v-model:next-task-delay-seconds="nextTaskDelaySeconds"
        />
      </TaskFormBasicSection>
    </section>

    <!-- 02 目标会话 -->
    <section id="task-section-target">
      <TaskFormTargetSection
        ref="targetSectionRef"
        v-model:active-chat-index="activeChatIndex"
        v-model:create-mode="createMode"
        v-model:selected-account="selectedAccount"
        v-model:selected-chat-id="selectedChatId"
        v-model:selected-chat-name="selectedChatName"
        v-model:message-thread-id="messageThreadId"
        v-model:sender-filter="senderFilter"
        v-model:chat-search="chatState.search"
        :is-editing="isEditing"
        :target-chats="targetChats"
        :selected-accounts="selectedAccounts"
        :show-advanced="showAdvanced"
        :available-chats="chatState.available"
        :chat-search-results="chatState.searchResults"
        :chat-search-loading="chatState.searchLoading"
        :chat-list-refreshing="chatState.refreshing"
        :chat-list-error="chatState.error"
        :bulk-selected-chat-ids="chatState.bulkSelectedIds"
        :start-action-mode="startActionMode"
        @confirm-target="confirmDirectTarget"
        @apply-start-command="applyStartCommand"
        @add-target="addTargetChat"
        @remove-target="removeTargetChat"
        @refresh-chats="refreshChats"
        @select-chat="selectChat"
        @toggle-bulk-chat="toggleBulkChat"
        @apply-bulk-picked="applyBulkPickedChats"
      />
    </section>

    <!-- 03 执行流程（高阶流程提示 / 关键词监听 / 动作序列） -->
    <section id="task-section-flow">
      <TaskFormFlowSection
        v-model:actions="actions"
        :account="selectedAccount"
        :chat-id="activeChat?.chatId"
        :chat-name="activeChat?.chatName"
        :thread-id="activeChat?.messageThreadId ? Number(activeChat.messageThreadId) : undefined"
        :multi-target-blocked="groupReplyMultiTargetBlocked"
        :schedule-mode="scheduleMode"
        :editing-existing="editingExisting"
        :can-edit-target-flow="canEditTargetFlow"
        :flow-editor-enabled="flowEditorEnabled"
        :preserved-target-label="String(activeRawTarget?.name || activeRawTarget?.chat_id || '')"
        :listener="listener"
        :adaptive="adaptive"
        @patch-listener="Object.assign(listener, $event)"
        @patch-adaptive="Object.assign(adaptive, $event)"
      />
      <div v-if="!debugSeed && draftReady && selectedAccounts.length" class="mt-3 flex flex-wrap items-center gap-2">
        <button type="button" class="ui-btn-secondary" :disabled="!debugAllowed" @click="openDebug">
          {{ t('taskDebug.title') }}
        </button>
        <p v-if="!debugAllowed" class="text-xs text-[var(--sp-text-muted)]">{{ t('taskDebug.linearOnly') }}</p>
      </div>
      <TaskDebugPanel
        v-if="debugSeed"
        v-bind="debugSeed"
        class="mt-3"
        @close="debugSeed = undefined"
        @task-created="emit('debug-task-created')"
        @saving="emit('debug-saving', $event)"
      />
    </section>
  </div>
</template>
