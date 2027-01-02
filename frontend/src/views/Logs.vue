<script setup lang="ts">
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { Trash2, RefreshCw, Download, CheckCircle2, XCircle, AlertTriangle, ExternalLink, Activity, Sparkles } from '@lucide/vue'
import { useI18n } from '../composables/useI18n'
import { useLogsPage } from '../composables/useLogsPage'
import { useSearchShortcut } from '../composables/useSearchShortcut'
import { useSlidingIndicator } from '../composables/useSlidingIndicator'
import Modal from '../components/Modal.vue'
import CustomSelect from '../components/CustomSelect.vue'
import DatePicker from '../components/DatePicker.vue'
import FlowLogViewer from '../components/FlowLogViewer.vue'
import FilterChip from '../components/FilterChip.vue'
import FilterEmptyState from '../components/FilterEmptyState.vue'
import PageRetry from '../components/PageRetry.vue'
import TaskRuleSuggestionsPanel from '../components/tasks/TaskRuleSuggestionsPanel.vue'
import OpsDiagnosticsModal from '../components/ops/OpsDiagnosticsModal.vue'

const { locale, t } = useI18n()
const router = useRouter()
const searchInputRef = ref<HTMLInputElement | null>(null)
const tabsNavRef = ref<HTMLElement | null>(null)
useSearchShortcut(searchInputRef)

const opsDiagnosticsOpen = ref(false)
const opsDiagnosticsAccount = ref('')
const opsDiagnosticsTask = ref('')
const opsDiagnosticsExcerpt = ref('')

const openGlobalDiagnostics = () => {
  opsDiagnosticsAccount.value = filterAccount.value || ''
  opsDiagnosticsTask.value = filterTask.value.trim() || ''
  opsDiagnosticsExcerpt.value = ''
  opsDiagnosticsOpen.value = true
}

const openAiDiagnoseFromDetail = () => {
  if (!selectedLog.value) return
  opsDiagnosticsAccount.value = selectedLog.value.account || ''
  opsDiagnosticsTask.value = selectedLog.value.task || ''
  const lines = logDetail.value?.flow_logs || []
  opsDiagnosticsExcerpt.value =
    lines.length > 0 ? lines.join('\n') : (logDetail.value?.message || selectedLog.value.text || '')
  opsDiagnosticsOpen.value = true
}

const openTaskFromDetail = () => {
  if (!selectedLog.value?.task) return
  const taskName = selectedLog.value.task
  const accountName = selectedLog.value.account
  closeLogDetail()
  void router.push({
    name: 'tasks',
    query: {
      task: taskName,
      ...(accountName ? { account: accountName } : {}),
    },
  })
}

const {
  activeTab,
  filterTask,
  filterAccount,
  filterDate,
  filterStatus,
  filterCategory,
  pageLoading,
  loadFailed,
  clearing,
  selectedLog,
  logDetail,
  detailLoading,
  loginLogs,
  logs,
  accountOptions,
  statusOptions,
  categoryOptions,
  failureCategoryLabel,
  hasActiveFilters,
  loadLogs,
  openLogDetail,
  closeLogDetail,
  handleClear,
  exportingAccountLogs,
  handleExportAccountLogs,
  clearAccountFilter,
  clearTaskFilter,
  clearCategoryFilter,
  clearFilters,
} = useLogsPage()

const { setIndicatorRef: setTabsIndicatorRef, indicatorStyle: tabsIndicatorStyle } = useSlidingIndicator(
  tabsNavRef,
  () => [activeTab.value, locale.value],
)
</script>

