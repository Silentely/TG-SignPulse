<script setup lang="ts">
import { ref, watch, computed, onUnmounted } from 'vue'
import { Download, RefreshCw, Loader2, Play, Square, Edit2 } from '@lucide/vue'
import Modal from '../Modal.vue'
import TaskLogsHitsPanel from './TaskLogsHitsPanel.vue'
import TaskLogsHistoryPanel from './TaskLogsHistoryPanel.vue'
import TaskSignCalendar from './TaskSignCalendar.vue'
import TaskRuleSuggestionsPanel from './TaskRuleSuggestionsPanel.vue'
import VirtualLogViewer from '../common/VirtualLogViewer.vue'
import { getSignTaskHistory } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { useLatestResponseGuard } from '../../lib/latest-response'
import type { SignTaskHistoryItem, KeywordHitRecord } from '../../lib/api'
import { useI18n } from '../../composables/useI18n'
import { useTaskHits } from '../../composables/useTaskHits'
import { useTaskRunStream } from '../../composables/useTaskRunStream'
import type { TaskUiItem } from '../../lib/types'
import { notifyApiError } from '../../lib/notify'
import { normalizeFlowLogLines } from '../../lib/task-log-format'
import { formatShortDateTime } from '../../lib/datetime'
import { devLog } from '../../lib/devLog'
import { failureCategoryLabel } from '../../lib/run-status'
import { resolveTaskAccountName, resolveTaskAccountNames, resolveTaskRealAccounts } from '../../lib/task-list-map'

const { t } = useI18n()

const props = defineProps<{
  isOpen: boolean
  task: TaskUiItem | null
  allAccounts?: string[]
  runAccount?: string  // Account selected for running (overrides task default)
  /** 打开时默认 Tab：history | hits（监听任务有效） */
  initialTab?: 'history' | 'hits' | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'rerun', task: TaskUiItem): void
  (e: 'cancel-run', task: TaskUiItem): void
  (e: 'edit', task: TaskUiItem): void
}>()

const modalTitle = computed(() =>
  props.task?.name ? `${t('taskLogs.title')} · ${props.task.name}` : t('taskLogs.title'),
)

const displayAccount = computed(() =>
  props.task ? props.runAccount || getTaskAccountName(props.task) : '',
)

const logs = ref<SignTaskHistoryItem[]>([])
const loading = ref(false)
const panelTab = ref<'history' | 'hits' | 'calendar'>('history')
const calendarAccounts = computed(() => {
  if (!props.task) return []
  const accounts = resolveTaskRealAccounts(props.task, props.allAccounts ?? [])
  return [...new Set([...accounts, ...resolveTaskAccountNames(props.task)])]
})

/** 展开查看原始流日志的历史条目索引 */
const expandedIdx = ref<number | null>(null)

const getTaskAccountName = (task: TaskUiItem): string => {
  if (!task) return ''
  if (props.runAccount) return props.runAccount
  // 与 task-list-map 共享同一解析：直接值优先、跳过通配符、回落 account_names
  return resolveTaskAccountName(task)
}

const lineTone = (text: string): string => {
  const s = text.toLowerCase()
  if (/失败|错误|exception|error|failed|traceback/.test(s)) return 'text-[var(--sp-terminal-danger)] font-medium'
  if (/成功|完成|success|done|ok\b/.test(s)) return 'text-[var(--sp-terminal-success)]'
  if (/警告|warning|warn|超时|timeout|retry|重试/.test(s)) return 'text-[var(--sp-terminal-warning)]'
  return 'text-[var(--sp-terminal-fg)]'
}

const isListenTask = computed(() => props.task?.isListenMode || props.task?.raw?.execution_mode === 'listen')

// 请求序号守卫：弹窗关闭/切换任务时丢弃过期响应
const logsGuard = useLatestResponseGuard()

const loadLogs = async () => {
  if (!props.task) return
  const seq = logsGuard.next()
  loading.value = true
  const token = getAuthToken()
  try {
    const accountName = props.runAccount || getTaskAccountName(props.task) || undefined
    const res = await getSignTaskHistory(token, props.task.name, accountName)
    if (!logsGuard.isCurrent(seq)) return // 过期响应：已切换任务/关闭，丢弃
    logs.value = Array.isArray(res) ? res : []
  } catch (e: unknown) {
    if (!logsGuard.isCurrent(seq)) return
    devLog.error('Failed to fetch logs', e)
    notifyApiError(e, 'logs.loadFailed')
    logs.value = []
  } finally {
    if (logsGuard.isCurrent(seq)) loading.value = false
  }
}

