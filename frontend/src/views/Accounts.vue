<script setup lang="ts">
import { ref, onMounted, onUnmounted, computed, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Play, FileText, Edit2, Trash2, Plus, QrCode, Phone, Zap, MonitorSmartphone, MessageCircle, CheckCircle2, AlertTriangle, Search, RefreshCw, RotateCcw, XCircle, X, Users } from '@lucide/vue'
import {
  fetchAccountAvatar,
} from '../lib/api'
import { getAuthToken } from '../lib/api/core'
import { useLatestResponseGuard } from '../lib/latest-response'
import { useI18n } from '../composables/useI18n'
import { useToast } from '../composables/useToast'
import { useConfirm } from '../composables/useConfirm'
import { useSearchShortcut } from '../composables/useSearchShortcut'
import { useAccountsStore } from '../stores/accounts'
import { useAccountBatchCheck } from '../composables/useAccountBatchCheck'
import type { AccountUiItem } from '../lib/types'
import { notifyApiError } from '../lib/notify'
import AccountImpactModal from '../components/accounts/AccountImpactModal.vue'
import {
  previewAccountChange,
  applyAccountChange,
  resetAccountSession,
  type AccountChangePlan,
} from '../lib/api/accounts'
import AddAccountModal from '../components/accounts/AddAccountModal.vue'
import EditAccountModal from '../components/accounts/EditAccountModal.vue'
import DeviceManagerModal from '../components/accounts/DeviceManagerModal.vue'
import OfficialMessagesModal from '../components/accounts/OfficialMessagesModal.vue'
import AccountCleanupModal from '../components/accounts/AccountCleanupModal.vue'
import PageRetry from '../components/PageRetry.vue'
import FilterEmptyState from '../components/FilterEmptyState.vue'
import { devLog } from '../lib/devLog'
import { AVATAR_FETCH_CONCURRENCY, mapPool } from '../lib/async-pool'
import { AvatarUrlCache } from '../lib/avatar-cache'
import {
  compareAccountNames,
  filterAccountsByQuery,
  mapAccountInfoToUiItem,
} from '../lib/account-list-map'

const router = useRouter()
const route = useRoute()
const { t } = useI18n()
const toast = useToast()
const confirmDialog = useConfirm()
const accountsStore = useAccountsStore()
const accounts = ref<AccountUiItem[]>([])
const pageLoading = ref(true)
// 会话内头像 URL 缓存：避免每次刷新重复请求与重复创建 ObjectURL
const avatarCache = new AvatarUrlCache()
// 卸载标记：在途头像/列表请求完成后不再写状态或创建 ObjectURL，避免 blob 泄漏
let disposed = false
const accountsGuard = useLatestResponseGuard()
interface ReloginCredentialState {
  apiId: string
  apiHash: string
  /** 已保存 Hash 所属的 API ID：用于判断 Hash 能否留空沿用 */
  savedApiId: string
  hasApiHash: boolean
  hasCustomApi: boolean
  apiHashMasked: string | null
}

const emptyReloginCredentials = (): ReloginCredentialState => ({
  apiId: '',
  apiHash: '',
  savedApiId: '',
  hasApiHash: false,
  hasCustomApi: false,
  apiHashMasked: null,
})

/** 待重登账号：编辑弹窗离场动画结束后据此打开添加弹窗 */
const pendingReloginName = ref('')
/** 待重登账号的凭据快照：登录弹窗据此回显，沿用已保存 Hash */
const pendingReloginCredentials = ref<ReloginCredentialState>(
  emptyReloginCredentials(),
)
const showAddModal = ref(false)
const showEditModal = ref(false)
const initialMethod = ref<'code' | 'qr'>('code')
const initialAccountName = ref('')
const editingAccount = ref<AccountUiItem | null>(null)
const showCleanupModal = ref(false)
const showDeviceModal = ref(false)
const deviceAccountName = ref('')
const showOfficialMessagesModal = ref(false)
const officialMessagesAccountName = ref('')
const searchQuery = ref('')
const searchInputRef = ref<HTMLInputElement | null>(null)
const loadError = ref(false)

