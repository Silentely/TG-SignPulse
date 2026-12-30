<script setup lang="ts">
import { ref, onMounted, onUnmounted, watch, computed, markRaw } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Plus, Radio, Clock, Shuffle, X, Zap } from '@lucide/vue'
import { listSignTasks } from '../lib/api'
import { withToken } from '../lib/api/core'
import { fetchFreshQuery } from '../lib/query-client'
import { queryKeys } from '../lib/query-keys'
import { useLatestResponseGuard } from '../lib/latest-response'
import { BUILT_IN_TEMPLATES } from '../lib/task-templates'
import type { SignTask } from '../lib/api'
import { useI18n } from '../composables/useI18n'
import { useToast } from '../composables/useToast'
import { useAccountsStore } from '../stores/accounts'
import { useTaskListRuntime } from '../composables/useTaskListRuntime'
import { useTaskListActions } from '../composables/useTaskListActions'
import type { TaskUiItem } from '../lib/types'
import { notifyApiError } from '../lib/notify'
import AddTaskModal from '../components/tasks/AddTaskModal.vue'
import EditTaskModal from '../components/tasks/EditTaskModal.vue'
import TaskLogsModal from '../components/tasks/TaskLogsModal.vue'
import CloneTaskModal from '../components/tasks/CloneTaskModal.vue'
import SharedTaskTemplatesModal from '../components/tasks/SharedTaskTemplatesModal.vue'
import TaskListCard from '../components/tasks/TaskListCard.vue'
import TaskListToolbar, { type TaskSortBy } from '../components/tasks/TaskListToolbar.vue'
import FilterEmptyState from '../components/FilterEmptyState.vue'
import PageRetry from '../components/PageRetry.vue'
import { devLog } from '../lib/devLog'
import { isRunInProgress } from '../lib/run-status'
import {
  filterTasksByModeAndQuery,
  hasActiveListFilters,
  type TaskListModeFilter,
} from '../lib/task-list-filter'
import {
  mapSignTaskToListFields,
  withModeIcon,
  resolveTaskAccountName,
} from '../lib/task-list-map'

const route = useRoute()
const router = useRouter()
const { t } = useI18n()
const toast = useToast()
const accountsStore = useAccountsStore()
const tasks = ref<TaskUiItem[]>([])
const pageLoading = ref(true)
const showAddModal = ref(false)
const showSharedTemplates = ref(false)
const addTemplateId = ref<string | null>(null)
/** 账号深链筛选（query.account） */
const accountFilter = computed(() => {
  const q = route.query.account
  return typeof q === 'string' ? q.trim() : ''
})
const showEditModal = ref(false)
const showLogsModal = ref(false)
const editingTask = ref<SignTask | null>(null)
const logsTask = ref<TaskUiItem | null>(null)
const logsRunAccount = ref<string>('')  // Account that just executed the task
const logsInitialTab = ref<'history' | 'hits' | null>(null)

const allAccounts = ref<string[]>([])
const selectedTaskIds = ref<Set<string>>(new Set())
const searchQuery = ref('')
/** 模式筛选：全部 / 仅监听 / 仅定时 */
const modeFilter = ref<TaskListModeFilter>('all')
const selectedCount = computed(() => selectedTaskIds.value.size)
const showTemplateMenu = ref(false)

// Esc 关闭空态模板菜单：列表非空时由 TaskListToolbar 的 useEscClose 统一处理，
// 这里仅在空态（TaskListToolbar 未挂载）时监听，避免双监听互相反转为重新打开。
const closeTemplateMenuOnEsc = (e: KeyboardEvent) => {
  if (e.key !== 'Escape' || e.defaultPrevented) return
  if (!showTemplateMenu.value) return
  e.stopPropagation()
  showTemplateMenu.value = false
}
watch(
  [showTemplateMenu, () => tasks.value.length] as const,
  ([open, count]) => {
    if (open && count === 0) window.addEventListener('keydown', closeTemplateMenuOnEsc)
    else window.removeEventListener('keydown', closeTemplateMenuOnEsc)
  },
)
onUnmounted(() => window.removeEventListener('keydown', closeTemplateMenuOnEsc))

