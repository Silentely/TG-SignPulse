<script setup lang="ts">
/**
 * 任务表单：目标会话选择 / 多目标 Tab / 批量勾选 / Chat Folders 筛选 / Forum Topics 发现。
 */
import { computed, onUnmounted, ref, watch } from 'vue'
import { AlertTriangle, Folder, MessageSquare, RefreshCw } from '@lucide/vue'
import CustomSelect from '../CustomSelect.vue'
import type { ChatInfo, FolderItem, ResolvedTaskTarget, SignTaskChat, TopicItem } from '../../lib/api'
import { listAccountFolders, listFolderChats, listForumTopics, resolveTaskTarget } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { getErrorCode } from '../../lib/types'
import { useI18n } from '../../composables/useI18n'

export type TargetChatDraft = {
  id: number
  chatId: number
  chatName: string
  messageThreadId: string
  senderFilter: string
  sourceAccount: string
  resolvedTarget?: SignTaskChat['resolved_target']
  resolvedSourceAccount?: string
}

const { t } = useI18n()

/** 会话搜索结果键盘导航：高亮项下标（-1 未定位） */
const activeSearchIndex = ref(-1)

/** 输入框键盘：方向键移动高亮、Enter 选中、Escape 收起 */
const onSearchKeydown = (e: KeyboardEvent) => {
  const results = props.chatSearchResults
  if (!props.chatSearch.trim() || !results.length) {
    if (e.key === 'Escape') {
      activeSearchIndex.value = -1
    }
    return
  }
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    activeSearchIndex.value = Math.min(activeSearchIndex.value + 1, results.length - 1)
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    activeSearchIndex.value = Math.max(activeSearchIndex.value - 1, 0)
  } else if (e.key === 'Enter' && activeSearchIndex.value >= 0) {
    e.preventDefault()
    selectListedChat(results[activeSearchIndex.value])
    activeSearchIndex.value = -1
  } else if (e.key === 'Escape') {
    activeSearchIndex.value = -1
  }
}

/** 结果列表打开/关闭时复位高亮 */
const resetSearchActive = () => {
  activeSearchIndex.value = -1
}

const props = defineProps<{
  isEditing: boolean
  createMode: 'shared' | 'split'
  targetChats: TargetChatDraft[]
  activeChatIndex: number
  selectedAccount: string
  selectedAccounts: string[]
  selectedChatId: number
  messageThreadId: string
  senderFilter: string
  showAdvanced: boolean
  availableChats: ChatInfo[]
  chatSearch: string
  chatSearchResults: ChatInfo[]
  chatSearchLoading: boolean
  chatListRefreshing: boolean
  chatListError: string
  bulkSelectedChatIds: number[]
  startActionMode?: 'fill' | 'replace' | 'add'
}>()

const emit = defineEmits<{
  (e: 'add-target'): void
  (e: 'remove-target', idx: number): void
  (e: 'update:activeChatIndex', v: number): void
  (e: 'update:createMode', v: 'shared' | 'split'): void
  (e: 'update:selectedAccount', v: string): void
  (e: 'update:selectedChatId', v: number): void
  (e: 'update:selectedChatName', v: string): void
  (e: 'update:messageThreadId', v: string): void
  (e: 'update:senderFilter', v: string): void
  (e: 'update:chatSearch', v: string): void
  (e: 'refresh-chats'): void
  (e: 'select-chat', chat: ChatInfo): void
  (e: 'toggle-bulk-chat', chatId: number): void
  (e: 'apply-bulk-picked'): void
  (e: 'confirm-target', target: ResolvedTaskTarget): void
  (e: 'apply-start-command', command: string): void
}>()

const directOpen = ref(false)
const directInput = ref('')
const directResult = ref<ResolvedTaskTarget>()
const directConfirmed = ref(false)
const directError = ref('')
const directLoading = ref(false)
let directLookup: AbortController | undefined

