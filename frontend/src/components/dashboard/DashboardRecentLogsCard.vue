<script setup lang="ts">
import { ref, watch } from 'vue'
import { RefreshCw, CheckCircle2, XCircle, AlertTriangle, ExternalLink } from '@lucide/vue'
import type { DashboardLog } from '../../lib/types'
import { getTaskHistoryLogDetail, type TaskHistoryLogDetail } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { useLatestResponseGuard } from '../../lib/latest-response'
import { failureCategoryLabel as mapFailureCategoryLabel } from '../../lib/run-status'
import Modal from '../Modal.vue'
import FlowLogViewer from '../FlowLogViewer.vue'
import TaskRuleSuggestionsPanel from '../tasks/TaskRuleSuggestionsPanel.vue'
import { useI18n } from '../../composables/useI18n'

defineProps<{
  logs: DashboardLog[]
  liveConnected: boolean
  partialLoad: boolean
  formatTime: (isoString?: string | null) => string
}>()

const emit = defineEmits<{
  reload: []
  'open-log': [log: DashboardLog]
  'open-failure-category': [category: string]
}>()

const { t } = useI18n()
const selectedLog = ref<DashboardLog | null>(null)
const logDetail = ref<TaskHistoryLogDetail | null>(null)
const detailLoading = ref(false)
const detailGuard = useLatestResponseGuard()

watch(selectedLog, async (log) => {
  logDetail.value = null
  detailLoading.value = false
  if (!log || !log.created_at) {
    detailGuard.invalidate()
    return
  }
  const token = getAuthToken()
  if (!token) return
  const seq = detailGuard.next()
  detailLoading.value = true
  try {
    const res = await getTaskHistoryLogDetail(token, {
      account_name: log.account,
      task_name: log.task,
      created_at: log.created_at,
    })
    if (detailGuard.isCurrent(seq)) {
      logDetail.value = res
    }
  } catch {
    if (detailGuard.isCurrent(seq)) {
      logDetail.value = null
    }
  } finally {
    if (detailGuard.isCurrent(seq)) {
      detailLoading.value = false
    }
  }
})

/** 日志行稳定 key：SSE 前插/轮询替换时避免 index 复用错位 */
const logKey = (log: DashboardLog) =>
  `${log.created_at || log.time}|${log.account}|${log.task}|${log.status}|${log.text || ''}`

const failureCategoryLabel = (cat?: string) => mapFailureCategoryLabel(cat, t)
</script>