useSearchShortcut(searchInputRef)

const filteredAccounts = computed(() =>
  filterAccountsByQuery(accounts.value, searchQuery.value),
)

const hasListFilters = computed(() => searchQuery.value.trim().length > 0)

const clearListFilters = () => {
  searchQuery.value = ''
}

/** 账号管理页为单一事实来源：每次调用都强制刷新（增删改/检测后保持一致） */
const loadAccounts = async () => {
  const token = getAuthToken()
  if (!token) return

  const seq = accountsGuard.next()
  try {
    loadError.value = false
    const list = await accountsStore.refreshAccounts()
    if (disposed || !accountsGuard.isCurrent(seq)) return
    const labels = {
      loginExpired: t('accounts.loginExpired'),
      checking: t('accounts.checking'),
    }
    const sortedList = [...list].sort((a, b) => compareAccountNames(a.name, b.name))
    accounts.value = sortedList.map((acc) => {
      const ui = mapAccountInfoToUiItem(acc, labels)
      // 复用已加载的头像 URL，未缓存项交由 loadAvatars 补充
      const cached = avatarCache.get(acc.name)
      if (cached) ui.avatarUrl = cached
      return ui
    })
    // 限流加载头像，避免账号多时并发打满连接
    void loadAvatars(accounts.value)
  } catch (e: unknown) {
    if (disposed || !accountsGuard.isCurrent(seq)) return
    devLog.error('Failed to fetch accounts', e)
    loadError.value = true
    notifyApiError(e, 'accounts.loadFailed')
  } finally {
    if (!disposed && accountsGuard.isCurrent(seq)) {
      pageLoading.value = false
    }
  }
}

const loadAvatar = async (acc: AccountUiItem) => {
  const token = getAuthToken()
  try {
    let url = avatarCache.get(acc.name)
    if (!url) {
      const blob = await fetchAccountAvatar(token, acc.name)
      if (disposed) return // 组件已卸载：不再创建 ObjectURL，避免 blob 泄漏
      url = URL.createObjectURL(blob)
      avatarCache.set(acc.name, url)
    }
    acc.avatarUrl = url
  } catch {
    // 头像下载失败/无头像：保留首字母占位，不影响列表
    devLog.info('头像加载失败，保留占位:', acc.name)
  }
}

const loadAvatars = async (list: AccountUiItem[]) => {
  await mapPool(list, AVATAR_FETCH_CONCURRENCY, async (acc) => {
    await loadAvatar(acc)
  })
}

onMounted(async () => {
  await loadAccounts()
  applyAccountQuery()
  // 刷新页面后恢复未完成的批量检测
  void resumeActiveBatchJob()
})

watch(() => [route.query.account, route.query.action] as const, () => applyAccountQuery())

onUnmounted(() => {
  disposed = true
  accountsGuard.invalidate()
  // 离开页面时统一回收会话内头像 ObjectURL，避免 blob 泄漏
  avatarCache.release()
})

const changePlan = ref<AccountChangePlan | null>(null)
const changeLoading = ref(false)
const deletingPreviewName = ref('')
const resettingSessionName = ref('')
const changeError = ref('')

const handleResetSession = async (name: string) => {
  if (resettingSessionName.value) return
  const ok = await confirmDialog.confirm({
    title: t('accounts.resetSessionConfirmTitle'),
    message: t('accounts.resetSessionConfirmMessage', { name }),
    confirmText: t('accounts.resetSession'),
    danger: true,
    onConfirm: async () => {
      resettingSessionName.value = name
      try {
        const res = await resetAccountSession(getAuthToken(), name)
        toast.success(res.message || t('accounts.resetSessionSuccess'))
        await loadAccounts()
      } finally {
        resettingSessionName.value = ''
      }
    },
  })
  if (!ok) return
}
const handleDelete = async (name: string) => {
  if (deletingPreviewName.value) return
  deletingPreviewName.value = name
  try {
    changeError.value = ''
    changePlan.value = await previewAccountChange(getAuthToken(), name, 'delete')
  } catch (e: unknown) {
    notifyApiError(e, 'accounts.deleteFailed')
  } finally {
    deletingPreviewName.value = ''
  }
}
const closeImpactModal = () => {
  changePlan.value = null
  changeError.value = ''
}
const applyDelete = async () => {
  if (!changePlan.value) return
  changeLoading.value = true
  try {
    await applyAccountChange(getAuthToken(), changePlan.value)
    changePlan.value = null
    changeError.value = ''
    toast.success(t('accounts.deleteSuccess'))
    await loadAccounts()
  } catch (e: unknown) {
    changeError.value = e instanceof Error ? e.message : String(e)
  } finally {
    changeLoading.value = false
  }
}