const targetErrors: Record<string, string> = {
  ACCOUNT_SESSION_INVALID: 'taskForm.sessionInvalid',
  TARGET_INVALID: 'taskForm.directTargetInvalid',
  TARGET_INVITE_LINK: 'taskForm.directTargetInvite',
  TARGET_INACCESSIBLE: 'taskForm.directTargetInaccessible',
}

const resetLookup = () => {
  directLookup?.abort()
  directLookup = undefined
  directResult.value = undefined
  directConfirmed.value = false
  directError.value = ''
  directLoading.value = false
}
const closeDirectInput = () => {
  directOpen.value = false
  directInput.value = ''
  resetLookup()
}
const toggleDirectInput = () => {
  if (directOpen.value) {
    closeDirectInput()
    return
  }
  directOpen.value = true
}
const activeTarget = computed(() => props.targetChats[props.activeChatIndex])
watch(() => activeTarget.value?.id, closeDirectInput, { flush: 'sync' })
watch(() => props.selectedAccount, resetLookup, { flush: 'sync' })
watch(directInput, resetLookup, { flush: 'sync' })
onUnmounted(resetLookup)

const hasPendingTarget = computed(() => directOpen.value && !!directInput.value.trim() && !directConfirmed.value)
defineExpose({ hasPendingTarget })

const resolveDirectInput = async () => {
  if (!props.selectedAccount || !directInput.value.trim() || directLoading.value) return
  resetLookup()
  const controller = new AbortController()
  directLookup = controller
  directLoading.value = true
  try {
    const result = await resolveTaskTarget(getAuthToken(), props.selectedAccount, directInput.value.trim(), controller.signal)
    if (!controller.signal.aborted) directResult.value = result
  } catch (error) {
    if (!controller.signal.aborted) {
      directError.value = targetErrors[getErrorCode(error) || ''] || 'taskForm.directTargetTemporary'
    }
  } finally {
    if (directLookup === controller) {
      directLookup = undefined
      directLoading.value = false
    }
  }
}
const confirmDirectTarget = () => {
  if (!directResult.value) return
  emit('confirm-target', directResult.value)
  directConfirmed.value = true
}
const selectListedChat = (chat: ChatInfo) => {
  closeDirectInput()
  emit('select-chat', chat)
}
const startActionLabels = {
  fill: 'taskForm.directTargetFillStart',
  replace: 'taskForm.directTargetReplaceStart',
  add: 'taskForm.directTargetAddStart',
}

const onChatIdUpdate = (id: number) => {
  closeDirectInput()
  emit('update:selectedChatId', id)
  const found = props.availableChats.find((c) => c.id === id)
  emit('update:selectedChatName', found?.title || found?.username || String(id))
}

// ─── Chat Folders ───
const folders = ref<FolderItem[]>([])
const foldersLoading = ref(false)
const selectedFolderId = ref<string | number>('all')
const folderHydratedChats = ref<Record<string, ChatInfo[]>>({})
const folderHydrating = ref(false)

const loadFolders = async (accountName: string) => {
  if (!accountName) {
    folders.value = []
    selectedFolderId.value = 'all'
    folderHydratedChats.value = {}
    return
  }
  const token = getAuthToken()
  if (!token) return
  foldersLoading.value = true
  try {
    const res = await listAccountFolders(token, accountName)
    folders.value = res || []
  } catch {
    folders.value = []
  } finally {
    foldersLoading.value = false
  }
}

const hydrateFolderUncachedChats = async (accountName: string, folderId: string | number) => {
  if (!accountName || !folderId || folderId === 'all') return
  const folder = folders.value.find((f) => String(f.id) === String(folderId))
  if (!folder) return

  const key = `${accountName}::${String(folderId)}`
  if (folderHydratedChats.value[key]) return

  const excluded = new Set((folder.exclude_peers || []).map(String))
  const cachedIds = new Set(props.availableChats.map((c) => String(c.id)))
  const folderPeers = [...(folder.pinned_peers || []), ...(folder.include_peers || [])].map(String)
  const hasUncached = folderPeers.some((pid) => !excluded.has(pid) && !cachedIds.has(pid))
  if (!hasUncached) return

  const token = getAuthToken()
  if (!token) return
  folderHydrating.value = true
  try {
    const resolved = await listFolderChats(token, accountName, folder.id)
    folderHydratedChats.value = {
      ...folderHydratedChats.value,
      [key]: (resolved || []).map((item) => ({
        id: item.id,
        title: item.title,
        username: item.username ?? undefined,
        type: item.type || 'unknown',
      })),
    }
  } catch {
    // 补全失败时静默回退至本地缓存过滤结果
  } finally {
    folderHydrating.value = false
  }
}