<template>
  <!-- Terminal Logs -->
  <div class="ui-card p-5 min-h-[400px]">
    <div class="ui-section-label mb-4 flex items-center gap-2 flex-wrap">
      <span>{{ t('dashboard.recentLogs') }}</span>
      <span
        class="ui-badge"
        :class="liveConnected ? 'ui-badge-success' : 'ui-badge-neutral'"
        :title="liveConnected ? t('dashboard.liveOnHint') : t('dashboard.liveOffHint')"
      >
        <span :class="liveConnected ? 'ui-pulse-dot' : 'ui-badge-dot'" />
        {{ liveConnected ? t('dashboard.liveOn') : t('dashboard.liveOff') }}
      </span>
      <span
        v-if="partialLoad"
        class="ui-badge ui-badge-warn"
        :title="t('dashboard.partialLoadHint')"
      >
        <AlertTriangle class="w-3 h-3 shrink-0" />
        {{ t('dashboard.partialLoad') }}
      </span>
      <button
        v-if="partialLoad"
        type="button"
        class="inline-flex items-center gap-1 text-[11px] text-[var(--sp-info-text)] hover:underline shrink-0 cursor-pointer normal-case tracking-normal"
        :title="t('common.retry')"
        @click="emit('reload')"
      >
        <RefreshCw class="w-3 h-3" />
        {{ t('common.retry') }}
      </button>
    </div>
    <div v-if="logs.length === 0" class="ui-empty !py-12">
      <p class="ui-empty-title !text-[var(--sp-text-muted)] font-normal">{{ t('logs.empty') }}</p>
      <p class="ui-empty-desc">{{ t('logs.emptyHint') }}</p>
    </div>
    <div v-else class="text-xs overflow-x-auto">
      <TransitionGroup name="sp-list" tag="div" class="min-w-[640px] space-y-0.5">
        <div
          v-for="log in logs"
          :key="logKey(log)"
          class="ui-list-row flex items-center gap-3 px-2.5 py-2 cursor-pointer rounded-[var(--sp-radius-sm)]"
          role="button"
          tabindex="0"
          :aria-label="`${log.account} ${log.task} ${log.time}`"
          :title="t('dashboard.detailHint')"
          @click="selectedLog = log"
          @keydown.enter="selectedLog = log"
          @keydown.space.prevent="selectedLog = log"
        >
          <span class="font-mono sp-tabular text-[var(--sp-text-muted)] shrink-0 w-[140px] text-[11px] truncate" :title="formatTime(log.created_at)">{{ log.time }}</span>
          <span class="text-[var(--sp-text)] shrink-0 w-24 truncate font-medium">{{ log.account }}</span>
          <span class="text-[var(--sp-text-secondary)] shrink-0 w-28 truncate">{{ log.task }}</span>
          <span
            class="ui-badge shrink-0"
            :class="log.status === 'success' ? 'ui-badge-success' : 'ui-badge-error'"
          >
            <CheckCircle2 v-if="log.status === 'success'" class="w-3 h-3 shrink-0" />
            <XCircle v-else class="w-3 h-3 shrink-0" />
            <span>{{ log.status === 'success' ? t('logs.success') : t('logs.failed') }}</span>
          </span>
          <button
            v-if="log.status === 'error' && failureCategoryLabel(log.failure_category)"
            type="button"
            class="ui-badge ui-badge-warn shrink-0 cursor-pointer hover:opacity-90"
            :title="t('dashboard.openFailureInLogs')"
            @click.stop="emit('open-failure-category', String(log.failure_category))"
          >
            <AlertTriangle class="w-3 h-3 shrink-0" />
            <span>{{ failureCategoryLabel(log.failure_category) }}</span>
          </button>
          <span
            class="truncate flex-1 min-w-0 font-mono text-[11px]"
            :class="log.status === 'success' ? 'text-[var(--sp-text-secondary)]' : 'text-[var(--sp-danger-text)]'"
            :title="log.text"
          >
            {{ log.text }}
          </span>
        </div>
      </TransitionGroup>
    </div>
  </div>

  <!-- Log Detail Drawer -->
  <Modal
    :isOpen="!!selectedLog"
    :title="selectedLog ? `${t('dashboard.logDetailTitle')} · ${selectedLog.task}` : t('logs.detailTitle')"
    variant="drawer"
    size="xl"
    @close="selectedLog = null"
  >
    <div v-if="selectedLog" class="space-y-4 text-sm">
      <div class="flex items-center gap-2 flex-wrap">
        <span
          class="ui-badge text-xs"
          :class="selectedLog.status === 'success' ? 'ui-badge-success' : 'ui-badge-error'"
        >
          <CheckCircle2 v-if="selectedLog.status === 'success'" class="w-3.5 h-3.5 shrink-0" />
          <XCircle v-else class="w-3.5 h-3.5 shrink-0" />
          <span>{{ selectedLog.status === 'success' ? t('logs.execSuccess') : t('logs.execFailed') }}</span>
        </span>
        <span
          v-if="selectedLog.status === 'error' && failureCategoryLabel(selectedLog.failure_category)"
          class="ui-badge ui-badge-warn text-xs"
        >
          {{ failureCategoryLabel(selectedLog.failure_category) }}
        </span>
      </div>

      <div class="grid grid-cols-2 gap-3 text-xs bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] rounded-[var(--sp-radius)] p-3">
        <div class="space-y-0.5">
          <div class="text-[var(--sp-text-muted)]">{{ t('logs.time') }}</div>
          <div class="text-[var(--sp-text)] font-mono sp-tabular">{{ formatTime(selectedLog.created_at) || selectedLog.time }}</div>
        </div>
        <div class="space-y-0.5">
          <div class="text-[var(--sp-text-muted)]">{{ t('logs.account') }}</div>
          <div class="text-[var(--sp-text)] font-medium">{{ selectedLog.account }}</div>
        </div>
        <div class="col-span-2 space-y-0.5">
          <div class="text-[var(--sp-text-muted)]">{{ t('logs.task') }}</div>
          <div class="text-[var(--sp-text)] font-medium">{{ selectedLog.task }}</div>
        </div>
      </div>

      <div class="space-y-1.5">
        <div class="text-xs text-[var(--sp-text-muted)]">{{ t('logs.execInfo') }}</div>
        <div
          class="ui-terminal !max-h-56"
          :class="selectedLog.status === 'success' ? '!text-[var(--sp-terminal-success)]' : '!text-[var(--sp-terminal-danger)]'"
        >
          {{ selectedLog.text }}
        </div>
      </div>

      <div v-if="detailLoading" class="flex items-center gap-2 text-xs text-[var(--sp-text-muted)] py-2" role="status">
        <RefreshCw class="w-3.5 h-3.5 animate-spin text-[var(--sp-accent)]" />
        <span>{{ t('dashboard.loadingDetail') }}</span>
      </div>
      <div v-else-if="logDetail?.flow_logs?.length" class="space-y-1.5">
        <div class="text-xs text-[var(--sp-text-muted)]">{{ t('logs.detailTitle') }}</div>
        <FlowLogViewer :lines="logDetail.flow_logs" />
      </div>

      <TaskRuleSuggestionsPanel
        v-if="selectedLog.account && selectedLog.task"
        :account-name="selectedLog.account"
        :task-name="selectedLog.task"
      />
    </div>

    <template #footer>
      <button
        v-if="selectedLog"
        type="button"
        class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
        @click="emit('open-log', selectedLog); selectedLog = null"
      >
        <ExternalLink class="w-3.5 h-3.5" />
        {{ t('dashboard.viewFullLog') }}
      </button>
      <button
        type="button"
        class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs cursor-pointer"
        @click="selectedLog = null"
      >
        {{ t('common.close') }}
      </button>
    </template>
  </Modal>
</template>
