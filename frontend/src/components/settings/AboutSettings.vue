<script setup lang="ts">
/**
 * 关于 / 版本信息区块：版本号、Git SHA、构建时间、Python 运行时、运行状态、更新检查。
 * 父组件 Settings.vue 持有版本数据并实现检查更新逻辑；本组件仅负责展示与触发刷新。
 */
import { computed } from 'vue'
import { Info, RefreshCw, ExternalLink } from 'lucide-vue-next'
import { useI18n } from '../../composables/useI18n'
import type { AppVersionInfo, RuntimeStatus, MemoryStatsResponse } from '../../lib/api'
import { formatMemoryRssFromStats } from '../../lib/memory-format'
import { formatDateTime } from '../../lib/datetime'

type VersionBannerKind = 'update' | 'latest' | 'error' | 'info'
interface VersionBanner {
  kind: VersionBannerKind
  text: string
  url?: string | null
}

const props = defineProps<{
  appVersion: AppVersionInfo | null
  runtimeStatus: RuntimeStatus | null
  memoryStats: MemoryStatsResponse | null
  versionBanner: VersionBanner | null
  versionLoading?: boolean
  checkLoading?: boolean
}>()

const emit = defineEmits<{
  (e: 'check-update'): void
}>()

const { t } = useI18n()

const shortSha = (sha?: string) => {
  if (!sha) return t('settings.unknownValue')
  return sha.length > 12 ? sha.slice(0, 12) : sha
}

const formatMemoryRss = () => {
  return formatMemoryRssFromStats(
    props.memoryStats?.stats,
    t('settings.unknownValue'),
  )
}