watch(
  () => props.selectedAccount,
  (newAcc) => {
    selectedFolderId.value = 'all'
    folderHydratedChats.value = {}
    loadFolders(newAcc)
  },
  { immediate: true },
)

watch(
  () => selectedFolderId.value,
  (folderId) => {
    void hydrateFolderUncachedChats(props.selectedAccount, folderId)
  },
)

const filteredAvailableChats = computed(() => {
  if (selectedFolderId.value === 'all' || !selectedFolderId.value) {
    return props.availableChats
  }
  const folder = folders.value.find((f) => String(f.id) === String(selectedFolderId.value))
  if (!folder) return props.availableChats

  const allowed = new Set(
    [...(folder.include_peers || []), ...(folder.pinned_peers || [])].map(String),
  )
  const excluded = new Set((folder.exclude_peers || []).map(String))

  const baseList = allowed.size > 0
    ? props.availableChats.filter(
        (c) => allowed.has(String(c.id)) && !excluded.has(String(c.id)),
      )
    : props.availableChats.filter((c) => !excluded.has(String(c.id)))

  const hydrated = folderHydratedChats.value[`${props.selectedAccount}::${String(folder.id)}`]
  if (!hydrated?.length) return baseList

  const seen = new Set(baseList.map((c) => String(c.id)))
  const merged = [...baseList]
  for (const item of hydrated) {
    const idKey = String(item.id)
    if (!seen.has(idKey) && !excluded.has(idKey)) {
      seen.add(idKey)
      merged.push(item)
    }
  }
  return merged
})

const selectOptions = computed(() => {
  const list = [...filteredAvailableChats.value]
  if (props.selectedChatId && !list.some((c) => c.id === props.selectedChatId)) {
    const selected = props.availableChats.find((c) => c.id === props.selectedChatId)
    list.unshift(selected ?? {
      id: props.selectedChatId,
      title: activeTarget.value?.chatName,
      type: '',
    })
  }
  return [
    {
      label: props.chatListRefreshing ? t('taskForm.loadingChats') : t('taskForm.selectChat'),
      value: 0,
    },
    ...list.map((c) => ({ label: c.title || c.username || String(c.id), value: c.id })),
  ]
})

// ─── Forum Topics ───
const topics = ref<TopicItem[]>([])
const topicsLoading = ref(false)
const isCustomTopic = ref(false)

const loadTopics = async (accountName: string, chatId: number) => {
  if (!accountName || !chatId) {
    topics.value = []
    return
  }
  const token = getAuthToken()
  if (!token) return
  topicsLoading.value = true
  try {
    const res = await listForumTopics(token, accountName, chatId)
    topics.value = res || []
  } catch {
    topics.value = []
  } finally {
    topicsLoading.value = false
  }
}

watch(
  [() => props.selectedAccount, () => props.selectedChatId],
  ([accountName, chatId]) => {
    isCustomTopic.value = false
    loadTopics(accountName, chatId)
  },
  { immediate: true },
)

const activeTopicValue = computed(() => {
  if (isCustomTopic.value) return '__custom__'
  if (!props.messageThreadId || props.messageThreadId === '0') return '0'
  const match = topics.value.find((top) => String(top.id) === String(props.messageThreadId))
  if (match) return String(match.id)
  return '__custom__'
})

