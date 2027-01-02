<script setup lang="ts">
import {
  Activity,
  AlertCircle,
  BookOpen,
  Clock,
  Code,
  Copy,
  Database,
  Download,
  Globe,
  History,
  MoreHorizontal,
  Play,
  Power,
  RefreshCw,
  RotateCcw,
  Trash2,
} from '@lucide/vue'
import type { PluginInfo } from '../../lib/api'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'
import { isValidHttpUrl } from '../../composables/usePluginsTypes'

defineProps<{
  plugin: PluginInfo
}>()

const { t } = useI18n()
const {
  togglingPluginName,
  deletingPluginName,
  resettingMetricsPlugin,
  exportingPluginName,
  activeMoreDropdownPlugin,
  handleToggle,
  handleDelete,
  handleResetMetrics,
  handleExportPlugin,
  toggleMoreDropdown,
  openTestModal,
  openSourceModal,
  openStorageModal,
  openHistoryModal,
  openDocModal,
  openCloneModal,
} = usePluginsCenterContext()
</script>

<template>
  <div
    class="p-3 border rounded flex flex-col xl:flex-row xl:items-center justify-between gap-3 text-xs transition-colors"
    :class="plugin.enabled !== false
      ? 'border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] hover:border-[var(--sp-border-strong)]'
      : 'border-dashed border-[var(--sp-border-strong)] bg-[var(--sp-surface-muted)] opacity-75'"
  >
    <div class="min-w-0 flex-1 space-y-1.5">
      <!-- 第一排：插件名称 + 来源（官方内置/社区目录/自定义）+ 版本号 + 停用状态 -->
      <div class="flex items-center gap-2 flex-wrap">
        <span class="font-mono font-semibold text-[var(--sp-text)] text-xs">
          {{ plugin.name }}
        </span>
        <span
          class="px-1.5 py-0.5 rounded text-[10px] font-mono border"
          :class="plugin.builtin
            ? 'bg-[var(--sp-surface-muted)] text-[var(--sp-text)] border-[var(--sp-border-strong)]'
            : plugin.community
              ? 'bg-[var(--sp-accent-soft)] text-[var(--sp-info-text)] border-[var(--sp-link)]/30'
              : 'bg-[var(--sp-accent-soft)] text-[var(--sp-accent-text)] border-[var(--sp-accent)]/30'"
        >
          {{ plugin.builtin ? t('settings.pluginsBuiltin') : (plugin.community ? t('settings.pluginsCommunityDir') : t('settings.pluginsCustom')) }}
        </span>
        <span
          v-if="plugin.version"
          class="px-1.5 py-0.5 rounded text-[10px] font-mono sp-tabular bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] border border-[var(--sp-border)]"
        >
          v{{ plugin.version }}
        </span>
        <span
          v-if="plugin.enabled === false"
          class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)] border border-[var(--sp-warning)]/30"
        >
          {{ t('settings.pluginsDisabledTag') }}
        </span>
      </div>

      <!-- 第二排：执行模式标签（reactive/active）与元数据 -->
      <div class="flex items-center gap-2 flex-wrap text-[var(--sp-text-muted)]">
        <span
          v-if="plugin.mode === 'reactive'"
          class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--sp-accent-soft)] text-[var(--sp-info-text)] border border-[var(--sp-link)]/30"
        >
          {{ t('settings.pluginsReactive') }}
        </span>
        <span
          v-else
          class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--sp-success-soft)] text-[var(--sp-success-text)] border border-[var(--sp-success)]/30"
        >
          {{ t('settings.pluginsActive') }}
        </span>
        <span
          v-if="plugin.params_schema && plugin.params_schema.length"
          class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)]"
        >
          {{ plugin.params_schema.length }} {{ t('settings.pluginsParamsCount') }}
        </span>
        <span
          v-if="plugin.updated_at"
          class="text-[10px] text-[var(--sp-text-muted)] font-mono sp-tabular"
        >
          {{ plugin.updated_at }}
        </span>
        <span
          v-if="plugin.author"
          class="text-[10px] text-[var(--sp-text-muted)]"
        >
          {{ plugin.author }}
        </span>
        <span
          v-if="plugin.permissions && plugin.permissions.length"
          class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)] border border-[var(--sp-warning)]/30"
          :title="plugin.permissions.join(', ')"
        >
          {{ t('settings.pluginsPermissions') }}: {{ plugin.permissions.join(', ') }}
        </span>
        <span
          v-if="plugin.category"
          class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] border border-[var(--sp-border)]"
        >
          {{ plugin.category }}
        </span>
        <span
          v-for="tag in (plugin.tags || [])"
          :key="tag"
          class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--sp-surface-muted)] text-[var(--sp-text-muted)]"
        >
          #{{ tag }}
        </span>
        <a
          v-if="isValidHttpUrl(plugin.homepage)"
          :href="plugin.homepage || undefined"
          target="_blank"
          rel="noopener noreferrer"
          class="text-[10px] text-[var(--sp-info-text)] inline-flex items-center gap-0.5 hover:underline"
          :title="plugin.homepage || undefined"
        >
          <Globe class="w-3 h-3" />
          <span>{{ t('settings.pluginsHomepage') }}</span>
        </a>
      </div>
      <p v-if="plugin.description" class="text-[var(--sp-text-secondary)] text-[11px] leading-relaxed">
        {{ plugin.description }}
      </p>
      <div v-if="plugin.source_path" class="text-[10px] text-[var(--sp-text-muted)] font-mono truncate max-w-lg">
        {{ plugin.source_path }}
      </div>

      <!-- 运行统计指标 -->
      <div
        v-if="plugin.metrics && (plugin.metrics.run_count > 0 || plugin.metrics.last_error)"
        class="mt-2 pt-1.5 border-t border-[var(--sp-border)] flex flex-col gap-1.5"
      >
        <div class="flex items-center flex-wrap gap-2 text-[11px]">
          <span class="inline-flex items-center gap-1 font-mono sp-tabular text-[var(--sp-text-secondary)] bg-[var(--sp-surface-muted)] px-1.5 py-0.5 rounded">
            <Activity class="w-3 h-3 text-[var(--sp-link)]" />
            {{ t('settings.pluginsMetricsRuns', { n: plugin.metrics.run_count }) }}
          </span>
          <span
            class="inline-flex items-center gap-1 font-mono sp-tabular px-1.5 py-0.5 rounded font-medium border"
            :class="plugin.metrics.success_rate >= 95
              ? 'bg-[var(--sp-success-soft)] text-[var(--sp-success-text)] border-[var(--sp-success)]/30'
              : 'bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)] border-[var(--sp-danger)]/30'"
          >
            {{ t('settings.pluginsMetricsSuccess', { rate: plugin.metrics.success_rate }) }}
          </span>
          <span class="inline-flex items-center gap-1 font-mono sp-tabular text-[var(--sp-text-secondary)] bg-[var(--sp-surface-muted)] px-1.5 py-0.5 rounded">
            <Clock class="w-3 h-3 text-[var(--sp-warning)]" />
            {{ t('settings.pluginsMetricsAvg', { ms: plugin.metrics.avg_duration_ms }) }}
          </span>
          <span v-if="plugin.metrics.last_run_at" class="text-[10px] text-[var(--sp-text-muted)] font-mono sp-tabular">
            {{ t('settings.pluginsMetricsLastRun', { time: plugin.metrics.last_run_at.slice(11, 19) }) }}
          </span>
          <button
            type="button"
            class="ml-auto text-[var(--sp-text-muted)] hover:text-[var(--sp-danger-text)] transition-colors p-0.5 cursor-pointer"
            :title="t('settings.pluginsMetricsReset')"
            :aria-label="t('settings.pluginsMetricsReset')"
            :disabled="resettingMetricsPlugin === plugin.name"
            @click.stop="handleResetMetrics(plugin)"
          >
            <RotateCcw class="w-3 h-3" :class="{ 'animate-spin': resettingMetricsPlugin === plugin.name }" />
          </button>
        </div>
        <!-- 运行健康度双色进度条 -->
        <div
          v-if="plugin.metrics.run_count > 0"
          class="w-full bg-[var(--sp-danger-soft)] rounded-full h-1 overflow-hidden flex"
          :title="t('settings.pluginsMetricsBarTitle', { success: plugin.metrics.success_count, failure: plugin.metrics.failure_count })"
        >
          <div
            class="bg-[var(--sp-success)] h-full transition-all duration-300"
            :style="{ width: `${plugin.metrics.success_rate}%` }"
          />
        </div>
        <!-- 近期调用脉冲 -->
        <div
          v-if="plugin.recent_results && plugin.recent_results.length > 0"
          class="flex items-center gap-1 py-0.5"
          role="img"
          :aria-label="t('settings.pluginsRecentRunsPulse')"
          :title="t('settings.pluginsRecentRunsPulse')"
        >
          <span
            v-for="(res, rIdx) in plugin.recent_results"
            :key="rIdx"
            class="w-2 h-2 rounded-full inline-block transition-transform hover:scale-125"
            :class="res ? 'bg-[var(--sp-success)]' : 'bg-[var(--sp-danger)]'"
          />
        </div>

        <div
          v-if="plugin.metrics.last_error"
          class="text-[10px] text-[var(--sp-danger-text)] bg-[var(--sp-danger-soft)] border border-[var(--sp-danger)]/30 rounded px-2 py-0.5 flex items-start gap-1 font-mono break-all"
          :title="plugin.metrics.last_error"
        >
          <AlertCircle class="w-3 h-3 shrink-0 mt-0.5" />
          <span class="truncate max-w-xl">{{ t('settings.pluginsMetricsLastError') }}: {{ plugin.metrics.last_error }}</span>
        </div>
      </div>
    </div>

    <div class="shrink-0 flex items-center gap-1.5 flex-wrap">
      <!-- 启用/停用软开关 -->
      <button
        type="button"
        class="ui-btn-secondary !py-1 !px-2.5 !text-xs inline-flex items-center gap-1 transition-colors"
        :class="plugin.enabled !== false ? 'text-[var(--sp-success-text)] bg-[var(--sp-success-soft)] border-[var(--sp-success)]/30' : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
        :disabled="togglingPluginName === plugin.name"
        @click="handleToggle(plugin)"
      >
        <RefreshCw v-if="togglingPluginName === plugin.name" class="w-3 h-3 animate-spin" />
        <Power v-else class="w-3 h-3" />
        {{ plugin.enabled !== false ? t('settings.pluginsEnabled') : t('settings.pluginsDisabled') }}
      </button>

      <!-- 调试 -->
      <button
        type="button"
        class="ui-btn-secondary !py-1 !px-2.5 !text-xs inline-flex items-center gap-1 text-[var(--sp-info-text)] bg-[var(--sp-accent-soft)] border-[var(--sp-accent)]/30 font-medium"
        @click="openTestModal(plugin)"
      >
        <Play class="w-3 h-3 fill-current" />
        {{ t('settings.pluginsPlaygroundBtn') }}
      </button>

      <!-- 查看源码 -->
      <button
        type="button"
        class="ui-btn-secondary !py-1 !px-2.5 !text-xs inline-flex items-center gap-1 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
        @click="openSourceModal(plugin)"
      >
        <Code class="w-3 h-3" />
        {{ t('settings.pluginsSourceBtn') }}
      </button>

      <!-- 数据存储 -->
      <button
        type="button"
        class="ui-btn-secondary !py-1 !px-2.5 !text-xs inline-flex items-center gap-1 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)] font-medium"
        :title="t('settings.pluginsStorageBtn')"
        @click="openStorageModal(plugin)"
      >
        <Database class="w-3 h-3 text-[var(--sp-success)]" />
        {{ t('settings.pluginsStorageBtn') }}
      </button>

      <!-- 更多操作下拉菜单 -->
      <div class="relative plugin-more-dropdown-container">
        <button
          type="button"
          class="ui-btn-secondary !py-1 !px-2 !text-xs inline-flex items-center gap-1 text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]"
          :title="t('settings.pluginsCardMoreActions')"
          :aria-label="t('settings.pluginsCardMoreActions')"
          @click.stop="toggleMoreDropdown(plugin.name)"
        >
          <MoreHorizontal class="w-3.5 h-3.5" />
        </button>

        <div
          v-show="activeMoreDropdownPlugin === plugin.name"
          class="ui-dropdown absolute right-0 top-full mt-1 w-36 z-30 text-xs flex flex-col"
        >
          <!-- 调用历史 -->
          <button
            type="button"
            class="w-full text-left px-3 py-1.5 hover:bg-[var(--sp-surface-muted)] flex items-center gap-2 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
            :title="t('settings.pluginsHistoryBtn')"
            @click="openHistoryModal(plugin); activeMoreDropdownPlugin = null"
          >
            <History class="w-3.5 h-3.5 text-[var(--sp-link)]" />
            <span>{{ t('settings.pluginsHistoryBtn') }}</span>
          </button>

          <!-- 说明文档 -->
          <button
            v-if="plugin.doc"
            type="button"
            class="w-full text-left px-3 py-1.5 hover:bg-[var(--sp-surface-muted)] flex items-center gap-2 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
            :title="t('settings.pluginsViewDoc')"
            @click="openDocModal(plugin); activeMoreDropdownPlugin = null"
          >
            <BookOpen class="w-3.5 h-3.5 text-[var(--sp-success)]" />
            <span>{{ t('settings.pluginsViewDoc') }}</span>
          </button>

          <!-- 克隆 -->
          <button
            type="button"
            class="w-full text-left px-3 py-1.5 hover:bg-[var(--sp-surface-muted)] flex items-center gap-2 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
            :title="t('settings.pluginsCloneBtn')"
            @click="openCloneModal(plugin); activeMoreDropdownPlugin = null"
          >
            <Copy class="w-3.5 h-3.5 text-[var(--sp-accent)]" />
            <span>{{ t('settings.pluginsCloneBtn') }}</span>
          </button>

          <!-- 导出源码 -->
          <button
            type="button"
            class="w-full text-left px-3 py-1.5 hover:bg-[var(--sp-surface-muted)] flex items-center gap-2 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
            :disabled="exportingPluginName === plugin.name"
            :title="t('settings.pluginsExport')"
            @click="handleExportPlugin(plugin); activeMoreDropdownPlugin = null"
          >
            <RefreshCw v-if="exportingPluginName === plugin.name" class="w-3.5 h-3.5 animate-spin" />
            <Download v-else class="w-3.5 h-3.5" />
            <span>{{ t('settings.pluginsExport') }}</span>
          </button>

          <!-- 删除（仅自定义插件） -->
          <div v-if="!plugin.builtin" class="border-t border-[var(--sp-border)] my-0.5"></div>
          <button
            v-if="!plugin.builtin"
            type="button"
            class="w-full text-left px-3 py-1.5 hover:bg-[var(--sp-danger-soft)] flex items-center gap-2 text-[var(--sp-danger-text)]"
            :disabled="deletingPluginName === plugin.name"
            :title="t('common.delete')"
            @click="handleDelete(plugin); activeMoreDropdownPlugin = null"
          >
            <RefreshCw v-if="deletingPluginName === plugin.name" class="w-3.5 h-3.5 animate-spin" />
            <Trash2 v-else class="w-3.5 h-3.5" />
            <span>{{ t('common.delete') }}</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