const toggleTemplateMenu = (e?: Event) => {
  e?.stopPropagation()
  showTemplateMenu.value = !showTemplateMenu.value
}

const pickTemplate = (templateId: string) => {
  showTemplateMenu.value = false
  handleCreateFromTemplate(templateId)
}
const selectedTag = ref('')
const sortBy = ref<TaskSortBy>('default')
const failedOnly = ref(false)
const allTags = computed(() => {
  const set = new Set<string>()
  for (const t of tasks.value) {
    const rawTags = t.tags || t.raw?.tags || []
    for (const tag of rawTags) {
      if (tag && String(tag).trim()) set.add(String(tag).trim())
    }
  }
  return Array.from(set).sort()
})

const isTaskAttention = (task: TaskUiItem) => {
  const props = runCardProps(task)
  return props.hasInvalidAccount || task.lastRunSuccess === false
}

const failedCount = computed(() => tasks.value.filter((t) => isTaskAttention(t)).length)

const filteredTasks = computed(() => {
  const base = filterTasksByModeAndQuery(tasks.value, modeFilter.value, searchQuery.value, selectedTag.value)
  return failedOnly.value ? base.filter((t) => isTaskAttention(t)) : base
})

const sortedFilteredTasks = computed(() => {
  const list = [...filteredTasks.value]
  if (sortBy.value === 'name') {
    return list.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }))
  }
  if (sortBy.value === 'recent') {
    const ts = (t: TaskUiItem) => {
      const raw = t.raw.last_run?.time || ''
      const parsed = raw ? Date.parse(raw) : 0
      return Number.isNaN(parsed) ? 0 : parsed
    }
    return list.sort((a, b) => ts(b) - ts(a))
  }
  const rank = (task: TaskUiItem) => {
    const props = runCardProps(task)
    if (sortBy.value === 'failed_first') {
      if (task.lastRunSuccess === false) return 0
      if (props.hasInvalidAccount) return 1
      if (props.taskActiveRun && isRunInProgress(props.taskActiveRun)) return 2
      if (task.enabled) return 3
      return 4
    }
    if (props.hasInvalidAccount || task.lastRunSuccess === false) return 0
    if (props.taskActiveRun && isRunInProgress(props.taskActiveRun)) return 1
    if (task.enabled) return 2
    return 3
  }
  return list.sort((a, b) => rank(a) - rank(b))
})
const listenTaskCount = computed(() => tasks.value.filter((t) => t.isListenMode).length)
const allSelected = computed(() => filteredTasks.value.length > 0 && filteredTasks.value.every((t) => selectedTaskIds.value.has(t.id)))