const {
  isCheckingAccount,
  batchChecking,
  batchJob,
  batchProgressPct,
  lastFailedAccountNames,
  handleCheck,
  handleBatchCheck,
  handleCancelBatchCheck,
  handleRecheckFailed,
  resumeActiveBatchJob,
} = useAccountBatchCheck({
  accounts,
  filteredAccounts,
  searchQuery,
  loadAccounts,
})

const openEdit = (acc: AccountUiItem) => {
  editingAccount.value = acc
  showEditModal.value = true
}

/** 仪表盘/命令面板深链：定位到指定账号编辑框，或直接打开添加账号弹窗 */
const applyAccountQuery = () => {
  if (loadError.value) return
  const action = typeof route.query.action === 'string' ? route.query.action.trim() : ''
  const q = route.query.account
  const name = typeof q === 'string' ? q.trim() : ''
  if (!name && action !== 'add') return

  const restQuery = { ...route.query }
  delete restQuery.account
  delete restQuery.action
  void router.replace({ query: restQuery })

  if (action === 'add') {
    openAddModal('code')
    return
  }
  searchQuery.value = name
  const target = accounts.value.find((item) => item.name === name)
  if (target) openEdit(target)
}

const isAccountUnhealthy = (acc: AccountUiItem) =>
  acc.status === 'error' || Boolean(acc.raw?.needs_relogin)

const startReloginFromCard = (acc: AccountUiItem) => {
  handleRelogin({
    name: acc.name,
    apiId: acc.raw?.api_id != null ? String(acc.raw.api_id) : '',
    apiHash: '',
  })
  // 若未通过 EditAccountModal 离场触发，直接在下一帧打开重登弹窗
  if (pendingReloginName.value) {
    onEditModalClosed()
  }
}

const openDevices = (name: string) => {
  deviceAccountName.value = name
  showDeviceModal.value = true
}

const openOfficialMessages = (name: string) => {
  officialMessagesAccountName.value = name
  showOfficialMessagesModal.value = true
}

const handleRelogin = (payload: {
  name: string
  apiId: string
  apiHash: string
}) => {
  const raw = accounts.value.find((item) => item.name === payload.name)?.raw
  pendingReloginCredentials.value = {
    // 优先回显编辑弹窗中尚未保存的输入，其次使用账号已保存的 API ID
    apiId:
      payload.apiId.trim() ||
      (raw?.api_id != null ? String(raw.api_id) : ''),
    apiHash: payload.apiHash.trim(),
    savedApiId: raw?.api_id != null ? String(raw.api_id) : '',
    hasApiHash: !!raw?.has_api_hash,
    hasCustomApi: !!raw?.use_custom_api,
    apiHashMasked: raw?.api_hash_masked || null,
  }
  showEditModal.value = false
  // 不立刻打开添加弹窗：等编辑弹窗离场动画结束再由 onEditModalClosed 接续，
  // 避免两层弹窗短暂重叠、焦点恢复与自动聚焦互相抢占
  pendingReloginName.value = payload.name
}

const onEditModalClosed = () => {
  if (!pendingReloginName.value) return
  initialAccountName.value = pendingReloginName.value
  initialMethod.value = 'code'
  pendingReloginName.value = ''
  showAddModal.value = true
}

const openAddModal = (method: 'code' | 'qr') => {
  initialAccountName.value = ''
  pendingReloginCredentials.value = emptyReloginCredentials()
  initialMethod.value = method
  showAddModal.value = true
}

