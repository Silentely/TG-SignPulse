<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { Users, Zap, ShieldAlert, CheckCircle2, AlertTriangle } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import type { JevDashboardStatus } from '../../lib/api/semantic'
import MotionNumber from '../motion/MotionNumber.vue'

export interface DashboardStatItem {
  key: string
  hintKey: string
  value: string
}

const parseStatValue = (raw: string): { num: number; suffix?: string } | null => {
  const trimmed = raw.trim()
  const ratioMatch = trimmed.match(/^(\d+(?:\.\d+)?)\s*(\/\s*\d+)$/)
  if (ratioMatch) {
    return { num: Number(ratioMatch[1]), suffix: ratioMatch[2].replace(/\s+/g, '') }
  }
  if (/^-?\d+(?:\.\d+)?$/.test(trimmed)) {
    return { num: Number(trimmed) }
  }
  return null
}

const props = defineProps<{
  stats: DashboardStatItem[]
  refreshing: boolean
  jevStatus: JevDashboardStatus
}>()

const displayStats = computed(() => props.stats.map((stat) => ({
  ...stat,
  numericValue: parseStatValue(stat.value),
})))

const { t } = useI18n()
const router = useRouter()
</script>

<template>
  <!-- JEV 熔断警报横幅（仅在 open / half_open 时显式警示） -->
  <div
    v-if="jevStatus.enabled && (jevStatus.breakerState === 'open' || jevStatus.breakerState === 'half_open')"
    data-testid="jev-breaker-alert"
    class="rounded-[var(--sp-radius-md)] border border-[var(--sp-danger)]/40 bg-[var(--sp-danger-soft)] p-4 flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3 text-[var(--sp-text)]"
  >
    <div class="flex items-center gap-2.5">
      <span class="p-1.5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-danger)]/15 text-[var(--sp-danger-text)] shrink-0">
        <ShieldAlert class="w-4 h-4" />
      </span>
      <div class="text-xs sm:text-sm">
        <span class="font-medium text-[var(--sp-danger-text)]">{{ t('dashboard.jevBreakerTitle') }}</span>
        <span class="text-[var(--sp-text-secondary)] ml-1.5">
          {{ t('dashboard.jevBreakerDesc', { count: jevStatus.consecutiveFailures }) }}
        </span>
      </div>
    </div>
    <button
      type="button"
      class="text-xs font-medium px-3 py-1.5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-danger)] hover:opacity-90 text-[var(--sp-accent-fg)] transition-opacity cursor-pointer shrink-0"
      @click="router.push({ name: 'settings', query: { section: 'jev' } })"
    >
      {{ t('dashboard.jevCheckSettings') }}
    </button>
  </div>

  <!-- 标志性遥测状态条：一体化高密度仪表栏（替代四个孤立 KPI 卡片） -->
  <div class="sp-telemetry-strip grid grid-cols-2 lg:grid-cols-4 gap-px !bg-[var(--sp-border)]">
    <button
      v-for="stat in displayStats"
      :key="stat.key"
      type="button"
      class="sp-telemetry-cell px-4 sm:px-5 py-4 flex flex-col justify-between min-h-[88px] text-left cursor-pointer focus-visible:z-10"
      :style="{
        '--sp-stat-accent':
          stat.key === 'dashboard.activeAccounts' ? 'var(--sp-accent)'
          : stat.key === 'dashboard.totalTasks' ? 'var(--sp-link)'
          : stat.key === 'dashboard.recentSuccess' ? 'var(--sp-success)'
          : 'var(--sp-danger)'
      }"
      @click="router.push(
        stat.key === 'dashboard.totalTasks'
          ? { name: 'tasks' }
          : stat.key === 'dashboard.activeAccounts'
            ? { name: 'accounts' }
            : stat.key === 'dashboard.recentSuccess'
              ? { name: 'logs', query: { status: 'success' } }
              : { name: 'logs', query: { status: 'error' } }
      )"
    >
      <div class="flex items-center justify-between gap-2">
        <span class="ui-section-label font-mono">{{ t(stat.key) }}</span>
        <Users v-if="stat.key === 'dashboard.activeAccounts'" class="w-3.5 h-3.5 text-[var(--sp-accent-text)] opacity-85 shrink-0" />
        <Zap v-else-if="stat.key === 'dashboard.totalTasks'" class="w-3.5 h-3.5 text-[var(--sp-link)] opacity-85 shrink-0" />
        <CheckCircle2 v-else-if="stat.key === 'dashboard.recentSuccess'" class="w-3.5 h-3.5 text-[var(--sp-success)] opacity-85 shrink-0" />
        <AlertTriangle v-else class="w-3.5 h-3.5 text-[var(--sp-danger)] opacity-85 shrink-0" />
      </div>
      <span
        class="text-2xl sm:text-[28px] font-mono font-semibold sp-tabular text-[var(--sp-text)] mt-2.5 tracking-tight leading-none transition-opacity duration-300"
        :class="refreshing ? 'opacity-50' : 'opacity-100'"
        :title="t(stat.hintKey)"
      >
        <MotionNumber
          v-if="stat.numericValue"
          :value="stat.numericValue.num"
          :suffix="stat.numericValue.suffix"
        />
        <template v-else>{{ stat.value }}</template>
      </span>
    </button>
  </div>
</template>