const taskNameRef = computed(() => props.task?.name || '')
const accountNameForHits = computed(() => (props.task ? (props.runAccount || getTaskAccountName(props.task) || undefined) : undefined))
const accountNameForStream = computed(() => (props.task ? getTaskAccountName(props.task) : ''))
const runAccountRef = computed(() => props.runAccount)
const isOpenRef = computed(() => props.isOpen)

const {
  hitsLoading,
  hitsLoadingMore,
  hitRecords,
  hitTotal,
  hitGroups,
  hitGroupBy,
  hitsView,
  hitsExporting,
  hitsClearing,
  canLoadMoreHits,
  loadHits,
  loadMoreHits,
  exportHits,
  clearHits,
  ensureHitsAutoRefresh,
  clearHitsAutoRefresh,
  resetHitsState,
} = useTaskHits({
  taskName: taskNameRef,
  accountName: accountNameForHits,
  isListenTask,
  isOpen: isOpenRef,
  panelTab,
})

const {
  realtimeLogs,
  isRunning,
  livePhase,
  livePhaseDetail,
  liveFailureCategory,
  liveState,
  liveStatusLabel,
  liveStatusToneClass,
  connectionState,
  connectionStateText,
  connect: connectWebSocket,
  disconnect: disconnectWebSocket,
  resetLiveFailure,
  clearLiveStatus,
  clearRealtimeLogs,
} = useTaskRunStream({
  taskName: taskNameRef,
  accountName: accountNameForStream,
  runAccount: runAccountRef,
})

const displayRealtimeLines = computed(() => normalizeFlowLogLines(realtimeLogs.value))

watch(() => props.isOpen, (newVal) => {
  if (newVal) {
    expandedIdx.value = null
    resetLiveFailure()
    hitsView.value = 'list'
    hitGroupBy.value = 'chat'
    // 深链可直接打开命中 Tab
    const wantHits = props.initialTab === 'hits' && isListenTask.value
    const prevTab = panelTab.value
    panelTab.value = wantHits ? 'hits' : 'history'
    if (props.runAccount) {
      logs.value = []
      // 换票是异步的：失败时 connect 内部会退化为轮询
      void connectWebSocket()
    } else {
      clearLiveStatus()
      loadLogs()
    }
    if (isListenTask.value) {
      // tab 值未变化（上次会话已停在命中 Tab）时 panelTab watch 不会触发，需手动加载
      if (panelTab.value === 'hits' && prevTab === 'hits') {
        void loadHits()
      }
      // 命中 Tab 时重启自动刷新，其余 Tab 内部会自行清理
      ensureHitsAutoRefresh()
    }
  } else {
    // 使在途日志/命中响应失效
    logsGuard.invalidate()
    logs.value = []
    clearRealtimeLogs()
    expandedIdx.value = null
    resetHitsState()
    disconnectWebSocket()
  }
})

watch([hitsView, hitGroupBy], () => {
  if (props.isOpen && isListenTask.value && panelTab.value === 'hits') {
    void loadHits()
  }
})

watch(panelTab, (tab) => {
  if (tab === 'hits' && props.isOpen && isListenTask.value) {
    void loadHits()
    ensureHitsAutoRefresh()
  } else {
    clearHitsAutoRefresh()
  }
})

// 弹窗常驻挂载（无 v-if）：开着弹窗切走路由时组件直接卸载，
// 必须主动停 WS 与命中轮询，否则连接与定时器泄漏到页面关闭
onUnmounted(() => {
  logsGuard.invalidate()
  resetHitsState()
  disconnectWebSocket()
})

const formatDate = (dateStr: string) => formatShortDateTime(dateStr, true)

const toggleExpand = (idx: number) => {
  expandedIdx.value = expandedIdx.value === idx ? null : idx
}

/** 仅允许 http(s) 链接，避免 javascript: 等危险协议 */
const safeHitUrl = (url?: string | null): string | null => {
  const text = String(url || '').trim()
  if (!text) return null
  try {
    const parsed = new URL(text)
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href
    }
  } catch {
    // ignore
  }
  return null
}