<template>
  <div class="flex flex-col h-full max-w-7xl mx-auto">
    <!-- Tabs + actions -->
    <div class="flex items-end justify-between gap-4 mb-4 border-b border-[var(--sp-border)]">
      <div ref="tabsNavRef" class="relative flex gap-1 sm:gap-6">
        <span
          :ref="setTabsIndicatorRef"
          aria-hidden="true"
          class="pointer-events-none absolute bottom-0 left-0 h-0.5 bg-[var(--sp-accent)]"
          :style="tabsIndicatorStyle"
        />
        <button
          type="button"
          :data-slide-active="activeTab === 'tasks' ? 'true' : undefined"
          class="relative z-[1] px-1 pb-2.5 text-sm transition-colors border-b-2 border-transparent cursor-pointer"
          :class="activeTab === 'tasks' ? 'text-[var(--sp-text)] font-semibold' : 'text-[var(--sp-text-muted)] font-medium hover:text-[var(--sp-text)]'"
          @click="activeTab = 'tasks'"
        >
          {{ t('logs.taskLogs') }}
        </button>
        <button
          type="button"
          :data-slide-active="activeTab === 'login' ? 'true' : undefined"
          class="relative z-[1] px-1 pb-2.5 text-sm transition-colors border-b-2 border-transparent cursor-pointer"
          :class="activeTab === 'login' ? 'text-[var(--sp-text)] font-semibold' : 'text-[var(--sp-text-muted)] font-medium hover:text-[var(--sp-text)]'"
          @click="activeTab = 'login'"
        >
          {{ t('logs.auditLogs') }}
        </button>
      </div>

      <div class="flex items-center gap-0.5 p-0.5 mb-1.5 rounded-[var(--sp-radius)] border border-[var(--sp-border-subtle)] bg-[var(--sp-surface)]">
        <button
          type="button"
          class="ui-icon-btn cursor-pointer"
          :title="t('logs.opsDiagnosticsTitle')"
          :aria-label="t('logs.opsDiagnosticsTitle')"
          @click="openGlobalDiagnostics"
        >
          <Activity class="w-4 h-4" />
        </button>
        <button
          type="button"
          class="ui-icon-btn disabled:opacity-50 cursor-pointer"
          :title="t('common.refresh')"
          :aria-label="t('common.refresh')"
          :disabled="pageLoading"
          @click="loadLogs"
        >
          <RefreshCw class="w-4 h-4" :class="{ 'animate-spin': pageLoading }" />
        </button>
        <button
          v-if="activeTab === 'tasks'"
          type="button"
          class="ui-icon-btn disabled:opacity-50 cursor-pointer"
          :title="t('logs.exportAccountLogs')"
          :aria-label="t('logs.exportAccountLogs')"
          :disabled="!filterAccount || exportingAccountLogs || pageLoading"
          @click="handleExportAccountLogs"
        >
          <Download class="w-4 h-4" :class="{ 'animate-pulse': exportingAccountLogs }" />
        </button>
        <button
          type="button"
          class="ui-icon-btn hover:!text-[var(--sp-danger-text)] hover:!bg-[var(--sp-danger-soft)] disabled:opacity-50 cursor-pointer"
          :title="t('logs.clear')"
          :aria-label="t('logs.clear')"
          :disabled="clearing || pageLoading"
          @click="handleClear"
        >
          <Trash2 class="w-4 h-4" />
        </button>
      </div>
    </div>

    <!-- Filters -->
    <div class="ui-card p-3 mb-5 space-y-2.5">
      <div
        class="grid gap-3"
        :class="activeTab === 'tasks' ? 'grid-cols-1 sm:grid-cols-2 lg:grid-cols-5' : 'grid-cols-1 sm:max-w-xs'"
      >
        <template v-if="activeTab === 'tasks'">
          <input
            ref="searchInputRef"
            v-model="filterTask"
            type="text"
            :placeholder="t('logs.taskName')"
            class="ui-input !h-[2.375rem]"
            :aria-label="t('logs.taskName')"
          >
          <CustomSelect v-model="filterAccount" :options="accountOptions" :ariaLabel="t('logs.colAccount')" />
          <CustomSelect v-model="filterStatus" :options="statusOptions" :ariaLabel="t('logs.colStatus')" />
          <CustomSelect v-model="filterCategory" :options="categoryOptions" :ariaLabel="t('logs.colCategory')" />
        </template>
        <DatePicker v-model="filterDate" />
      </div>
      <!-- 激活筛选 chip：任务日志全维度 / 登录审计日期可一键清除 -->
      <div
        v-if="(activeTab === 'tasks' && (filterCategory || filterTask.trim() || filterStatus || filterAccount || filterDate)) || (activeTab === 'login' && filterDate)"
        class="flex flex-wrap items-center gap-1.5 pt-1.5 border-t border-[var(--sp-border)]"
      >
        <template v-if="activeTab === 'tasks'">
          <FilterChip
            v-if="filterAccount"
            tone="sky"
            truncate
            :title="t('common.clearFilters')"
            @clear="clearAccountFilter"
          >
            {{ t('logs.colAccount') }}: {{ filterAccount }}
          </FilterChip>
          <FilterChip
            v-if="filterCategory"
            tone="amber"
            @clear="clearCategoryFilter"
          >
            {{ failureCategoryLabel(filterCategory) || filterCategory }}
          </FilterChip>
          <FilterChip
            v-if="filterStatus"
            :tone="filterStatus === 'success' ? 'emerald' : 'rose'"
            @clear="filterStatus = ''"
          >
            {{ filterStatus === 'success' ? t('logs.success') : t('logs.failed') }}
          </FilterChip>
          <FilterChip
            v-if="filterTask.trim()"
            tone="sky"
            truncate
            :title="t('common.clearFilters')"
            @clear="clearTaskFilter"
          >
            {{ t('logs.colTask') }}: {{ filterTask.trim() }}
          </FilterChip>
        </template>
        <FilterChip
          v-if="filterDate"
          tone="gray"
          :title="t('common.clearFilters')"
          @clear="filterDate = ''"
        >
          {{ t('logs.colDate') }}: {{ filterDate }}
        </FilterChip>
      </div>
    </div>

    <!-- Logs List -->
    <div class="ui-card p-3 sm:p-5 flex-1 min-h-[500px] overflow-y-auto">
      <div v-if="pageLoading" class="space-y-2" role="status" :aria-label="t('common.loading')">
        <div v-for="i in 6" :key="i" class="flex items-center gap-3 px-2.5 py-3">
          <span class="ui-skeleton h-3 w-[140px] shrink-0" />
          <span class="ui-skeleton h-3 w-24 shrink-0" />
          <span class="ui-skeleton h-3 w-28 shrink-0" />
          <span class="ui-skeleton h-4 w-12 shrink-0 !rounded-full" />
          <span class="ui-skeleton h-3 flex-1 min-w-0" />
        </div>
      </div>

      <!-- 首屏加载失败：错误态而非空列表，避免误导为暂无日志 -->
      <div
        v-else-if="loadFailed && (activeTab === 'login' ? loginLogs.length === 0 : logs.length === 0)"
        class="max-w-xl mx-auto my-8"
      >
        <PageRetry @retry="loadLogs" />
      </div>

      <!-- Task logs -->
      <div v-else-if="activeTab === 'tasks'" class="text-xs space-y-0.5">
        <div v-if="logs.length === 0" class="ui-empty !py-12">
          <FilterEmptyState
            v-if="hasActiveFilters"
            :title="t('common.filterNoResults')"
            :hint="t('common.filterNoResultsHint')"
            :action-text="t('common.clearAllFilters')"
            @action="clearFilters"
          />
          <template v-else>
            <p class="ui-empty-title !text-[var(--sp-text-muted)] font-normal">{{ t('logs.empty') }}</p>
            <p class="ui-empty-desc">{{ t('logs.emptyHint') }}</p>
          </template>
        </div>
        <div v-else class="overflow-x-auto">
          <div class="min-w-[640px]">
            <!-- header -->
            <div class="ui-table-head flex">
              <span class="w-[140px] shrink-0">{{ t('logs.colTime') }}</span>
              <span class="w-24 shrink-0">{{ t('logs.colAccount') }}</span>
              <span class="w-28 shrink-0">{{ t('logs.colTask') }}</span>
              <span class="w-16 shrink-0">{{ t('logs.colStatus') }}</span>
              <span class="flex-1">{{ t('logs.colSummary') }}</span>
            </div>
            <div class="divide-y divide-[var(--sp-border-subtle)]">
            <div
              v-for="log in logs"
              :key="`${log.account}-${log.task}-${log.created_at}-${log.id}`"
              class="ui-list-row ui-contain-log flex items-center gap-3 px-2.5 py-2.5 cursor-pointer rounded-[var(--sp-radius-sm)]"
              role="button"
              tabindex="0"
              :aria-label="`${log.account} ${log.task} ${log.time}`"
              @click="openLogDetail(log)"
              @keydown.enter="openLogDetail(log)"
              @keydown.space.prevent="openLogDetail(log)"
            >
              <span class="font-mono sp-tabular text-[var(--sp-text-muted)] shrink-0 w-[140px] text-[11px]">{{ log.time }}</span>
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
              <span
                class="truncate flex-1 min-w-0 font-mono text-[11px] leading-relaxed"
                :class="log.status === 'success' ? 'text-[var(--sp-text-secondary)]' : 'text-[var(--sp-danger-text)]'"
                :title="log.text"
              >
                {{ log.text }}
              </span>
              <span
                v-if="log.status === 'error' && failureCategoryLabel(log.failure_category)"
                class="ui-badge ui-badge-warn hidden md:inline-flex shrink-0"
              >
                <AlertTriangle class="w-3 h-3 shrink-0" />
                <span>{{ failureCategoryLabel(log.failure_category) }}</span>
              </span>
              <span
                v-if="log.flow_line_count > 0"
                class="hidden sm:inline shrink-0 text-[10px] text-[var(--sp-text-muted)] font-mono sp-tabular"
              >
                {{ log.flow_line_count }}{{ t('logs.linesSuffix') }}
              </span>
            </div>
            </div>
          </div>
        </div>
      </div>

      <!-- Login audit -->
      <div v-else class="text-xs space-y-0.5">
        <div v-if="loginLogs.length === 0" class="ui-empty !py-12">
          <FilterEmptyState
            v-if="filterDate"
            :title="t('common.filterNoResults')"
            :hint="t('common.filterNoResultsHint')"
            :action-text="t('common.clearAllFilters')"
            @action="filterDate = ''"
          />
          <template v-else>
            <p class="ui-empty-title !text-[var(--sp-text-muted)] font-normal">{{ t('logs.emptyLogin') }}</p>
            <p class="ui-empty-desc">{{ t('logs.emptyLoginHint') }}</p>
          </template>
        </div>
        <div v-else class="overflow-x-auto">
          <div class="min-w-[640px]">
            <div class="ui-table-head flex">
              <span class="w-[140px] shrink-0">{{ t('logs.colTime') }}</span>
              <span class="w-24 shrink-0">{{ t('logs.colUser') }}</span>
              <span class="w-32 shrink-0">{{ t('logs.colIp') }}</span>
              <span class="w-16 shrink-0">{{ t('logs.colStatus') }}</span>
              <span class="flex-1">{{ t('logs.colSummary') }}</span>
            </div>
            <div class="divide-y divide-[var(--sp-border-subtle)]">
            <div
              v-for="log in loginLogs"
              :key="log.id"
              class="ui-list-row flex items-center gap-3 px-2.5 py-2.5 rounded-[var(--sp-radius-sm)]"
            >
              <span class="font-mono sp-tabular text-[var(--sp-text-muted)] shrink-0 w-[140px] text-[11px]">{{ log.time }}</span>
              <span class="text-[var(--sp-text)] shrink-0 w-24 truncate font-medium">{{ log.username }}</span>
              <span class="text-[var(--sp-text-muted)] shrink-0 w-32 truncate font-mono sp-tabular text-[11px]">{{ log.ip }}</span>
              <span
                class="ui-badge shrink-0"
                :class="log.status === 'success' ? 'ui-badge-success' : 'ui-badge-error'"
              >
                <CheckCircle2 v-if="log.status === 'success'" class="w-3 h-3 shrink-0" />
                <XCircle v-else class="w-3 h-3 shrink-0" />
                <span>{{ log.status === 'success' ? t('logs.success') : t('logs.failed') }}</span>
              </span>
              <span
                class="truncate flex-1 font-mono text-[11px] leading-relaxed"
                :class="log.status === 'success' ? 'text-[var(--sp-text-secondary)]' : 'text-[var(--sp-danger-text)]'"
              >
                {{ log.text }}
              </span>
            </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Log Detail Drawer -->
    <Modal
      :isOpen="!!selectedLog"
      :title="selectedLog ? `${t('logs.detailTitle')} · ${selectedLog.task}` : t('logs.detailTitle')"
      variant="drawer"
      size="xl"
      @close="closeLogDetail"
    >
      <div v-if="selectedLog" class="space-y-3 text-sm">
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
            v-if="selectedLog.status === 'error' && failureCategoryLabel(selectedLog.failure_category || logDetail?.failure_category)"
            class="ui-badge ui-badge-warn"
          >
            <AlertTriangle class="w-3 h-3 shrink-0" />
            <span>{{ failureCategoryLabel(selectedLog.failure_category || logDetail?.failure_category) }}</span>
          </span>
        </div>
        <div class="grid grid-cols-2 gap-3 text-xs bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] rounded-[var(--sp-radius)] p-3">
          <div class="space-y-0.5">
            <div class="text-[var(--sp-text-muted)]">{{ t('logs.time') }}</div>
            <div class="text-[var(--sp-text)] font-mono sp-tabular">{{ selectedLog.time }}</div>
          </div>
          <div class="space-y-0.5">
            <div class="text-[var(--sp-text-muted)]">{{ t('logs.account') }}</div>
            <div class="text-[var(--sp-text)] font-medium">{{ selectedLog.account }}</div>
          </div>
          <div class="col-span-2 space-y-0.5">
            <div class="text-[var(--sp-text-muted)]">{{ t('logs.task') }}</div>
            <div class="text-[var(--sp-text)] font-mono">{{ selectedLog.task }}</div>
          </div>
        </div>

        <!-- Jev 智能规则维护建议（仅当存在待处理建议时自动显现） -->
        <TaskRuleSuggestionsPanel
          v-if="selectedLog.task"
          :account-name="selectedLog.account"
          :task-name="selectedLog.task"
          :hide-when-empty="true"
          :show-navigate-to-tasks="true"
        />

        <div class="pt-2 border-t border-[var(--sp-border)]">
          <div v-if="detailLoading" class="flex items-center gap-2 text-xs text-[var(--sp-text-muted)] py-6 justify-center">
            <span class="ui-spinner !w-4 !h-4 !border-2" />
            {{ t('common.loading') }}
          </div>

          <FlowLogViewer
            v-else
            :lines="logDetail?.flow_logs || []"
            :last-target-message="logDetail?.last_target_message || logDetail?.bot_message || selectedLog.text"
            :truncated="!!logDetail?.flow_truncated"
            :empty-text="logDetail?.message || selectedLog.text || t('logs.noDetail')"
          />
        </div>
      </div>

      <template #footer>
        <button
          v-if="selectedLog"
          type="button"
          class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
          @click="openAiDiagnoseFromDetail"
        >
          <Sparkles class="w-3.5 h-3.5" />
          {{ t('logs.opsAiDiagnose') }}
        </button>
        <button
          v-if="selectedLog?.task"
          type="button"
          class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
          @click="openTaskFromDetail"
        >
          <ExternalLink class="w-3.5 h-3.5" />
          {{ t('ruleSuggestions.goToTasks') }}
        </button>
        <button
          type="button"
          class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs cursor-pointer"
          @click="closeLogDetail"
        >
          {{ t('common.close') }}
        </button>
      </template>
    </Modal>

    <OpsDiagnosticsModal
      :isOpen="opsDiagnosticsOpen"
      :initialAccount="opsDiagnosticsAccount"
      :initialTask="opsDiagnosticsTask"
      :initialLogExcerpt="opsDiagnosticsExcerpt"
      @close="opsDiagnosticsOpen = false"
    />
  </div>
</template>