const topicOptions = computed(() => [
  { label: t('taskForm.mainTimeline'), value: '0' },
  ...topics.value.map((top) => ({
    label: `${top.title}${top.closed ? ` (${t('taskForm.topicClosed')})` : ''}`,
    value: String(top.id),
  })),
  { label: t('taskForm.customTopicId'), value: '__custom__' },
])

const onTopicChange = (val: string | number) => {
  const strVal = String(val)
  if (strVal === '__custom__') {
    isCustomTopic.value = true
  } else if (strVal === '0') {
    isCustomTopic.value = false
    emit('update:messageThreadId', '')
  } else {
    isCustomTopic.value = false
    emit('update:messageThreadId', strVal)
  }
}
</script>

<template>
  <div class="ui-form-section ui-form-section-accent">
    <div class="mb-4 flex items-center justify-between gap-2">
      <div class="ui-form-step">
        <span class="ui-form-step-num">02</span>
        <h4 class="ui-form-step-title text-[var(--sp-accent-text)]">{{ t('taskForm.targetChat') }}</h4>
      </div>
      <button type="button" class="text-[11px] text-[var(--sp-accent-text)] hover:underline font-medium" @click="emit('add-target')">
        + {{ t('taskForm.addTargetChat') }}
      </button>
    </div>
    <div v-if="!isEditing" class="mb-4 space-y-1.5">
      <label class="ui-label">{{ t('taskForm.targetCreateMode') }}</label>
      <CustomSelect
        :model-value="createMode"
        :aria-label="t('taskForm.targetCreateMode')"
        :options="[
          { label: t('tasks.createModeShared'), value: 'shared' },
          { label: t('tasks.createModeSplit'), value: 'split' },
        ]"
        @update:model-value="emit('update:createMode', $event as 'shared' | 'split')"
      />
      <p class="text-[10px] text-[var(--sp-text-muted)] leading-relaxed">{{ t('tasks.createModeHint') }}</p>
    </div>
    <div
      v-else
      class="mb-4 p-2.5 rounded bg-[var(--sp-accent-soft)] border border-[var(--sp-accent)]/25 text-[11px] text-[var(--sp-accent-text)]"
    >
      <div class="font-medium mb-0.5">
        {{ targetChats.length > 1 ? t('taskForm.editModeSharedNoticeTitle') : t('taskForm.editModeSingleNoticeTitle') }}
      </div>
      <p class="text-[10px] text-[var(--sp-accent-text)]/80 leading-relaxed">
        {{ targetChats.length > 1 ? t('taskForm.editModeSharedNoticeDesc') : t('taskForm.editModeSingleNoticeDesc') }}
      </p>
    </div>
    <div v-if="targetChats.length > 1" class="flex flex-wrap gap-2 mb-4">
      <div
        v-for="(chat, idx) in targetChats"
        :key="chat.id"
        class="flex items-center max-w-[16rem] border transition-colors"
        :class="activeChatIndex === idx
          ? 'border-[var(--sp-accent)] bg-[var(--sp-accent-soft)] text-[var(--sp-accent-text)]'
          : 'border-[var(--sp-border)] text-[var(--sp-text-muted)]'"
      >
        <button
          type="button"
          class="flex-1 min-w-0 px-2.5 py-1 text-[11px] truncate"
          @click="emit('update:activeChatIndex', idx)"
        >
          {{ chat.chatName || chat.chatId || `${t('taskForm.targetChat')} ${idx + 1}` }}
        </button>
        <button
          type="button"
          class="shrink-0 pl-0.5 pr-1.5 py-1 text-[11px] text-[var(--sp-text-muted)] hover:text-[var(--sp-danger-text)] rounded-sm"
          :aria-label="t('taskForm.removeTargetChat', { name: chat.chatName || chat.chatId || String(idx + 1) })"
          :title="t('taskForm.removeTargetChat', { name: chat.chatName || chat.chatId || String(idx + 1) })"
          @click="emit('remove-target', idx)"
        >×</button>
      </div>
    </div>

    <!-- Chat Folders 快速筛选 -->
    <div v-if="folders.length > 1" class="mb-3 flex items-center gap-1.5 flex-wrap">
      <span class="text-[11px] text-[var(--sp-text-muted)] font-medium shrink-0 flex items-center gap-1">
        <Folder class="w-3.5 h-3.5 text-[var(--sp-info-text)]" />
        {{ t('taskForm.filterByFolder') }}:
      </span>
      <button
        type="button"
        v-for="folder in folders"
        :key="folder.id"
        class="px-2 py-0.5 rounded text-[11px] font-medium transition-colors shrink-0 cursor-pointer"
        :class="String(selectedFolderId) === String(folder.id)
          ? 'bg-[var(--sp-accent-soft)] text-[var(--sp-accent-text)] border border-[var(--sp-accent)]/40'
          : 'bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] hover:bg-[var(--sp-surface-muted)] border border-transparent'"
        @click="selectedFolderId = folder.id"
      >
        <span v-if="folder.emoticon" class="mr-1">{{ folder.emoticon }}</span>
        <span>{{ folder.title }}</span>
      </button>
    </div>

    <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
      <div class="space-y-1.5">
        <label class="ui-label">{{ t('taskForm.chatSourceAccount') }}</label>
        <CustomSelect
          :model-value="selectedAccount"
          :aria-label="t('taskForm.chatSourceAccount')"
          :options="selectedAccounts.map((a) => ({ label: a, value: a }))"
          @update:model-value="emit('update:selectedAccount', String($event))"
        />
      </div>
      <div class="space-y-1.5">
        <div class="flex items-center justify-between gap-2">
          <label class="ui-label mb-0">{{ t('taskForm.selectFromList') }}</label>
          <button
            type="button"
            class="flex items-center gap-1 text-[10px] text-[var(--sp-accent-text)] hover:opacity-80 font-medium disabled:opacity-50 disabled:cursor-not-allowed"
            :disabled="chatListRefreshing || !selectedAccount"
            @click="emit('refresh-chats')"
          >
            <RefreshCw class="w-3 h-3" :class="chatListRefreshing ? 'animate-spin' : ''" />
            {{ t('taskForm.refreshChats') }}
          </button>
        </div>
        <CustomSelect
          :model-value="selectedChatId"
          :aria-label="t('taskForm.selectFromList')"
          :disabled="chatListRefreshing"
          :options="selectOptions"
          @update:model-value="onChatIdUpdate($event as number)"
        />
        <button
          type="button"
          class="text-xs text-[var(--sp-accent-text)] hover:underline"
          data-testid="direct-target-toggle"
          aria-controls="task-form-direct-target-panel"
          :aria-expanded="directOpen"
          @click="toggleDirectInput"
        >{{ t('taskForm.directTarget') }}</button>
        <p v-if="chatListError" class="text-xs text-[var(--sp-warning-text)] mt-1 flex items-center gap-1">
          <AlertTriangle class="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
          <span>{{ chatListError }}</span>
        </p>
      </div>
      <div class="space-y-1.5 relative">
        <label class="ui-label" id="task-form-search-chat-label" for="task-form-search-chat">{{ t('taskForm.searchChat') }}</label>
        <div class="relative">
          <input
            id="task-form-search-chat"
            :value="chatSearch"
            :placeholder="t('taskForm.searchPlaceholder')"
            class="ui-input"
            role="combobox"
            aria-labelledby="task-form-search-chat-label"
            aria-autocomplete="list"
            :aria-expanded="chatSearch.trim() !== '' && chatSearchResults.length > 0"
            aria-controls="task-form-chat-search-list"
            :aria-activedescendant="activeSearchIndex >= 0 ? `task-form-chat-search-opt-${activeSearchIndex}` : undefined"
            @input="resetSearchActive; emit('update:chatSearch', ($event.target as HTMLInputElement).value)"
            @keydown="onSearchKeydown"
          />
          <div
            v-if="chatSearch.trim()"
            id="task-form-chat-search-list"
            role="listbox"
            class="absolute top-11 left-0 right-0 z-10 max-h-40 overflow-y-auto ui-dropdown shadow-[var(--sp-shadow-md)]"
          >
            <div v-if="chatSearchLoading" class="p-3 text-xs text-[var(--sp-text-muted)]">{{ t('taskForm.searching') }}</div>
            <template v-else>
              <button
                v-for="(chat, idx) in chatSearchResults"
                :key="chat.id"
                :id="`task-form-chat-search-opt-${idx}`"
                type="button"
                role="option"
                :aria-selected="activeSearchIndex === idx"
                class="w-full text-left p-2 border-b border-[var(--sp-border)] hover:bg-[var(--sp-surface-subtle)] cursor-pointer text-sm"
                :class="activeSearchIndex === idx ? 'bg-[var(--sp-surface-subtle)]' : ''"
                @mouseenter="activeSearchIndex = idx"
                @click="activeSearchIndex = -1; selectListedChat(chat)"
              >
                <span class="block font-medium truncate">{{ chat.title || chat.username || chat.id }}</span>
                <span class="block text-[10px] text-[var(--sp-text-muted)] font-mono">{{ chat.id }}</span>
              </button>
              <div v-if="!chatSearchResults.length" class="p-3 text-xs text-[var(--sp-text-muted)]">{{ t('taskForm.noResults') }}</div>
            </template>
          </div>
        </div>
      </div>
    </div>

    <div v-if="directOpen" id="task-form-direct-target-panel" class="mt-4 space-y-2">
      <label for="task-form-direct-target" class="ui-label">{{ t('taskForm.directTarget') }}</label>
      <div class="flex flex-wrap items-center gap-2">
        <input
          id="task-form-direct-target"
          v-model="directInput"
          class="ui-input min-w-0 flex-1"
          placeholder="@ExampleBot / t.me/ExampleBot / 123456"
          maxlength="512"
          autocomplete="off"
          spellcheck="false"
          @keydown.enter.prevent="resolveDirectInput"
        />
        <button
          type="button"
          class="ui-btn-secondary shrink-0"
          data-testid="resolve-target"
          :disabled="!selectedAccount || !directInput.trim() || directLoading"
          @click="resolveDirectInput"
        >{{ t(directLoading ? 'taskForm.directTargetResolving' : 'taskForm.directTargetResolve') }}</button>
      </div>
      <p v-if="directError" role="alert" class="text-xs text-[var(--sp-danger-text)]">{{ t(directError) }}</p>
      <div v-if="directResult" class="ui-alert-info space-y-2">
        <p role="status" data-testid="resolved-target-status" class="break-all">
          <strong>{{ directResult.title || directResult.username || directResult.id }}</strong>
          · {{ t('taskForm.directTargetType.' + directResult.type) }} · ID {{ directResult.id }}
        </p>
        <p v-if="selectedAccounts.length > 1" class="text-xs">{{ t('taskForm.directTargetSharedHint') }}</p>
        <button
          v-if="!directConfirmed"
          type="button"
          class="ui-btn-secondary"
          data-testid="confirm-target"
          @click="confirmDirectTarget"
        >{{ t('taskForm.directTargetConfirm') }}</button>
        <div v-if="directResult.start_command" class="flex flex-wrap items-center gap-2">
          <code class="break-all">{{ directResult.start_command }}</code>
          <button
            v-if="directConfirmed && startActionMode"
            type="button"
            class="ui-btn-secondary"
            data-testid="apply-start-command"
            @click="emit('apply-start-command', directResult.start_command)"
          >{{ t(startActionLabels[startActionMode]) }}</button>
        </div>
        <p v-if="directResult.start_command && !isEditing && targetChats.length > 1" data-testid="shared-start-action-hint" class="text-xs text-[var(--sp-text-muted)]">
          {{ t('taskForm.directTargetSharedActionHint') }}
        </p>
      </div>
    </div>

    <!-- Forum Topics 发现与快捷选择（当识别出论坛话题时呈现） -->
    <div v-if="topicsLoading || topics.length > 0" data-testid="forum-topic-section" class="mt-3 space-y-1.5 p-3 rounded bg-[var(--sp-accent-soft)] border border-[var(--sp-accent)]/25">
      <div class="flex items-center justify-between gap-2">
        <label class="ui-label mb-0 flex items-center gap-1 text-[var(--sp-accent-text)] font-medium">
          <MessageSquare class="w-3.5 h-3.5" />
          {{ t('taskForm.forumTopic') }}
          <span class="text-[10px] text-[var(--sp-text-muted)] font-normal">({{ t('taskForm.forumGroupDetected') }})</span>
        </label>
        <span v-if="topicsLoading" class="text-[10px] text-[var(--sp-accent-text)] animate-pulse">
          {{ t('taskForm.loadingTopics') }}
        </span>
      </div>
      <CustomSelect
        :model-value="activeTopicValue"
        :aria-label="t('taskForm.forumTopic')"
        :disabled="topicsLoading"
        :options="topicOptions"
        @update:model-value="onTopicChange($event)"
      />
    </div>

    <div
      v-if="showAdvanced || isCustomTopic || activeTopicValue === '__custom__'"
      class="mt-3 grid grid-cols-1 md:grid-cols-2 gap-4 pt-3 border-t border-dashed border-[var(--sp-border)]"
    >
      <div class="space-y-1.5">
        <label class="ui-label" for="task-form-thread">{{ t('taskForm.threadId') }}</label>
        <input
          id="task-form-thread"
          :value="messageThreadId"
          :placeholder="t('taskForm.threadIdPlaceholder')"
          class="ui-input"
          @input="emit('update:messageThreadId', ($event.target as HTMLInputElement).value)"
        />
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="task-form-sender">{{ t('taskForm.senderFilter') }}</label>
        <input
          id="task-form-sender"
          :value="senderFilter"
          :placeholder="t('taskForm.senderFilterPlaceholder')"
          class="ui-input"
          @input="emit('update:senderFilter', ($event.target as HTMLInputElement).value)"
        />
      </div>
    </div>
    <div v-if="filteredAvailableChats.length" class="mt-4 border border-dashed border-[var(--sp-border)] p-3 space-y-2">
      <div class="flex items-center justify-between gap-2">
        <div>
          <div class="text-[11px] font-medium text-[var(--sp-text-secondary)]">{{ t('taskForm.pickFromChatList') }}</div>
          <p class="text-[10px] text-[var(--sp-text-muted)]">{{ t('taskForm.bulkPickHint') }}</p>
        </div>
        <button
          type="button"
          class="ui-btn-secondary !px-2.5 !py-1 !text-[11px]"
          :disabled="!bulkSelectedChatIds.length"
          @click="emit('apply-bulk-picked')"
        >
          {{ t('taskForm.bulkPickChats') }}
          <span v-if="bulkSelectedChatIds.length">({{ bulkSelectedChatIds.length }})</span>
        </button>
      </div>
      <div class="max-h-36 overflow-y-auto space-y-1">
        <label
          v-for="chat in filteredAvailableChats.slice(0, 40)"
          :key="chat.id"
          class="flex items-center gap-2 px-1.5 py-1 text-xs text-[var(--sp-text-secondary)] hover:bg-[var(--sp-surface-subtle)] bg-[var(--sp-surface)]/[0.03] cursor-pointer rounded-sm"
        >
          <input
            type="checkbox"
            class="ui-checkbox"
            :checked="bulkSelectedChatIds.includes(chat.id)"
            @change="emit('toggle-bulk-chat', chat.id)"
          />
          <span class="truncate flex-1">{{ chat.title || chat.username || chat.id }}</span>
          <span class="font-mono text-[10px] text-[var(--sp-text-muted)] shrink-0">{{ chat.id }}</span>
        </label>
        <p
          v-if="filteredAvailableChats.length > 40"
          class="px-1.5 py-1 text-[10px] text-[var(--sp-text-muted)]"
        >
          {{ t('taskForm.bulkPickTruncated', { shown: 40, total: filteredAvailableChats.length }) }}
        </p>
      </div>
    </div>
  </div>
</template>
