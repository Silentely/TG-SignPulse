<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { CheckCircle2, XCircle, AlertTriangle, Clock } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import { useAccountsStore } from '../../stores/accounts'
import { classifyAccountHealth } from '../../lib/account-list-map'
import { failureCategoryLabel as mapFailureCategoryLabel } from '../../lib/run-status'

export interface FailureBreakdownItem {
  category: string
  count: number
}

defineProps<{
  failureBreakdown: FailureBreakdownItem[]
}>()

const emit = defineEmits<{
  'open-failure-category': [category: string]
}>()

const { t } = useI18n()
const router = useRouter()
const accountsStore = useAccountsStore()

const failureCategoryLabel = (cat?: string) => mapFailureCategoryLabel(cat, t)

/** 按账号列表现有口径分类后，需要重新登录的账号 */
const reloginAccounts = computed(() => {
  const list = accountsStore?.accounts || []
  return list.filter((a) => classifyAccountHealth(a) === 'relogin')
})

/** 代理拦截、网络等临时失败：稍后重试，不引导重新登录 */
const retryAccounts = computed(() => {
  const list = accountsStore?.accounts || []
  return list.filter((a) => classifyAccountHealth(a) === 'retry')
})

/** 健康卡展示的异常账号 */
const invalidAccounts = computed(() => [...reloginAccounts.value, ...retryAccounts.value])

/** 没有账号时不展示「全部健康」，避免给出误导性结论 */
const hasAccounts = computed(() => (accountsStore.accounts || []).length > 0)

/** 统计当前健康正常连接账号数量（检测中仍视为正常） */
const connectedCount = computed(() => {
  const list = accountsStore?.accounts || []
  return list.filter((a) => {
    const health = classifyAccountHealth(a)
    return health === 'healthy' || health === 'checking'
  }).length
})
</script>