const goLogs = (name: string) => {
  router.push({ name: 'logs', query: { account: name } })
}

const goTasks = (name: string) => {
  router.push({ name: 'tasks', query: { account: name } })
}
</script>

<template>
  <div class="relative min-h-[80vh]">
    <!-- Page Loading skeleton -->
    <div v-if="pageLoading" class="space-y-4" aria-busy="true">
      <div class="ui-card p-3 flex justify-between">
        <div class="ui-skeleton h-4 w-24" />
        <div class="ui-skeleton h-8 w-28" />
      </div>
      <div class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4 gap-4">
        <div v-for="i in 4" :key="i" class="ui-card p-5 space-y-4">
          <div class="flex items-center gap-3">
            <div class="ui-skeleton w-10 h-10 shrink-0 rounded-[var(--sp-radius)]" />
            <div class="flex-1 space-y-2">
              <div class="ui-skeleton h-3.5 w-24" />
              <div class="ui-skeleton h-3 w-16" />
            </div>
          </div>
          <div class="ui-skeleton h-10 w-full" />
        </div>
      </div>
    </div>

    <!-- 加载失败（空列表时也要能重试，不能误显示 empty） -->
    <div v-else-if="loadError" class="space-y-4">
      <PageRetry
        :message="t('accounts.loadFailed')"
        :loading="pageLoading"
        @retry="pageLoading = true; loadAccounts().then(() => applyAccountQuery())"
      />
    </div>

    <!-- Empty State -->
    <div v-else-if="accounts.length === 0" class="ui-empty">
      <div class="ui-empty-icon">
        <Users class="w-8 h-8" />
      </div>
      <p class="ui-empty-title">{{ t('accounts.empty') }}</p>
      <p class="ui-empty-desc mb-4">{{ t('accounts.emptyHint') }}</p>
      <div class="flex flex-wrap items-center justify-center gap-2">
        <button type="button" class="ui-btn-primary !text-xs !px-3 !py-2 cursor-pointer" @click="openAddModal('code')">
          <Phone class="w-3.5 h-3.5" /> {{ t('accounts.codeLogin') }}
        </button>
        <button type="button" class="ui-btn-secondary !text-xs !px-3 !py-2 cursor-pointer" @click="openAddModal('qr')">
          <QrCode class="w-3.5 h-3.5" /> {{ t('accounts.qrLogin') }}
        </button>
      </div>
    </div>

    <div v-else class="space-y-4 pb-20">
      <div class="ui-card flex flex-col sm:flex-row sm:items-center gap-3 p-3">
        <div class="text-xs text-[var(--sp-text-muted)] shrink-0">
          {{ t('accounts.total') }}：<span class="font-mono text-[var(--sp-text)] font-semibold">{{ filteredAccounts.length }}</span>
          <span v-if="searchQuery.trim()" class="text-[var(--sp-text-muted)]"> / {{ accounts.length }}</span>
        </div>
        <div class="relative flex-1 min-w-0 max-w-md">
          <Search class="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-[var(--sp-text-muted)] pointer-events-none" />
          <input
            ref="searchInputRef"
            v-model="searchQuery"
            type="search"
            class="ui-input !pl-8 !h-9 !text-xs"
            :class="searchQuery.trim() ? '!pr-8' : ''"
            :placeholder="t('common.searchPlaceholder')"
            :aria-label="t('common.search')"
          >
          <button
            v-if="searchQuery.trim()"
            type="button"
            class="absolute right-2 top-1/2 -translate-y-1/2 p-0.5 text-[var(--sp-text-muted)] hover:text-[var(--sp-text-secondary)] rounded-[var(--sp-radius-sm)] cursor-pointer"
            :title="t('common.clearFilters')"
            :aria-label="t('common.clearFilters')"
            @click="clearListFilters"
          >
            <X class="w-3.5 h-3.5" />
          </button>
        </div>
        <div class="flex flex-wrap items-center gap-2 shrink-0">
          <button type="button" class="ui-btn-secondary !px-3 !py-2 !text-xs" @click="showCleanupModal = true">{{ t('accounts.cleanup.title') }}</button>
          <div
            v-if="batchChecking && batchJob"
            class="flex flex-col items-end gap-0.5 min-w-0 sm:min-w-[7rem]"
          >
            <span class="text-[11px] font-mono text-[var(--sp-info-text)] whitespace-nowrap">
              {{ t('accounts.batchCheckProgress', {
                done: batchJob.progress?.done ?? 0,
                total: batchJob.progress?.total ?? accounts.length,
              }) }}
              <template v-if="(batchJob.progress?.ok ?? 0) + (batchJob.progress?.fail ?? 0) > 0">
                · {{ t('accounts.batchCheckOkFail', {
                  ok: batchJob.progress?.ok ?? 0,
                  fail: batchJob.progress?.fail ?? 0,
                }) }}
              </template>
            </span>
            <div
              class="hidden sm:block w-full h-1.5 rounded-full bg-[var(--sp-accent-soft)] overflow-hidden"
              role="progressbar"
              :aria-valuenow="batchProgressPct"
              aria-valuemin="0"
              aria-valuemax="100"
              :aria-label="t('accounts.batchCheckProgress', {
                done: batchJob.progress?.done ?? 0,
                total: batchJob.progress?.total ?? accounts.length,
              })"
            >
              <div
                class="h-full bg-[var(--sp-accent)] transition-all duration-300"
                :style="{ width: `${batchProgressPct}%` }"
                aria-hidden="true"
              />
            </div>
          </div>
          <button
            v-if="batchChecking && batchJob?.job_id"
            type="button"
            class="ui-btn-secondary !px-3 !py-2 !text-xs inline-flex items-center gap-1 cursor-pointer"
            @click="handleCancelBatchCheck"
          >
            <XCircle class="w-3.5 h-3.5" />
            {{ t('accounts.batchCheckCancel') }}
          </button>
          <button
            v-if="!batchChecking && lastFailedAccountNames.length > 0"
            type="button"
            class="ui-btn-secondary !px-3 !py-2 !text-xs inline-flex items-center gap-1 cursor-pointer"
            :title="t('accounts.batchRecheckFailedHint')"
            @click="handleRecheckFailed"
          >
            <RefreshCw class="w-3.5 h-3.5" />
            {{ t('accounts.batchRecheckFailed') }}
            <span class="font-mono opacity-80">({{ lastFailedAccountNames.length }})</span>
          </button>
          <button
            type="button"
            class="ui-btn-secondary !px-3 !py-2 !text-xs inline-flex items-center gap-1 cursor-pointer"
            :disabled="batchChecking"
            :title="batchChecking ? t('accounts.batchChecking') : undefined"
            @click="handleBatchCheck"
          >
            <span v-if="batchChecking" class="ui-spinner !w-3.5 !h-3.5 !border-2" />
            <CheckCircle2 v-else class="w-3.5 h-3.5" />
            {{ batchChecking ? t('accounts.batchChecking') : t('accounts.batchCheck') }}
          </button>
          <button
            type="button"
            class="ui-btn-primary hidden sm:inline-flex !px-3 !py-2 !text-xs items-center gap-1 cursor-pointer"
            @click="openAddModal('code')"
          >
            <Plus class="w-3.5 h-3.5" />
            {{ t('accounts.addAccount') }}
          </button>
        </div>
      </div>
      <div v-if="filteredAccounts.length === 0" class="ui-empty !py-12">
        <FilterEmptyState
          v-if="accounts.length > 0 && hasListFilters"
          :title="t('common.filterNoResults')"
          :hint="t('common.filterNoResultsHint')"
          :action-text="t('common.clearFilters')"
          @action="clearListFilters"
        />
        <p v-else class="ui-empty-desc">{{ t('common.noData') }}</p>
      </div>
      <div v-else class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4 gap-4">
    <div
      v-for="acc in filteredAccounts" :key="acc.id"
      class="ui-card ui-card-hover ui-contain-account group relative flex flex-col p-5"
      :class="{
        '!border-l-2 !border-l-[var(--sp-danger)]': acc.status === 'error',
        '!border-l-2 !border-l-[var(--sp-warning)]': acc.status === 'empty',
      }"
    >
      <div class="flex justify-between items-start mb-4 gap-2">
        <div class="flex items-start gap-3 truncate max-w-[65%]">
          <div class="w-10 h-10 shrink-0 bg-[var(--sp-surface-muted)] rounded-[var(--sp-radius)] flex items-center justify-center text-xs text-[var(--sp-text-secondary)] font-mono font-medium border border-[var(--sp-border)] overflow-hidden">
            <img
              v-if="acc.avatarUrl"
              :src="acc.avatarUrl"
              :alt="acc.name"
              class="w-full h-full object-cover"
              loading="lazy"
              decoding="async"
            />
            <span v-else>{{ acc.name.substring(0, 2) }}</span>
          </div>
          <div class="truncate">
            <div class="text-sm font-medium text-[var(--sp-text)] truncate" :title="acc.name">{{ acc.name }}</div>
            <div v-if="acc.remark" class="text-xs text-[var(--sp-text-muted)] mt-0.5 font-mono truncate" :title="acc.remark">{{ acc.remark }}</div>
          </div>
        </div>

        <!-- Status Indicator（图标+文字+颜色三重编码） -->
        <div class="flex items-center gap-2 shrink-0 max-w-[45%]">
          <span
            class="ui-badge max-w-full"
            :class="{
              'ui-badge-success': acc.status === 'active',
              'ui-badge-warn': acc.status === 'empty',
              'ui-badge-error': acc.status === 'error',
            }"
            :title="acc.message || (acc.status === 'active' ? t('accounts.statusOk') : '')"
          >
            <CheckCircle2 v-if="acc.status === 'active'" class="w-3 h-3 shrink-0" />
            <AlertTriangle v-else-if="acc.status === 'empty'" class="w-3 h-3 shrink-0" />
            <XCircle v-else class="w-3 h-3 shrink-0" />
            <span class="truncate">
              {{ acc.status === 'active' ? t('accounts.statusOk') : (acc.message || t('accounts.statusUnknown')) }}
            </span>
          </span>
        </div>
      </div>

      <!-- 会话异常直达重登提示 -->
      <button
        v-if="isAccountUnhealthy(acc)"
        type="button"
        class="mb-3 w-full flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-[var(--sp-radius)] border border-[var(--sp-danger)]/30 bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)] text-xs font-medium hover:bg-[var(--sp-danger)]/15 transition-colors cursor-pointer"
        @click="startReloginFromCard(acc)"
      >
        <span class="truncate">{{ acc.message || t('accounts.reloginNeededHint') }}</span>
        <span class="shrink-0 font-semibold underline">{{ t('accounts.reloginNow') }}</span>
      </button>

      <!-- Actions：分两行规整排布，保留全部 7 项高频操作零折叠直达 -->
      <div class="mt-auto pt-3 border-t border-[var(--sp-border)] space-y-1">
        <div class="grid grid-cols-4 gap-1">
          <button type="button" class="ui-row-action ui-row-action--stack" :disabled="batchChecking || isCheckingAccount(acc.name)" :title="t('accounts.checkStatus')" @click="handleCheck(acc.name)">
            <span v-if="isCheckingAccount(acc.name)" class="ui-spinner !w-3.5 !h-3.5 !border-2" />
            <Play v-else class="w-3.5 h-3.5" />
            <span>{{ t('accounts.check') }}</span>
          </button>
          <button type="button" class="ui-row-action ui-row-action--stack" :title="t('accounts.viewTasks')" @click="goTasks(acc.name)">
            <Zap class="w-3.5 h-3.5" />
            <span>{{ t('accounts.tasks') }}</span>
          </button>
          <button type="button" class="ui-row-action ui-row-action--stack" :title="t('accounts.viewLogs')" @click="goLogs(acc.name)">
            <FileText class="w-3.5 h-3.5" />
            <span>{{ t('accounts.logs') }}</span>
          </button>
          <button type="button" class="ui-row-action ui-row-action--stack" :title="t('accounts.edit')" @click="openEdit(acc)">
            <Edit2 class="w-3.5 h-3.5" />
            <span>{{ t('accounts.editBtn') }}</span>
          </button>
        </div>
        <div class="grid grid-cols-4 gap-1 pt-1 border-t border-[var(--sp-border-subtle)]">
          <button type="button" class="ui-row-action ui-row-action--stack" :title="t('accounts.devices')" @click="openDevices(acc.name)">
            <MonitorSmartphone class="w-3.5 h-3.5" />
            <span>{{ t('accounts.devicesShort') }}</span>
          </button>
          <button type="button" class="ui-row-action ui-row-action--stack" :title="t('accounts.officialMessages')" @click="openOfficialMessages(acc.name)">
            <MessageCircle class="w-3.5 h-3.5" />
            <span>{{ t('accounts.officialMessagesShort') }}</span>
          </button>
          <button
            type="button"
            class="ui-row-action ui-row-action--stack"
            :disabled="resettingSessionName === acc.name"
            :title="t('accounts.resetSession')"
            @click="handleResetSession(acc.name)"
          >
            <span v-if="resettingSessionName === acc.name" class="ui-spinner !w-3.5 !h-3.5 !border-2" />
            <RotateCcw v-else class="w-3.5 h-3.5" />
            <span>{{ t('accounts.resetSessionShort') }}</span>
          </button>
          <button
            type="button"
            class="ui-row-action ui-row-action--stack ui-row-action--danger"
            :disabled="deletingPreviewName === acc.name"
            :title="t('accounts.deleteBtn')"
            @click="handleDelete(acc.name)"
          >
            <span v-if="deletingPreviewName === acc.name" class="ui-spinner !w-3.5 !h-3.5 !border-2" />
            <Trash2 v-else class="w-3.5 h-3.5" />
            <span>{{ t('accounts.deleteBtn') }}</span>
          </button>
        </div>
      </div>
    </div>
    </div>
    </div>

    <!-- FAB for Adding Account (Mobile) -->
    <div class="fixed ui-safe-fab z-40 flex flex-col items-end gap-2 sm:hidden">
      <button 
        type="button"
        class="ui-fab cursor-pointer"
        :aria-label="t('accounts.addAccount')"
        :title="t('accounts.addAccount')"
        @click="openAddModal('code')"
      >
        <Plus class="w-5 h-5" />
      </button>
    </div>

    <!-- Modals -->
    <AccountCleanupModal :is-open="showCleanupModal" :account-names="accounts.map(account => account.name)" @close="showCleanupModal = false" />
    <AccountImpactModal :isOpen="!!changePlan" :plan="changePlan" :loading="changeLoading" :error="changeError" @close="closeImpactModal" @apply="applyDelete" />
    <AddAccountModal
      :isOpen="showAddModal"
      :initialMethod="initialMethod"
      :initialAccountName="initialAccountName"
      :relogin-mode="!!initialAccountName"
      :initial-api-id="pendingReloginCredentials.apiId"
      :initial-api-hash="pendingReloginCredentials.apiHash"
      :saved-api-id="pendingReloginCredentials.savedApiId"
      :initial-has-api-hash="pendingReloginCredentials.hasApiHash"
      :initial-api-hash-masked="pendingReloginCredentials.apiHashMasked"
      :initial-has-custom-api="pendingReloginCredentials.hasCustomApi"
      @close="showAddModal = false"
      @success="loadAccounts"
    />
    <EditAccountModal v-if="editingAccount" :isOpen="showEditModal" :account="editingAccount" @close="showEditModal = false" @closed="onEditModalClosed" @success="loadAccounts" @relogin="handleRelogin" />
    <DeviceManagerModal :isOpen="showDeviceModal" :accountName="deviceAccountName" @close="showDeviceModal = false" />
    <OfficialMessagesModal :isOpen="showOfficialMessagesModal" :accountName="officialMessagesAccountName" @close="showOfficialMessagesModal = false" />
  </div>
</template>
