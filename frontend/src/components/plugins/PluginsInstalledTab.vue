<script setup lang="ts">
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  Folder,
  Info,
  RotateCcw,
  Search,
} from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'
import PluginInstalledCard from './PluginInstalledCard.vue'

const { t } = useI18n()
const {
  plugins,
  loading,
  loadErrors,
  isDiagOpen,
  copiedDiagIndex,
  searchQuery,
  filterMode,
  filterType,
  filterCategory,
  sortBy,
  availableCategories,
  issuePluginsCount,
  filteredPlugins,
  batchToggling,
  resettingAllMetrics,
  copyInstallCommand,
  handleBatchToggle,
  handleResetAllMetrics,
} = usePluginsCenterContext()
</script>

<template>
  <div>
    <!-- 插件健康与依赖诊断警示面板 -->
    <div
      v-if="loadErrors.length > 0"
      class="mb-4 rounded-[var(--sp-radius-lg)] border border-[var(--sp-warning)]/35 bg-[var(--sp-warning-soft)] p-3.5 text-xs transition-all"
    >
      <div class="flex items-center justify-between gap-2 flex-wrap">
        <div class="flex items-center gap-2 font-medium text-[var(--sp-warning-text)]">
          <AlertTriangle class="w-4 h-4 shrink-0" />
          <span>{{ t('settings.pluginsDiagTitle', { count: loadErrors.length }) }}</span>
        </div>
        <button
          type="button"
          class="ui-btn-secondary !py-0.5 !px-2 !text-[11px] inline-flex items-center gap-1 text-[var(--sp-warning-text)] border-[var(--sp-warning)]/40"
          @click="isDiagOpen = !isDiagOpen"
        >
          <span>{{ isDiagOpen ? t('settings.pluginsDiagHide') : t('settings.pluginsDiagShow') }}</span>
          <ChevronUp v-if="isDiagOpen" class="w-3 h-3" />
          <ChevronDown v-else class="w-3 h-3" />
        </button>
      </div>

      <div v-if="isDiagOpen" class="mt-3 pt-3 border-t border-[var(--sp-warning)]/25 space-y-2.5">
        <div
          v-for="(err, idx) in loadErrors"
          :key="idx"
          class="p-2.5 rounded bg-[var(--sp-surface)] border border-[var(--sp-border)] flex flex-col sm:flex-row sm:items-center justify-between gap-2 font-mono text-[11px]"
        >
          <div class="min-w-0 space-y-1">
            <div class="flex items-center gap-2 flex-wrap">
              <span class="font-bold text-[var(--sp-text)] font-sans">{{ err.plugin_name }}</span>
              <span
                class="px-1.5 py-0.5 rounded text-[10px]"
                :class="err.error_type === 'missing_dependency' ? 'bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)]' : 'bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)]'"
              >
                {{ err.error_type === 'missing_dependency' ? t('settings.pluginsDiagMissingDep') : (err.error_type === 'syntax_error' ? t('settings.pluginsDiagSyntaxErr') : t('settings.pluginsDiagLoadErr')) }}
              </span>
              <span class="text-[10px] text-[var(--sp-text-muted)] truncate max-w-xs">{{ err.file_path }}</span>
            </div>
            <div class="text-[var(--sp-text-secondary)] font-sans text-xs">
              {{ err.error_message }}
            </div>
          </div>

          <div v-if="err.suggested_command" class="flex items-center gap-2 shrink-0">
            <code class="px-2 py-1 rounded bg-[var(--sp-terminal-bg)] border border-[var(--sp-terminal-border)] text-[var(--sp-terminal-warning)] text-[11px]">
              {{ err.suggested_command }}
            </code>
            <button
              type="button"
              class="ui-btn-secondary !py-1 !px-2 !text-[11px] inline-flex items-center gap-1 shrink-0"
              @click="copyInstallCommand(err.suggested_command, idx)"
            >
              <Check v-if="copiedDiagIndex === idx" class="w-3 h-3 text-[var(--sp-success)]" />
              <Copy v-else class="w-3 h-3" />
              <span>{{ copiedDiagIndex === idx ? t('settings.pluginsDiagCopied') : t('settings.pluginsDiagCopyCmd') }}</span>
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 挂载目录与热重载说明（默认折叠，保持工具条紧凑） -->
    <details class="mb-4 rounded-[var(--sp-radius-lg)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] px-3 py-2 text-xs text-[var(--sp-text-secondary)]">
      <summary class="cursor-pointer list-none flex items-center gap-1.5 font-medium text-[var(--sp-info-text)] select-none">
        <Folder class="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
        <span>{{ t('settings.pluginsMountTipTitle') }}</span>
      </summary>
      <p class="mt-1.5 text-[11px] leading-relaxed text-[var(--sp-text-muted)]">
        {{ t('settings.pluginsMountTip') }}
      </p>
    </details>

    <!-- 搜索与筛选工具条 -->
    <div class="mb-4 space-y-2.5">
      <!-- 第一行：搜索框与右侧排序选择，水平等高严格对齐 -->
      <div class="flex items-center justify-between gap-3">
        <div class="relative flex-1 max-w-sm">
          <Search class="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 text-[var(--sp-text-muted)] pointer-events-none" />
          <input
            v-model="searchQuery"
            type="text"
            :placeholder="t('settings.pluginsSearchPlaceholder')"
            class="ui-input !pl-8 !h-8 !text-xs w-full"
          />
        </div>

        <select
          v-model="sortBy"
          :aria-label="t('settings.pluginsSortLabel')"
          class="ui-select !h-8 !text-xs !pl-2.5 !pr-8 !py-0 !w-36 shrink-0"
        >
          <option value="default">{{ t('settings.pluginsSortDefault') }}</option>
          <option value="runs">{{ t('settings.pluginsSortRuns') }}</option>
          <option value="success_rate">{{ t('settings.pluginsSortSuccessRate') }}</option>
          <option value="duration">{{ t('settings.pluginsSortDuration') }}</option>
          <option value="name">{{ t('settings.pluginsSortName') }}</option>
        </select>
      </div>

      <!-- 第二行：维度过滤与批量操作工具组 -->
      <div class="flex items-center justify-between gap-2 flex-wrap text-xs">
        <div class="flex items-center gap-2 flex-wrap">
          <!-- 模式筛选 -->
          <div class="inline-flex rounded-[var(--sp-radius-lg)] border border-[var(--sp-border)] p-0.5 bg-[var(--sp-surface-subtle)]">
            <button
              type="button"
              class="px-2 py-1 rounded text-[11px] font-medium transition-colors"
              :class="filterMode === 'all' ? 'bg-[var(--sp-surface)] text-[var(--sp-text)] border border-[var(--sp-border)]' : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
              @click="filterMode = 'all'"
            >
              {{ t('settings.pluginsFilterAll') }}
            </button>
            <button
              type="button"
              class="px-2 py-1 rounded text-[11px] font-medium transition-colors"
              :class="filterMode === 'reactive' ? 'bg-[var(--sp-surface)] text-[var(--sp-info-text)] border border-[var(--sp-border)]' : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
              @click="filterMode = 'reactive'"
            >
              {{ t('settings.pluginsFilterReactive') }}
            </button>
            <button
              type="button"
              class="px-2 py-1 rounded text-[11px] font-medium transition-colors"
              :class="filterMode === 'active' ? 'bg-[var(--sp-surface)] text-[var(--sp-success-text)] border border-[var(--sp-border)]' : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
              @click="filterMode = 'active'"
            >
              {{ t('settings.pluginsFilterActive') }}
            </button>
          </div>

          <!-- 来源筛选 -->
          <div class="inline-flex rounded-[var(--sp-radius-lg)] border border-[var(--sp-border)] p-0.5 bg-[var(--sp-surface-subtle)]">
            <button
              type="button"
              class="px-2 py-1 rounded text-[11px] font-medium transition-colors"
              :class="filterType === 'all' ? 'bg-[var(--sp-surface)] text-[var(--sp-text)] border border-[var(--sp-border)]' : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
              @click="filterType = 'all'"
            >
              {{ t('settings.pluginsFilterAll') }}
            </button>
            <button
              type="button"
              class="px-2 py-1 rounded text-[11px] font-medium transition-colors"
              :class="filterType === 'builtin' ? 'bg-[var(--sp-surface)] text-[var(--sp-accent-text)] border border-[var(--sp-border)]' : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
              @click="filterType = 'builtin'"
            >
              {{ t('settings.pluginsFilterBuiltin') }}
            </button>
            <button
              type="button"
              class="px-2 py-1 rounded text-[11px] font-medium transition-colors"
              :class="filterType === 'custom' ? 'bg-[var(--sp-surface)] text-[var(--sp-info-text)] border border-[var(--sp-border)]' : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
              @click="filterType = 'custom'"
            >
              {{ t('settings.pluginsFilterCustom') }}
            </button>
          </div>

          <!-- 仅在存在异常/告警插件时动态出现的快速过滤胶囊 -->
          <button
            v-if="issuePluginsCount > 0"
            type="button"
            class="px-2 py-1 rounded-[var(--sp-radius-lg)] text-[11px] font-medium transition-colors border inline-flex items-center gap-1.5"
            :class="filterType === 'issue' ? 'bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)] border-[var(--sp-danger)]/50' : 'text-[var(--sp-danger-text)] bg-[var(--sp-danger-soft)] border-[var(--sp-danger)]/30 hover:border-[var(--sp-danger)]/60'"
            @click="filterType = filterType === 'issue' ? 'all' : 'issue'"
          >
            <AlertTriangle class="w-3.5 h-3.5 shrink-0" />
            <span>{{ t('settings.pluginsFilterTabIssue') }}</span>
            <span class="px-1 py-0.5 rounded-full text-[10px] font-mono sp-tabular bg-[var(--sp-danger)] text-[var(--sp-accent-fg)] font-bold leading-tight">
              {{ issuePluginsCount }}
            </span>
          </button>
        </div>

        <!-- 批量管理与指标复位 -->
        <div class="inline-flex items-center gap-0.5 rounded-[var(--sp-radius-lg)] border border-[var(--sp-border)] p-0.5 bg-[var(--sp-surface-subtle)]">
          <button
            type="button"
            class="px-2 py-1 rounded text-[11px] font-medium text-[var(--sp-success-text)] hover:bg-[var(--sp-surface)] transition-colors disabled:opacity-50"
            :disabled="batchToggling"
            @click="handleBatchToggle(true)"
          >
            {{ t('settings.pluginsBatchEnable') }}
          </button>
          <button
            type="button"
            class="px-2 py-1 rounded text-[11px] font-medium text-[var(--sp-text-muted)] hover:text-[var(--sp-text)] hover:bg-[var(--sp-surface)] transition-colors disabled:opacity-50"
            :disabled="batchToggling"
            @click="handleBatchToggle(false)"
          >
            {{ t('settings.pluginsBatchDisable') }}
          </button>
          <button
            type="button"
            class="px-2 py-1 rounded text-[11px] font-medium text-[var(--sp-warning-text)] hover:bg-[var(--sp-surface)] transition-colors disabled:opacity-50 inline-flex items-center"
            :title="t('settings.pluginsResetAllMetrics')"
            :aria-label="t('settings.pluginsResetAllMetrics')"
            :disabled="resettingAllMetrics"
            @click="handleResetAllMetrics"
          >
            <RotateCcw class="w-3 h-3" :class="{ 'animate-spin': resettingAllMetrics }" />
          </button>
        </div>
      </div>

      <!-- 第三行：分类筛选 -->
      <div class="flex items-center gap-1.5 flex-wrap pt-1">
        <button
          v-for="cat in availableCategories"
          :key="cat.key"
          type="button"
          class="px-2.5 py-0.5 rounded-full text-[11px] transition-all border"
          :class="filterCategory === cat.key
            ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)] border-[var(--sp-accent)] font-semibold'
            : 'bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] border-transparent font-medium hover:border-[var(--sp-border-strong)]'"
          @click="filterCategory = cat.key"
        >
          <span>{{ cat.label }}</span>
          <span v-if="cat.count !== undefined" class="ml-1 opacity-80 font-mono sp-tabular text-[10px]">
            {{ cat.count }}
          </span>
        </button>
      </div>
    </div>

    <!-- 插件清单 -->
    <div v-if="loading && !plugins.length" class="space-y-3">
      <div class="ui-skeleton h-12 w-full" />
      <div class="ui-skeleton h-12 w-full" />
    </div>

    <div v-else-if="!plugins.length" class="p-6 text-center border border-dashed border-[var(--sp-border)] rounded text-xs text-[var(--sp-text-muted)]">
      <Info class="w-5 h-5 mx-auto mb-2 text-[var(--sp-text-muted)]" />
      <p>{{ t('settings.pluginsEmpty') }}</p>
    </div>

    <div v-else class="space-y-2.5">
      <PluginInstalledCard
        v-for="plugin in filteredPlugins"
        :key="plugin.name"
        :plugin="plugin"
      />
    </div>

    <div
      v-if="!loading && plugins.length > 0 && filteredPlugins.length === 0"
      class="p-8 text-center text-xs text-[var(--sp-text-muted)] border border-dashed border-[var(--sp-border)] rounded-[var(--sp-radius-lg)]"
    >
      {{ t('settings.pluginsEmptyFilter') }}
    </div>
  </div>
</template>