<template>
  <!-- 失败分类 + 账号健康预警 -->
  <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
    <!-- 失败分类 -->
    <div class="ui-card p-5">
      <div class="ui-section-label mb-4 flex items-center justify-between gap-2">
        <span>{{ t('dashboard.failureBreakdown') }}</span>
        <button
          type="button"
          class="text-[11px] font-medium text-[var(--sp-info-text)] hover:underline cursor-pointer normal-case tracking-normal"
          @click="router.push({ name: 'logs' })"
        >
          {{ t('dashboard.goLogs') }}
        </button>
      </div>
      <div v-if="failureBreakdown.length === 0" class="ui-empty !py-8 flex flex-col items-center gap-1.5">
        <CheckCircle2 class="w-6 h-6 text-[var(--sp-success)]" />
        <p class="ui-empty-desc !text-[var(--sp-success-text)] font-medium">{{ t('dashboard.noFailures') }}</p>
      </div>
      <div v-else class="flex flex-wrap gap-2">
        <button
          v-for="item in failureBreakdown"
          :key="item.category"
          type="button"
          class="ui-badge ui-badge-error !text-[11px] cursor-pointer hover:opacity-90 transition-opacity"
          :title="t('dashboard.openFailureInLogs')"
          @click="emit('open-failure-category', item.category)"
        >
          <AlertTriangle class="w-3 h-3 shrink-0" />
          <span>{{ failureCategoryLabel(item.category) || item.category }}: {{ item.count }}</span>
        </button>
      </div>
    </div>

    <!-- 账号健康与异常预警 -->
    <div class="ui-card p-5">
      <div class="ui-section-label mb-4 flex items-center justify-between gap-2">
        <span>{{ t('dashboard.accountHealth') }}</span>
        <button
          type="button"
          class="text-[11px] font-medium text-[var(--sp-info-text)] hover:underline cursor-pointer normal-case tracking-normal"
          @click="router.push({ name: 'accounts' })"
        >
          {{ t('dashboard.goAccounts') }}
        </button>
      </div>

      <div class="flex items-center gap-2 mb-3 text-xs flex-wrap">
        <span class="ui-badge ui-badge-success !text-[11px]">
          <CheckCircle2 class="w-3 h-3 shrink-0" />
          <span>{{ t('dashboard.healthyCount', { count: connectedCount }) }}</span>
        </span>
        <span v-if="reloginAccounts.length > 0" class="ui-badge ui-badge-error !text-[11px]">
          <XCircle class="w-3 h-3 shrink-0" />
          <span>{{ t('dashboard.invalidCount', { count: reloginAccounts.length }) }}</span>
        </span>
        <span v-if="retryAccounts.length > 0" class="ui-badge ui-badge-warn !text-[11px]">
          <Clock class="w-3 h-3 shrink-0" />
          <span>{{ t('dashboard.retryCount', { count: retryAccounts.length }) }}</span>
        </span>
      </div>

      <div v-if="!hasAccounts" class="ui-empty !py-6">
        <p class="ui-empty-desc">{{ t('accounts.empty') }}</p>
      </div>
      <div v-else-if="invalidAccounts.length === 0" class="ui-empty !py-6 flex flex-col items-center gap-1.5">
        <CheckCircle2 class="w-6 h-6 text-[var(--sp-success)]" />
        <p class="ui-empty-desc !text-[var(--sp-success-text)] font-medium">
          {{ t('dashboard.allAccountsHealthy') }}
        </p>
      </div>
      <div v-else class="space-y-2">
        <template v-if="reloginAccounts.length > 0">
          <div class="text-[11px] font-medium text-[var(--sp-danger-text)] flex items-center gap-1.5 mb-1">
            <AlertTriangle class="w-3.5 h-3.5 shrink-0" />
            <span>{{ t('dashboard.accountsNeedingRelogin') }}</span>
          </div>
          <div
            v-for="acc in reloginAccounts.slice(0, 3)"
            :key="acc.name"
            data-testid="account-health-relogin"
            class="ui-list-row flex items-center justify-between gap-2 text-xs px-2.5 py-1.5 rounded-[var(--sp-radius-sm)] border border-[var(--sp-danger)]/35 bg-[var(--sp-danger-soft)]"
          >
            <div class="flex items-center gap-2 truncate">
              <span class="w-1.5 h-1.5 rounded-full bg-[var(--sp-danger)] shrink-0" />
              <span class="font-medium text-[var(--sp-text)] truncate" :title="acc.name">{{ acc.name }}</span>
              <span v-if="acc.remark" class="text-[10px] text-[var(--sp-text-muted)] truncate">({{ acc.remark }})</span>
            </div>
            <button
              type="button"
              class="text-[11px] font-medium text-[var(--sp-danger-text)] hover:underline shrink-0 cursor-pointer"
              @click="router.push({ name: 'accounts', query: { account: acc.name } })"
            >
              {{ t('dashboard.reloginAction') }}
            </button>
          </div>
        </template>

        <template v-if="retryAccounts.length > 0">
          <div class="text-[11px] font-medium text-[var(--sp-warning-text)] flex items-center gap-1.5 mb-1">
            <Clock class="w-3.5 h-3.5 shrink-0" />
            <span>{{ t('dashboard.accountsNeedingRetry') }}</span>
          </div>
          <div
            v-for="acc in retryAccounts.slice(0, 3)"
            :key="acc.name"
            data-testid="account-health-retry"
            class="ui-list-row flex items-center justify-between gap-2 text-xs px-2.5 py-1.5 rounded-[var(--sp-radius-sm)] border border-[var(--sp-warning)]/35 bg-[var(--sp-warning-soft)]"
          >
            <div class="flex items-center gap-2 truncate">
              <span class="w-1.5 h-1.5 rounded-full bg-[var(--sp-warning)] shrink-0" />
              <span class="font-medium text-[var(--sp-text)] truncate" :title="acc.name">{{ acc.name }}</span>
              <span v-if="acc.status_message" class="text-[10px] text-[var(--sp-text-muted)] truncate" :title="acc.status_message">({{ acc.status_message }})</span>
            </div>
            <button
              type="button"
              class="text-[11px] font-medium text-[var(--sp-warning-text)] hover:underline shrink-0 cursor-pointer"
              @click="router.push({ name: 'accounts', query: { account: acc.name } })"
            >
              {{ t('dashboard.retryAction') }}
            </button>
          </div>
        </template>
      </div>
    </div>
  </div>
</template>