/** 列表项缓存安全 URL，避免模板重复解析 */
const hitLink = (hit: KeywordHitRecord) => safeHitUrl(hit.url)
</script>

<template>
  <Modal :isOpen="isOpen" @close="emit('close')" :title="modalTitle" variant="drawer" size="xl">
    <template #header-extra>
      <div class="flex items-center gap-2 flex-wrap justify-end">
        <span
          v-if="displayAccount"
          class="ui-badge !text-[11px] font-mono bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] border border-[var(--sp-border)] max-w-[10rem] truncate"
          :title="displayAccount"
        >
          {{ displayAccount }}
        </span>
        <!-- 实时流连接状态徽章 -->
        <span
          v-if="connectionState && connectionState !== 'closed'"
          class="ui-badge !text-[11px] font-mono border"
          :class="{
            'ui-badge-success': connectionState === 'connected',
            'ui-badge-warn animate-pulse': connectionState === 'reconnecting',
            'ui-chip-sky': connectionState === 'polling',
          }"
          :title="connectionStateText"
        >
          <span v-if="connectionState === 'connected'" class="ui-pulse-dot mr-0.5" />
          <span v-else-if="connectionState === 'reconnecting'" class="w-1.5 h-1.5 rounded-full bg-[var(--sp-warning)] inline-block mr-0.5 animate-ping" />
          {{ connectionStateText }}
        </span>
        <span
          v-if="isRunning || (liveState && liveState !== 'idle')"
          class="ui-badge !text-[11px] border max-w-[18rem] truncate"
          :class="liveStatusToneClass"
          :title="liveStatusLabel"
        >
          <span v-if="isRunning" class="ui-pulse-dot !bg-[var(--sp-accent)]" />
          {{ liveStatusLabel }}
        </span>
        <span
          v-if="liveFailureCategory && !isRunning"
          class="ui-badge ui-badge-error !text-[11px]"
        >
          {{ failureCategoryLabel(liveFailureCategory, t) }}
        </span>
        <button
          v-if="panelTab === 'hits'"
          type="button"
          class="ui-icon-btn disabled:opacity-50"
          :aria-label="t('taskLogs.hitsExport')"
          :title="t('taskLogs.hitsExport')"
          :disabled="hitsExporting"
          @click="exportHits"
        >
          <span v-if="hitsExporting" class="ui-spinner !w-4 !h-4 !border-2" aria-hidden="true" />
          <Download v-else class="w-4 h-4" />
        </button>
        <button
          v-if="panelTab !== 'calendar'"
          type="button"
          class="ui-icon-btn disabled:opacity-50"
          :aria-label="t('common.refresh')"
          :title="t('common.refresh')"
          :disabled="panelTab === 'history' ? loading : hitsLoading"
          @click="panelTab === 'history' ? loadLogs() : loadHits()"
        >
          <RefreshCw class="w-4 h-4" :class="{'animate-spin': panelTab === 'history' ? loading : hitsLoading}" />
        </button>
      </div>
    </template>

    <div class="px-1 flex flex-col">
      <TaskRuleSuggestionsPanel
        v-if="props.task?.name && panelTab !== 'calendar'"
        :account-name="getTaskAccountName(props.task)"
        :task-name="props.task?.name"
        class="mb-3"
      />
      <div v-if="task" class="sticky top-0 z-10 -mx-1 px-1 pt-0.5 mb-3 flex flex-wrap items-center gap-1 border-b border-[var(--sp-border)] pb-2 bg-[var(--sp-surface-elevated)]" role="tablist">
        <button
          type="button"
          role="tab"
          class="px-2.5 py-1 text-xs rounded-[var(--sp-radius-sm)] font-medium transition-colors cursor-pointer"
          :aria-selected="panelTab === 'history'"
          :class="panelTab === 'history'
            ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)]'
            : 'text-[var(--sp-text-muted)] hover:bg-[var(--sp-surface-muted)] hover:text-[var(--sp-text)]'"
          @click="panelTab = 'history'"
        >
          {{ t('taskLogs.history') }}
        </button>
        <button
          v-if="!isListenTask"
          type="button"
          role="tab"
          class="px-2.5 py-1 text-xs rounded-[var(--sp-radius-sm)] font-medium transition-colors cursor-pointer"
          :aria-selected="panelTab === 'calendar'"
          :class="panelTab === 'calendar'
            ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)]'
            : 'text-[var(--sp-text-muted)] hover:bg-[var(--sp-surface-muted)] hover:text-[var(--sp-text)]'"
          @click="panelTab = 'calendar'"
        >
          {{ t('signCalendar.title') }}
        </button>
        <button
          v-if="isListenTask"
          type="button"
          role="tab"
          class="px-2.5 py-1 text-xs rounded-[var(--sp-radius-sm)] font-medium transition-colors cursor-pointer"
          :aria-selected="panelTab === 'hits'"
          :class="panelTab === 'hits'
            ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)]'
            : 'text-[var(--sp-text-muted)] hover:bg-[var(--sp-surface-muted)] hover:text-[var(--sp-text)]'"
          @click="panelTab = 'hits'"
        >
          {{ t('taskLogs.hitsTab') }}
          <span v-if="hitTotal" class="ml-1 font-mono opacity-80">{{ hitTotal }}</span>
        </button>
      </div>

      <TaskLogsHitsPanel
        v-if="panelTab === 'hits' && isListenTask"
        :hits-loading="hitsLoading"
        :hits-loading-more="hitsLoadingMore"
        :hits-clearing="hitsClearing"
        :hits-view="hitsView"
        :hit-group-by="hitGroupBy"
        :hit-records="hitRecords"
        :hit-groups="hitGroups"
        :hit-total="hitTotal"
        :can-load-more-hits="canLoadMoreHits"
        :format-date="formatDate"
        :hit-link="hitLink"
        @update:hits-view="hitsView = $event"
        @update:hit-group-by="hitGroupBy = $event"
        @clear-hits="clearHits"
        @load-more="loadMoreHits"
      />

      <TaskSignCalendar
        v-else-if="panelTab === 'calendar' && isOpen && task"
        :key="task.name"
        :task-name="task.name"
        :accounts="calendarAccounts"
        :preferred-account="getTaskAccountName(task)"
      />

      <div v-else class="space-y-4">
        <!-- 实时日志虚拟滚动渲染 -->
        <div v-if="realtimeLogs.length > 0 || isRunning" class="mb-4">
          <div class="ui-section-label mb-2">{{ t('taskLogs.realtimeLogs') }}</div>
          <VirtualLogViewer
            :lines="displayRealtimeLines"
            :item-height="24"
            :container-height="240"
            :line-tone="lineTone"
          />
          <div v-if="isRunning && realtimeLogs.length === 0" class="text-[var(--sp-text-muted)] flex items-center gap-2 mt-2">
            <Loader2 class="w-3 h-3 animate-spin" /> {{ t('taskLogs.waitingOutput') }}
          </div>
        </div>

        <TaskLogsHistoryPanel
          :run-account="runAccount"
          :is-running="isRunning"
          :live-phase="livePhase"
          :live-phase-detail="livePhaseDetail"
          :live-state="liveState"
          :live-status-label="liveStatusLabel"
          :live-status-tone-class="liveStatusToneClass"
          :realtime-logs="realtimeLogs"
          :loading="loading"
          :logs="logs"
          :expanded-idx="expandedIdx"
          :format-date="formatDate"
          @toggle-expand="toggleExpand"
        />
      </div>
    </div>

    <template #footer>
      <div class="flex items-center justify-between gap-2 w-full flex-wrap">
        <div v-if="task" class="flex items-center gap-2 flex-wrap">
          <button
            v-if="isRunning"
            type="button"
            class="ui-btn-danger !px-3 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
            @click="emit('cancel-run', task)"
          >
            <Square class="w-3.5 h-3.5" />
            {{ t('tasks.cancelRun') }}
          </button>
          <button
            v-else
            type="button"
            class="ui-btn-primary !px-3 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
            @click="emit('rerun', task)"
          >
            <Play class="w-3.5 h-3.5" />
            {{ t('tasks.rerun') }}
          </button>
          <button
            type="button"
            class="ui-btn-secondary !px-3 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
            @click="emit('edit', task)"
          >
            <Edit2 class="w-3.5 h-3.5" />
            {{ t('tasks.editTask') }}
          </button>
        </div>
        <button
          type="button"
          class="ui-btn-secondary !px-4 !py-1.5 !text-xs cursor-pointer ml-auto"
          @click="emit('close')"
        >
          {{ t('common.close') }}
        </button>
      </div>
    </template>
  </Modal>
</template>
