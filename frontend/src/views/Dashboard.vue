<script setup lang="ts">
import { useRouter } from 'vue-router'
import type { ActiveRunSummary } from '../lib/api'
import type { DashboardLog } from '../lib/types'
import { useDashboardData } from '../composables/useDashboardData'
import DashboardTrendsChart from '../components/dashboard/DashboardTrendsChart.vue'
import DashboardStatsCards from '../components/dashboard/DashboardStatsCards.vue'
import DashboardQuickActionsSection from '../components/dashboard/DashboardQuickActionsSection.vue'
import DashboardRecentRunsCard from '../components/dashboard/DashboardRecentRunsCard.vue'
import DashboardUpcomingScheduleCard from '../components/dashboard/DashboardUpcomingScheduleCard.vue'
import DashboardHealthAlertsCard from '../components/dashboard/DashboardHealthAlertsCard.vue'
import DashboardRecentLogsCard from '../components/dashboard/DashboardRecentLogsCard.vue'

const router = useRouter()

const {
  pageLoading,
  partialLoad,
  refreshing,
  liveConnected,
  stats,
  logs,
  upcomingJobs,
  scheduleMeta,
  activeRuns,
  failureBreakdown,
  jevStatus,
  formatTime,
  reload: reloadData,
} = useDashboardData()

/** 跳转到日志页并按账号筛选，附带任务/时间/失败分类以便自动打开详情 */
const goToLogs = (log: DashboardLog) => {
  router.push({
    name: 'logs',
    query: {
      account: log.account && log.account !== '-' ? log.account : undefined,
      task: log.task && log.task !== '-' ? log.task : undefined,
      at: log.created_at || undefined,
      category:
        log.status === 'error' && log.failure_category
          ? log.failure_category
          : undefined,
    },
  })
}

const openActiveRun = (run: ActiveRunSummary) => {
  router.push({
    name: 'tasks',
    query: {
      account: run.account_name || undefined,
      task: run.task_name || undefined,
    },
  })
}

const openFailureCategory = (category: string) => {
  if (category === 'session_invalid') {
    router.push({ name: 'accounts' })
    return
  }
  router.push({
    name: 'logs',
    query: { category: category || undefined },
  })
}
</script>

<template>
  <div class="space-y-6 max-w-7xl mx-auto">
    <!-- Page Loading skeleton（与一体化状态条 + 8:4 + 7:5 布局对齐） -->
    <div v-if="pageLoading" class="space-y-6" aria-busy="true" aria-live="polite">
      <div class="sp-telemetry-strip grid grid-cols-2 lg:grid-cols-4 gap-px !bg-[var(--sp-border)]">
        <div v-for="i in 4" :key="i" class="sp-telemetry-cell px-4 sm:px-5 py-4 min-h-[88px] space-y-3">
          <div class="ui-skeleton h-3 w-16" />
          <div class="ui-skeleton h-7 w-20" />
        </div>
      </div>
      <div class="grid grid-cols-1 xl:grid-cols-12 gap-4">
        <div class="xl:col-span-8 ui-card p-5 space-y-4 min-h-[260px]">
          <div class="flex items-center justify-between">
            <div class="ui-skeleton h-4 w-36" />
            <div class="ui-skeleton h-7 w-24" />
          </div>
          <div class="ui-skeleton h-40 w-full" />
        </div>
        <div class="xl:col-span-4 ui-card p-5 space-y-3 min-h-[260px]">
          <div class="ui-skeleton h-4 w-24" />
          <div class="grid grid-cols-2 gap-2.5">
            <div v-for="i in 4" :key="i" class="ui-skeleton h-12 w-full" />
          </div>
          <div class="ui-skeleton h-14 w-full" />
        </div>
      </div>
      <div class="grid grid-cols-1 lg:grid-cols-2 xl:grid-cols-12 gap-4">
        <div class="xl:col-span-7 ui-card p-5 space-y-3 min-h-[180px]">
          <div class="ui-skeleton h-4 w-32" />
          <div v-for="i in 4" :key="i" class="ui-skeleton h-7 w-full" />
        </div>
        <div class="xl:col-span-5 ui-card p-5 space-y-3 min-h-[180px]">
          <div class="ui-skeleton h-4 w-28" />
          <div v-for="i in 4" :key="i" class="ui-skeleton h-7 w-full" />
        </div>
      </div>
    </div>

    <template v-else>
      <DashboardStatsCards
        :stats="stats"
        :refreshing="refreshing"
        :jev-status="jevStatus"
      />

      <!-- 非对称 8:4 遥测趋势 + 调度中枢与 Runbook 诊断 -->
      <div class="grid grid-cols-1 xl:grid-cols-12 gap-4 items-stretch">
        <div class="xl:col-span-8">
          <DashboardTrendsChart class="h-full" />
        </div>
        <div class="xl:col-span-4">
          <DashboardQuickActionsSection
            :jev-status="jevStatus"
            :active-runs="activeRuns"
            :logs="logs"
          />
        </div>
      </div>

      <!-- 非对称 7:5 运行状态与最近执行 + 即将执行签到队列（1024px 紧凑桌面端 50/50 避免截断） -->
      <div class="grid grid-cols-1 lg:grid-cols-2 xl:grid-cols-12 gap-4">
        <div class="xl:col-span-7 min-w-0">
          <DashboardRecentRunsCard
            class="h-full"
            :active-runs="activeRuns"
            :logs="logs"
            @open-active-run="openActiveRun"
            @open-log="goToLogs"
          />
        </div>
        <div class="xl:col-span-5 min-w-0">
          <DashboardUpcomingScheduleCard
            class="h-full"
            :upcoming-jobs="upcomingJobs"
            :schedule-meta="scheduleMeta"
          />
        </div>
      </div>

      <DashboardHealthAlertsCard
        :failure-breakdown="failureBreakdown"
        @open-failure-category="openFailureCategory"
      />

      <DashboardRecentLogsCard
        :logs="logs"
        :live-connected="liveConnected"
        :partial-load="partialLoad"
        :format-time="formatTime"
        @reload="reloadData"
        @open-log="goToLogs"
        @open-failure-category="openFailureCategory"
      />
    </template>
  </div>
</template>