const toggleSelectTask = (id: string) => {
  const next = new Set(selectedTaskIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedTaskIds.value = next
}
const toggleSelectAll = () => {
  if (allSelected.value) {
    const next = new Set(selectedTaskIds.value)
    for (const task of filteredTasks.value) next.delete(task.id)
    selectedTaskIds.value = next
  } else {
    const next = new Set(selectedTaskIds.value)
    for (const task of filteredTasks.value) next.add(task.id)
    selectedTaskIds.value = next
  }
}

/** 是否有激活中的列表筛选（搜索 / 模式 / 账号深链 / 仅看异常） */
const hasListFilters = computed(() =>
  failedOnly.value || hasActiveListFilters(searchQuery.value, modeFilter.value, accountFilter.value, selectedTag.value),
)

const loadAllAccounts = async () => {
  return withToken(async () => {
    try {
      // 走共享 store：TTL 命中时与 Dashboard/Logs 复用同一缓存
      const list = await accountsStore.ensureAccounts()
      allAccounts.value = (list || []).map((a) => a.name)
    } catch (e) {
      devLog.warn('加载账号筛选列表失败', e)
    }
  })
}

const {
  cancelBusyKey,
  afterTasksLoaded,
  refreshActiveRuns,
  runCardProps,
  handleCancelRun,
  loadAccountStatusMap,
  taskActiveRun,
} = useTaskListRuntime({
  tasks,
  listenTaskCount,
  accountFilter,
  getTaskAccountName: resolveTaskAccountName,
  fetchAccountsList: () => accountsStore.ensureAccounts(),
})

// 请求序号守卫：丢弃过期响应，避免快速切换账号筛选时慢响应覆盖新结果
const tasksGuard = useLatestResponseGuard()

const loadFailed = ref(false)

const loadTasks = async () => {
  return withToken(async (token) => {
    const seq = tasksGuard.next()
    if (tasks.value.length === 0) pageLoading.value = true
    try {
      const accountName = route.query.account as string | undefined
      const res = await fetchFreshQuery(
        [...queryKeys.tasks.list(), accountName ?? ''],
        () => listSignTasks(token, accountName),
      )
      if (!tasksGuard.isCurrent(seq)) return // 过期响应：筛选已变化，丢弃
      loadFailed.value = false
      const labels = {
        noTarget: t('tasks.noTarget'),
        listenMode: t('tasks.listenMode'),
        notExecuted: t('tasks.notExecuted'),
        continuousRunning: t('tasks.continuousRunning'),
        paused: t('tasks.paused'),
        success: t('tasks.success'),
        failed: t('tasks.failed'),
        chatFallbackPrefix: t('tasks.chatPrefix'),
      }
      const iconByKind = { clock: markRaw(Clock), radio: markRaw(Radio), shuffle: markRaw(Shuffle) } as const
      tasks.value = res.map((task: SignTask) => {
        const fields = mapSignTaskToListFields(task, labels)
        return withModeIcon(fields, iconByKind[fields.modeIconKind])
      })

      await afterTasksLoaded()
    } catch (e: unknown) {
      if (!tasksGuard.isCurrent(seq)) return
      devLog.error('Failed to fetch tasks', e)
      notifyApiError(e, 'tasks.loadFailed')
      loadFailed.value = true
      if (tasks.value.length === 0) tasks.value = []
    } finally {
      if (tasksGuard.isCurrent(seq)) pageLoading.value = false
    }
  })
}

const {
  batchBusy,
  cloneBusy,
  toggleBusyKey,
  runBusyKey,
  deleteBusyKey,
  showCloneModal,
  cloneSource,
  runMenuTask,
  runMenuAccounts,
  clearSelection,
  runBatch,
  openCloneModal,
  closeCloneModal,
  submitClone,
  handleDelete,
  handleToggleEnabled,
  handleRun,
  doRun,
  closeRunMenu: closeRunMenuOnly,
} = useTaskListActions({
  tasks,
  selectedTaskIds,
  allAccounts,
  selectedCount,
  loadTasks,
  onRunStarted: () => {
    void refreshActiveRuns()
  },
  openLogsAfterRun: (task, accountName) => {
    logsRunAccount.value = accountName
    logsTask.value = task
    showLogsModal.value = true
  },
})

const closeRunMenu = () => {
  closeRunMenuOnly()
  showTemplateMenu.value = false
}

// Esc 关闭运行账号菜单：键盘用户打开多账号运行菜单后可用 Esc 退出；
// 挂在 runMenuTask 变化上，任何置 null 的路径都会自动清理监听
const closeRunMenuOnEsc = (e: KeyboardEvent) => {
  if (e.key !== 'Escape' || e.defaultPrevented) return
  if (!runMenuTask.value) return
  e.stopPropagation()
  closeRunMenu()
}
watch(runMenuTask, (task) => {
  if (task) window.addEventListener('keydown', closeRunMenuOnEsc)
  else window.removeEventListener('keydown', closeRunMenuOnEsc)
})
onUnmounted(() => window.removeEventListener('keydown', closeRunMenuOnEsc))

const openAddBlank = () => {
  addTemplateId.value = null
  showAddModal.value = true
}

const closeAddModal = () => {
  showAddModal.value = false
  addTemplateId.value = null
}

const clearAccountFilter = () => {
  const nextQuery = { ...route.query }
  delete nextQuery.account
  router.push({ name: 'tasks', query: nextQuery })
}

/** 清除搜索、模式筛选、异常筛选与账号深链（与 chip / 空态「清除筛选」一致） */
const clearListFilters = () => {
  searchQuery.value = ''
  modeFilter.value = 'all'
  selectedTag.value = ''
  failedOnly.value = false
  if (accountFilter.value) clearAccountFilter()
}

const preferAccountForCreate = computed(() => {
  if (accountFilter.value) return accountFilter.value
  return allAccounts.value[0] || null
})

const handleCreateFromTemplate = (templateId: string) => {
  // 预填动作到新建表单；chat_id 仍由用户选择，避免落库无效任务
  if (!allAccounts.value.length) {
    toast.error(t('tasks.templateNeedAccount'))
    return
  }
  addTemplateId.value = templateId
  showAddModal.value = true
}

const applyRouteQueryFilters = () => {
  const taskQ = (route.query.task as string | undefined)?.trim()
  if (taskQ) {
    searchQuery.value = taskQ
  }
  const action = (route.query.action as string | undefined)?.trim()
  if (action === 'new') {
    const nextQuery = { ...route.query }
    delete nextQuery.action
    void router.replace({ name: 'tasks', query: nextQuery })
    openAddBlank()
  }
}

/** 深链 ?tab=hits|logs|suggestions&task=xxx 时自动打开任务日志弹窗 */
const applyLogsDeepLink = () => {
  const tab = String(route.query.tab || '').trim()
  const taskQ = (route.query.task as string | undefined)?.trim()
  if (!taskQ || !tasks.value.length) return
  if (tab !== 'hits' && tab !== 'logs' && tab !== 'suggestions') return
  const found = tasks.value.find((t) => t.name === taskQ)
  if (!found) return
  if (tab === 'hits' && !found.isListenMode) return
  const targetTab = tab === 'hits' ? 'hits' : 'history'
  // 已对同一任务打开时不打断
  if (
    showLogsModal.value
    && logsTask.value?.name === taskQ
    && logsInitialTab.value === targetTab
  ) {
    return
  }
  logsRunAccount.value = ''
  logsTask.value = found
  logsInitialTab.value = targetTab
  showLogsModal.value = true
}

/** 关闭日志弹窗时去掉 tab 路由参数，避免列表刷新/轮询再次自动弹窗 */
const closeLogsModal = () => {
  showLogsModal.value = false
  logsInitialTab.value = null
  const tab = String(route.query.tab || '').trim()
  if (tab === 'hits' || tab === 'logs' || tab === 'suggestions') {
    const nextQuery = { ...route.query }
    delete nextQuery.tab
    router.replace({ name: 'tasks', query: nextQuery })
  }
}

onMounted(async () => {
  applyRouteQueryFilters()
  await loadTasks()
  applyLogsDeepLink()
  loadAllAccounts()
  void loadAccountStatusMap()
})

watch(() => [route.query.task, route.query.action] as const, () => applyRouteQueryFilters())
watch(
  () => [route.query.tab, route.query.task, tasks.value.length] as const,
  () => applyLogsDeepLink(),
)

watch(() => route.query.account, () => {
  loadTasks()
})

const openEdit = (task: TaskUiItem) => {
  editingTask.value = task.raw
  showEditModal.value = true
}

const openLogs = (task: TaskUiItem, tab: 'history' | 'hits' | null = null, accountName?: string) => {
  const ar = taskActiveRun(task)
  const activeAccount = accountName || (ar && isRunInProgress(ar) ? ar.account_name : '')
  logsRunAccount.value = activeAccount || ''
  logsTask.value = task
  logsInitialTab.value = tab
  showLogsModal.value = true
}
const handleEditFromLogs = (task: TaskUiItem) => {
  closeLogsModal()
  openEdit(task)
}

const handleRerunFromLogs = (task: TaskUiItem) => {
  const acc = logsRunAccount.value || resolveTaskAccountName(task)
  if (acc) {
    void doRun(task, acc)
  } else {
    handleRun(task)
  }
}
</script>

<template>
  <div class="relative min-h-[80vh] max-w-7xl mx-auto" @click="closeRunMenu">
    <!-- Page Loading skeleton -->
    <div v-if="pageLoading" class="space-y-2" aria-busy="true">
      <div class="ui-card p-3">
        <div class="ui-skeleton h-6 w-full max-w-md" />
      </div>
      <div v-for="i in 5" :key="i" class="ui-card p-4 flex items-center gap-3">
        <div class="ui-skeleton w-10 h-10 shrink-0" />
        <div class="flex-1 space-y-2">
          <div class="ui-skeleton h-3.5 w-40" />
          <div class="ui-skeleton h-3 w-64 max-w-full" />
        </div>
      </div>
    </div>

    <!-- 首屏加载失败：错误态而非空列表，避免误导为暂无任务 -->
    <div v-else-if="loadFailed && tasks.length === 0" class="max-w-xl mx-auto">
      <PageRetry @retry="loadTasks" />
    </div>

    <!-- Empty State -->
    <div v-else-if="tasks.length === 0" class="space-y-3">
      <div
        v-if="accountFilter"
        class="ui-alert-info flex flex-wrap items-center justify-between gap-2 px-3 py-2"
      >
        <div class="text-xs text-[var(--sp-text)] min-w-0">
          <span class="text-[var(--sp-text-muted)]">{{ t('tasks.accountFilter') }}：</span>
          <span class="font-mono font-medium truncate">{{ accountFilter }}</span>
        </div>
        <button
          type="button"
          class="inline-flex items-center gap-1 text-[11px] text-[var(--sp-info-text)] hover:underline shrink-0 cursor-pointer"
          @click="clearAccountFilter"
        >
          <X class="w-3 h-3" />
          {{ t('tasks.clearAccountFilter') }}
        </button>
      </div>
      <div class="ui-empty">
        <div class="ui-empty-icon">
          <Zap class="w-8 h-8" />
        </div>
        <p class="ui-empty-title">{{ t('tasks.empty') }}</p>
        <p class="ui-empty-desc mb-4">{{ t('tasks.emptyHint') }}</p>
        <div class="flex flex-wrap items-center justify-center gap-2">
          <div class="relative" @click.stop>
            <button type="button" class="ui-btn-secondary !text-xs !px-3 !py-2 cursor-pointer" :aria-expanded="showTemplateMenu" aria-haspopup="menu" @click="toggleTemplateMenu">
              {{ t('tasks.fromTemplate') }}
            </button>
            <div
              v-if="showTemplateMenu"
              class="absolute left-1/2 -translate-x-1/2 top-full mt-1 z-20 min-w-[14rem] max-h-64 overflow-y-auto ui-dropdown shadow-[var(--sp-shadow-md)] p-1"
            >
              <button
                v-for="tpl in BUILT_IN_TEMPLATES"
                :key="tpl.id"
                type="button"
                class="w-full text-left px-3 py-2 text-xs hover:bg-[var(--sp-surface-muted)] rounded-[var(--sp-radius-sm)] cursor-pointer"
                @click="pickTemplate(tpl.id)"
              >
                <div class="font-medium">{{ t(tpl.nameKey) }}</div>
                <div class="text-[10px] text-[var(--sp-text-muted)]">{{ t(tpl.descKey) }}</div>
              </button>
            </div>
          </div>
          <button type="button" class="ui-btn-secondary !text-xs !px-3 !py-2 cursor-pointer" @click="showSharedTemplates = true">
            {{ t('sharedTemplates.title') }}
          </button>
          <button type="button" class="ui-btn-primary !text-xs !px-3 !py-2 cursor-pointer" @click="openAddBlank">
            <Plus class="w-3.5 h-3.5" /> {{ t('taskModal.addTitle') }}
          </button>
        </div>
      </div>
    </div>

    <div v-else class="flex flex-col gap-3 pb-24 lg:pb-8">
    <TaskListToolbar
      v-model:search-query="searchQuery"
      v-model:mode-filter="modeFilter"
      v-model:selected-tag="selectedTag"
      v-model:sort-by="sortBy"
      v-model:failed-only="failedOnly"
      :failed-count="failedCount"
      :all-tags="allTags"
      :all-selected="allSelected"
      :selected-count="selectedCount"
      :batch-busy="batchBusy"
      :listen-task-count="listenTaskCount"
      :has-list-filters="hasListFilters"
      :account-filter="accountFilter"
      :show-template-menu="showTemplateMenu"
      @toggle-select-all="toggleSelectAll"
      @clear-selection="clearSelection"
      @batch="runBatch"
      @toggle-template-menu="toggleTemplateMenu"
      @pick-template="pickTemplate"
      @open-shared-templates="showSharedTemplates = true"
      @open-add="openAddBlank"
      @clear-list-filters="clearListFilters"
      @clear-account-filter="clearAccountFilter"
    />

    <div v-if="filteredTasks.length === 0" class="ui-empty !py-12">
      <FilterEmptyState
        v-if="hasListFilters"
        :title="t('common.filterNoResults')"
        :hint="t('common.filterNoResultsHint')"
        :action-text="t('common.clearAllFilters')"
        @action="clearListFilters"
      />
      <p v-else class="ui-empty-desc">{{ t('common.noData') }}</p>
    </div>

    <TaskListCard
      v-for="task in sortedFilteredTasks"
      :key="task.id"
      :task="task"
      :selected="selectedTaskIds.has(task.id)"
      :clone-busy="cloneBusy"
      :cancel-busy-key="cancelBusyKey"
      :toggle-busy-key="toggleBusyKey"
      :run-busy-key="runBusyKey"
      :delete-busy-key="deleteBusyKey"
      :run-menu-open="runMenuTask === task"
      :run-menu-accounts="runMenuAccounts"
      v-bind="runCardProps(task)"
      @toggle-select="toggleSelectTask"
      @toggle-enabled="handleToggleEnabled"
      @cancel-run="handleCancelRun"
      @run="handleRun"
      @run-account="(task, acc) => doRun(task, acc)"
      @open-logs="(task, tab, acc) => openLogs(task, tab ?? null, acc)"
      @clone="openCloneModal"
      @edit="openEdit"
      @delete="handleDelete"
    />
    </div>
    
    <div class="fixed ui-safe-fab z-40 flex flex-col items-end gap-2 lg:hidden">
      <button 
        type="button"
        class="ui-fab cursor-pointer"
        :aria-label="t('taskModal.addTitle')"
        :title="t('taskModal.addTitle')"
        @click="openAddBlank"
      >
        <Plus class="w-5 h-5" />
      </button>
    </div>

    <!-- Modals -->
    <SharedTaskTemplatesModal
      :is-open="showSharedTemplates"
      @close="showSharedTemplates = false"
      @saved="loadTasks"
    />
    <AddTaskModal
      :isOpen="showAddModal"
      :template-id="addTemplateId"
      :prefer-account="preferAccountForCreate"
      @close="closeAddModal"
      @success="loadTasks"
    />
    <EditTaskModal v-if="editingTask" :isOpen="showEditModal" :task="editingTask" @close="showEditModal = false" @success="loadTasks" />
    <TaskLogsModal
      :isOpen="showLogsModal"
      :task="logsTask"
      :runAccount="logsRunAccount"
      :all-accounts="allAccounts"
      :initial-tab="logsInitialTab"
      @close="closeLogsModal"
      @rerun="handleRerunFromLogs"
      @cancel-run="handleCancelRun"
      @edit="handleEditFromLogs"
    />

    <CloneTaskModal
      :isOpen="showCloneModal"
      :source-name="cloneSource?.name || ''"
      :busy="cloneBusy"
      @close="closeCloneModal"
      @submit="submitClone"
    />
  </div>
</template>