const formatUptime = (seconds?: number) => {
  if (seconds === undefined || seconds === null || seconds < 0) return t('settings.unknownValue')
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m`
  const hours = Math.floor(seconds / 3600)
  const remMinutes = minutes % 60
  if (hours < 24) return `${hours}h ${remMinutes}m`
  const days = Math.floor(seconds / 86400)
  const remHours = hours % 24
  return `${days}d ${remHours}h`
}

const memoryHealthText = computed(() => {
  if (!props.memoryStats?.available) return t('settings.unknownValue')
  if (props.memoryStats.stats?.in_alert) return t('settings.memoryInAlert')
  return props.memoryStats.stats?.gc_enabled ? t('settings.gcActive') : t('settings.gcInactive')
})

const formatEngineSource = (source?: string) => {
  if (source === 'task') return t('settings.engineSourceTask')
  if (source === 'settings') return t('settings.engineSourceSettings')
  if (source === 'env') return t('settings.engineSourceEnv')
  if (source === 'canary') return t('settings.engineSourceCanary')
  return t('settings.engineSourceDefault')
}
</script>

<template>
  <section class="ui-card p-6">
    <div class="mb-6 border-b border-[var(--sp-border)] pb-3 flex items-start justify-between gap-3">
      <div class="flex items-start gap-3 min-w-0">
        <span class="ui-section-icon" aria-hidden="true"><Info class="w-3.5 h-3.5" /></span>
        <div class="min-w-0">
          <h2 class="text-base font-medium text-[var(--sp-text)] font-semibold">{{ t('settings.aboutTitle') }}</h2>
          <p class="text-[10px] text-[var(--sp-text-muted)] mt-1">{{ t('settings.aboutDesc') }}</p>
        </div>
      </div>
      <button
        type="button"
        class="ui-btn-secondary shrink-0 !px-3 !py-1 !text-xs inline-flex items-center gap-1.5"
        :disabled="checkLoading || versionLoading || !appVersion"
        @click="emit('check-update')"
      >
        <RefreshCw class="w-3.5 h-3.5" :class="checkLoading ? 'animate-spin' : ''" />
        {{ checkLoading ? t('settings.checkingUpdate') : t('settings.checkUpdate') }}
      </button>
    </div>

    <div class="space-y-4">
      <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
        <!-- 版本与构建信息 (7项) -->
        <div
          v-if="appVersion"
          class="p-3 border border-[var(--sp-border)] rounded-[var(--sp-radius-sm)] bg-[var(--sp-surface-muted)] text-xs space-y-1.5 font-mono"
        >
          <div class="font-medium font-sans text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)] mb-1">{{ t('settings.versionBuildTitle') }}</div>
          <div class="text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.appName') }}:</span>
            <span class="ml-1 text-[var(--sp-text)] font-semibold font-medium">{{ appVersion.app_name || 'TG-SignPulse' }}</span>
          </div>
          <div class="text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.currentVersion') }}:</span>
            <span class="ml-1 text-[var(--sp-text)] font-semibold font-medium">v{{ appVersion.version }}</span>
          </div>
          <div class="text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.osPlatform') }}:</span>
            <span class="ml-1">{{ appVersion.os_platform || t('settings.unknownValue') }}</span>
          </div>
          <div class="text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.gitSha') }}:</span>
            <span class="ml-1">{{ shortSha(appVersion.git_sha) }}</span>
          </div>
          <div class="text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.gitBranch') }}:</span>
            <span class="ml-1">{{ appVersion.git_branch || t('settings.unknownValue') }}</span>
          </div>
          <div class="text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.buildTime') }}:</span>
            <span class="ml-1">{{ appVersion.build_time ? formatDateTime(appVersion.build_time) : t('settings.unknownValue') }}</span>
          </div>
          <div class="text-[var(--sp-text-secondary)] dark:text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.pythonRuntime') }}:</span>
            <span class="ml-1">{{ appVersion.python }}</span>
          </div>
        </div>
        <p v-else-if="versionLoading" class="text-xs text-[var(--sp-text-muted)]">{{ t('common.processing') }}</p>

        <!-- 运行状态 (7项) -->
        <div v-if="runtimeStatus" class="p-3.5 border border-[var(--sp-border)] rounded-[var(--sp-radius)] bg-[var(--sp-surface-muted)] text-xs space-y-1.5">
          <div class="font-medium text-[var(--sp-text)] mb-1">{{ t('settings.runtimeStatus') }}</div>
          <div class="text-[var(--sp-text-secondary)] flex items-center gap-1.5">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.serviceStatus') }}:</span>
            <span class="inline-flex items-center gap-1 font-medium" :class="runtimeStatus.ready ? 'text-[var(--sp-success-text)]' : 'text-[var(--sp-warning-text)]'">
              <span class="w-1.5 h-1.5 rounded-full" :class="runtimeStatus.ready ? 'bg-[var(--sp-success)]' : 'bg-[var(--sp-warning)]'"></span>
              {{ runtimeStatus.ready ? t('settings.serviceReady') : t('settings.serviceNotReady') }}
            </span>
          </div>
          <div class="text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.uptime') }}:</span>
            <span class="ml-1 font-medium text-[var(--sp-text)]">{{ formatUptime(runtimeStatus.uptime_seconds) }}</span>
          </div>
          <div class="text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.schedulerRole') }}:</span>
            <span class="ml-1 font-medium" :class="runtimeStatus.scheduler_lock_held ? 'text-[var(--sp-success-text)]' : 'text-[var(--sp-info-text)]'">
              {{ runtimeStatus.scheduler_lock_held ? t('settings.rolePrimary') : t('settings.roleReplica') }}
            </span>
          </div>
          <div class="text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.schedulerLock') }}:</span>
            <span class="ml-1" :class="runtimeStatus.scheduler_lock_held ? 'text-[var(--sp-success-text)]' : 'text-[var(--sp-warning-text)]'">
              {{ runtimeStatus.scheduler_lock_held ? t('settings.lockHeld') : t('settings.lockNotHeld') }}
            </span>
          </div>
          <div class="text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.dbLabel') }}:</span>
            <span class="ml-1">{{ runtimeStatus.database_is_sqlite ? t('settings.dbSqlite') : t('settings.dbExternal') }}</span>
            <span v-if="runtimeStatus.monitor_shard"> · {{ t('settings.monitorShard', { shard: runtimeStatus.monitor_shard }) }}</span>
            <span v-if="runtimeStatus.monitor_allowlist" class="text-[10px] text-[var(--sp-text-muted)]"> ({{ runtimeStatus.monitor_allowlist }})</span>
          </div>
          <div class="text-[var(--sp-text-secondary)] flex items-center gap-1.5 flex-wrap">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.memoryRss') }}:</span>
            <span class="ml-1 font-medium" :class="memoryStats?.stats?.in_alert ? 'text-[var(--sp-danger-text)] font-semibold' : 'text-[var(--sp-text-secondary)]'">
              {{ formatMemoryRss() }}
            </span>
            <span v-if="memoryStats?.stats?.threshold_mb" class="text-[10px] text-[var(--sp-text-muted)]">
              ({{ t('settings.memoryThreshold') }} {{ memoryStats.stats.threshold_mb }} MB)
            </span>
            <span v-if="memoryStats?.stats?.in_alert" class="ui-badge ui-badge-error !text-[10px]">
              {{ t('common.warning') }}
            </span>
          </div>
          <div class="text-[var(--sp-text-secondary)]">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.memoryHealth') }}:</span>
            <span class="ml-1" :class="memoryStats?.stats?.in_alert ? 'text-[var(--sp-danger-text)] font-medium' : 'text-[var(--sp-success-text)]'">
              {{ memoryHealthText }}
            </span>
          </div>
          <div class="text-[var(--sp-text-secondary)] flex items-center gap-1.5 flex-wrap">
            <span class="text-[var(--sp-text-muted)]">{{ t('settings.executionEngine') }}:</span>
            <span class="inline-flex items-center gap-1 font-medium font-sans" :class="runtimeStatus.execution_engine === 'v4' ? 'text-[var(--sp-info-text)] font-semibold' : 'text-[var(--sp-text-secondary)]'">
              <span class="w-1.5 h-1.5 rounded-full" :class="runtimeStatus.execution_engine === 'v4' ? 'bg-[var(--sp-accent)]' : 'bg-[var(--sp-text-muted)]'"></span>
              {{ runtimeStatus.execution_engine_name || (runtimeStatus.execution_engine === 'v4' ? 'PulseFlow (v4)' : 'Classic (v3)') }}
              <span class="text-[10px] text-[var(--sp-text-muted)] font-normal">({{ formatEngineSource(runtimeStatus.execution_engine_source) }})</span>
            </span>
          </div>
        </div>
      </div>

      <div
        v-if="versionBanner"
        class="text-xs rounded-[var(--sp-radius)] px-3 py-2 border"
        :class="{
          'border-[var(--ag-link)]/35 bg-[var(--sp-info-soft)] text-[var(--sp-text)]': versionBanner.kind === 'update' || versionBanner.kind === 'info',
          'border-[var(--sp-success)]/35 bg-[var(--sp-success-soft)] text-[var(--sp-success-text)]': versionBanner.kind === 'latest',
          'border-[var(--sp-warning)]/35 bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)]': versionBanner.kind === 'error',
        }"
      >
        <div class="font-medium">{{ versionBanner.text }}</div>
        <p v-if="versionBanner.kind === 'update'" class="mt-1 opacity-90">{{ t('settings.updateAvailableHint') }}</p>
        <a
          v-if="versionBanner.url"
          :href="versionBanner.url"
          target="_blank"
          rel="noopener noreferrer"
          class="inline-flex items-center gap-1 mt-1 font-medium underline hover:no-underline"
        >
          {{ t('settings.openRelease') }}
          <ExternalLink class="w-3 h-3" />
        </a>
      </div>
    </div>
  </section>
</template>
