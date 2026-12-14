<script setup lang="ts">
import {
  AlertCircle,
  AlertTriangle,
  Check,
  Download,
  ExternalLink,
  Eye,
  Globe,
  Puzzle,
  RefreshCw,
  Save,
  Search,
  Sparkles,
  Trash2,
  Zap,
} from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

const { t } = useI18n()
const {
  communityPluginsEnabled,
  communityPluginsSource,
  marketCatalog,
  marketLoading,
  marketCatalogError,
  marketSourceConfig,
  marketSourceType,
  marketCustomUrl,
  isSavingSource,
  marketSearchQuery,
  marketSelectedCategory,
  marketSelectedStatus,
  marketSortBy,
  installingPluginId,
  uninstallingPluginId,
  isUpdatingAll,
  updateAllProgress,
  upgradableMarketPlugins,
  marketStatusOptions,
  marketCategoryOptions,
  filteredMarketPlugins,
  fetchMarketCatalog,
  handleSourceChange,
  quickSwitchSource,
  handleBatchUpdateAll,
  handleInstallMarketPlugin,
  handleUpdateMarketPlugin,
  handleUninstallMarketPlugin,
  openMarketReadme,
} = usePluginsCenterContext()
</script>

<template>
  <div class="space-y-4">
    <!-- 市场源切换与贡献入口工具条 -->
    <div class="flex flex-col md:flex-row md:items-center justify-between gap-3 p-3 bg-[var(--sp-surface-muted)] rounded-[var(--sp-radius-lg)] border border-[var(--sp-border)]">
      <div class="flex items-center gap-2 flex-wrap text-xs">
        <Globe class="w-4 h-4 text-[var(--sp-accent)] shrink-0" />
        <span class="font-medium text-[var(--sp-text-secondary)]">{{ t('settings.marketSourceLabel') }}:</span>
        <select
          v-model="marketSourceType"
          class="ui-select !py-1 !pl-2.5 !pr-8 !text-xs !w-auto"
          @change="handleSourceChange"
        >
          <option value="github">{{ t('settings.marketSourceGithub') }}</option>
          <option value="jsdelivr">{{ t('settings.marketSourceJsdelivr') }}</option>
          <option value="ghproxy">{{ t('settings.marketSourceGhproxy') }}</option>
          <option value="local">{{ t('settings.marketSourceLocal') }}</option>
          <option value="custom">{{ t('settings.marketSourceCustom') }}</option>
        </select>
        <div v-if="marketSourceType === 'custom'" class="flex items-center gap-1">
          <input
            v-model="marketCustomUrl"
            type="text"
            placeholder="https://.../marketplace.json"
            class="ui-input !py-1 !px-2 !text-xs !w-56"
          />
          <button
            type="button"
            class="ui-btn-primary !px-2 !py-1 !text-xs"
            :disabled="isSavingSource"
            @click="handleSourceChange"
          >
            <Save class="w-3 h-3" />
          </button>
        </div>
        <span v-if="marketSourceConfig?.active_url" class="text-[10px] text-[var(--sp-text-secondary)] truncate max-w-xs hidden sm:inline" :title="marketSourceConfig.active_url">
          ({{ marketSourceConfig.active_url }})
        </span>
      </div>

      <div class="flex items-center gap-2 shrink-0">
        <button
          v-if="upgradableMarketPlugins.length > 0"
          type="button"
          class="ui-btn-primary !px-2.5 !py-1 !text-xs inline-flex items-center gap-1.5"
          :disabled="isUpdatingAll || marketLoading || !communityPluginsEnabled"
          :title="communityPluginsEnabled ? '' : t('settings.marketCommunityGateOffHint')"
          @click="handleBatchUpdateAll"
        >
          <RefreshCw v-if="isUpdatingAll" class="w-3.5 h-3.5 animate-spin" />
          <Sparkles v-else class="w-3.5 h-3.5" />
          <span>
            {{ isUpdatingAll
              ? `${t('settings.marketUpdating')} (${updateAllProgress.current}/${updateAllProgress.total})`
              : t('settings.marketUpdateAllBtn', { count: upgradableMarketPlugins.length }) }}
          </span>
        </button>
        <a
          href="https://github.com/Silentely/TG-SignPulse/tree/dev/community_plugins"
          target="_blank"
          rel="noopener noreferrer"
          class="ui-btn-secondary !px-2.5 !py-1 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-info-text)]"
          :title="t('settings.marketContributeTooltip')"
        >
          <ExternalLink class="w-3.5 h-3.5" />
          {{ t('settings.marketContributeBtn') }}
        </a>
        <button
          type="button"
          class="ui-btn-secondary !px-2.5 !py-1 !text-xs inline-flex items-center gap-1.5"
          :disabled="marketLoading"
          @click="fetchMarketCatalog(true)"
        >
          <RefreshCw class="w-3.5 h-3.5" :class="marketLoading ? 'animate-spin' : ''" />
          {{ t('settings.pluginsReload') }}
        </button>
      </div>
    </div>

    <!-- 搜索与筛选控制栏 -->
    <div class="flex flex-col lg:flex-row gap-3 items-start lg:items-center justify-between">
      <!-- 搜索框 -->
      <div class="relative w-full sm:w-72">
        <Search class="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2 text-[var(--sp-text-muted)]" />
        <input
          v-model="marketSearchQuery"
          type="text"
          class="ui-input !pl-8 !py-1.5 !text-xs w-full"
          :placeholder="t('settings.marketSearchPlaceholder')"
        />
      </div>

      <div class="flex items-center gap-3 flex-wrap w-full lg:w-auto justify-between lg:justify-end">
        <!-- 排序选择 -->
        <div class="flex items-center gap-1.5 text-xs text-[var(--sp-text-muted)]">
          <span class="text-[11px] shrink-0">{{ t('settings.marketSortLabel') }}:</span>
          <select
            v-model="marketSortBy"
            class="ui-select !py-1 !pl-2.5 !pr-8 !text-xs !w-auto"
          >
            <option value="default">{{ t('settings.marketSortDefault') }}</option>
            <option value="updated">{{ t('settings.marketSortUpdated') }}</option>
            <option value="name">{{ t('settings.marketSortName') }}</option>
            <option value="status">{{ t('settings.marketSortStatus') }}</option>
          </select>
        </div>

        <!-- 状态过滤器 -->
        <div class="flex items-center gap-1 flex-wrap text-xs">
          <button
            v-for="st in marketStatusOptions"
            :key="st.key"
            type="button"
            class="px-2.5 py-1 rounded-full text-xs transition-colors border"
            :class="marketSelectedStatus === st.key
              ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)] border-[var(--sp-accent)] font-medium'
              : 'bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] border-transparent hover:border-[var(--sp-border-strong)]'"
            @click="marketSelectedStatus = st.key"
          >
            {{ st.label }}
          </button>
        </div>
      </div>
    </div>

    <!-- 分类标签过滤器 -->
    <div class="flex items-center gap-1.5 flex-wrap text-xs pb-1">
      <button
        v-for="cat in marketCategoryOptions"
        :key="cat.key"
        type="button"
        class="px-2 py-0.5 rounded text-[11px] transition-colors"
        :class="marketSelectedCategory === cat.key
          ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)] font-medium'
          : 'text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)] hover:bg-[var(--sp-surface-muted)]'"
        @click="marketSelectedCategory = cat.key"
      >
        {{ cat.label }}
      </button>
    </div>

    <!-- 镜像源网络拉取异常提示与快速切换 -->
    <div v-if="marketCatalogError && marketCatalog.length === 0" class="p-4 rounded-[var(--sp-radius-lg)] border border-[var(--sp-danger)]/35 bg-[var(--sp-danger-soft)] text-xs space-y-2.5">
      <div class="flex items-start gap-2.5">
        <AlertCircle class="w-4 h-4 text-[var(--sp-danger)] shrink-0 mt-0.5" />
        <div class="space-y-1">
          <div class="font-medium text-[var(--sp-text)]">
            {{ t('settings.marketLoadFailedTitle') }}
          </div>
          <p class="text-[11px] text-[var(--sp-danger-text)]">
            {{ marketCatalogError }}
          </p>
          <p class="text-[11px] text-[var(--sp-text-secondary)] pt-0.5 font-medium">
            {{ t('settings.marketLoadFailedHint') }}
          </p>
        </div>
      </div>
      <div class="flex items-center gap-2 flex-wrap pl-6">
        <button
          v-if="marketSourceType !== 'jsdelivr'"
          type="button"
          class="ui-btn-secondary !text-xs !py-1 !px-2.5 inline-flex items-center gap-1.5 text-[var(--sp-info-text)]"
          :disabled="isSavingSource"
          @click="quickSwitchSource('jsdelivr')"
        >
          <Zap class="w-3.5 h-3.5" />
          <span>{{ t('settings.marketSwitchToJsdelivr') }}</span>
        </button>
        <button
          v-if="marketSourceType !== 'ghproxy'"
          type="button"
          class="ui-btn-secondary !text-xs !py-1 !px-2.5 inline-flex items-center gap-1.5 text-[var(--sp-info-text)]"
          :disabled="isSavingSource"
          @click="quickSwitchSource('ghproxy')"
        >
          <Zap class="w-3.5 h-3.5" />
          <span>{{ t('settings.marketSwitchToGhproxy') }}</span>
        </button>
        <button
          type="button"
          class="ui-btn-secondary !text-xs !py-1 !px-2.5 inline-flex items-center gap-1.5"
          :disabled="marketLoading"
          @click="fetchMarketCatalog(true)"
        >
          <RefreshCw class="w-3.5 h-3.5" :class="marketLoading ? 'animate-spin' : ''" />
          <span>{{ t('settings.pluginsReload') }}</span>
        </button>
      </div>
    </div>

    <!-- 加载状态 -->
    <div v-if="marketLoading" class="py-12 flex flex-col items-center justify-center gap-2 text-[var(--sp-text-secondary)]">
      <RefreshCw class="w-6 h-6 animate-spin text-[var(--sp-accent)]" />
      <span class="text-xs">{{ t('settings.pluginsReloading') }}</span>
    </div>

    <!-- 市场插件卡片网格 -->
    <div v-else-if="filteredMarketPlugins.length > 0" class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
      <div
        v-for="p in filteredMarketPlugins"
        :key="p.id"
        class="flex flex-col justify-between p-4 rounded-[var(--sp-radius-lg)] border border-[var(--sp-border)] bg-[var(--sp-surface)] hover:border-[var(--sp-accent)]/60 transition-colors"
      >
        <!-- 卡片上部 -->
        <div class="space-y-2.5">
          <div class="flex items-start justify-between gap-2">
            <div class="flex items-center gap-2 min-w-0">
              <div class="w-8 h-8 rounded-[var(--sp-radius-lg)] bg-[var(--sp-accent-soft)] flex items-center justify-center text-[var(--sp-accent)] shrink-0 font-bold text-xs">
                <Puzzle class="w-4 h-4" />
              </div>
              <div class="min-w-0">
                <h3 class="font-medium text-xs text-[var(--sp-text)] truncate" :title="p.name">
                  {{ p.name }}
                </h3>
                <div class="flex items-center gap-1.5 text-[10px] text-[var(--sp-text-muted)]">
                  <span
                    v-if="p.status === 'upgradable'"
                    class="font-mono text-[var(--sp-warning-text)] font-semibold"
                    :title="`v${p.installed_version} → v${p.version}`"
                  >
                    v{{ p.installed_version }} → v{{ p.version }}
                  </span>
                  <span v-else class="font-mono">v{{ p.version }}</span>
                  <span>·</span>
                  <span class="truncate max-w-[8rem]">{{ p.author }}</span>
                </div>
              </div>
            </div>

            <!-- 状态徽章 -->
            <span
              v-if="p.status === 'upgradable'"
              class="shrink-0 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)] border border-[var(--sp-warning)]/30 flex items-center gap-1"
              :title="`可升级至 v${p.version}`"
            >
              <Sparkles class="w-3 h-3" />
              {{ t('settings.marketStatusUpgradable') }} (v{{ p.version }})
            </span>
            <span
              v-else-if="p.status === 'installed'"
              class="shrink-0 px-2 py-0.5 rounded-full text-[10px] font-medium bg-[var(--sp-success-soft)] text-[var(--sp-success-text)] border border-[var(--sp-success)]/30 flex items-center gap-1"
            >
              <Check class="w-3 h-3" />
              {{ t('settings.marketStatusInstalled') }}
            </span>
            <span
              v-else-if="p.status === 'loaded'"
              class="shrink-0 px-2 py-0.5 rounded-full text-[10px] font-medium bg-[var(--sp-accent-soft)] text-[var(--sp-info-text)] border border-[var(--sp-link)]/30 flex items-center gap-1"
              :title="t('settings.marketStatusLoadedHint')"
            >
              <Puzzle class="w-3 h-3" />
              {{ t('settings.marketStatusLoaded') }}
            </span>
            <span
              v-else
              class="shrink-0 px-2 py-0.5 rounded-full text-[10px] font-medium bg-[var(--sp-surface-muted)] text-[var(--sp-text-muted)]"
            >
              {{ t('settings.marketStatusNotInstalled') }}
            </span>
          </div>

          <!-- 描述 -->
          <p class="text-xs text-[var(--sp-text-secondary)] line-clamp-2 min-h-[2.5rem]">
            {{ p.description || t('settings.pluginsNoDesc') }}
          </p>

          <!-- 已安装但被社区开关停用：说明可在插件列表手动启用 -->
          <p
            v-if="p.installed && !p.runtime_enabled && !communityPluginsEnabled && communityPluginsSource"
            class="text-[10px] text-[var(--sp-warning-text)] flex items-center gap-1"
            :title="t('settings.marketStatusDisabledHint')"
          >
            <AlertTriangle class="w-3 h-3 shrink-0" />
            {{ t('settings.marketStatusDisabled') }}
          </p>

          <!-- 模式与标签 -->
          <div class="flex items-center gap-1.5 flex-wrap">
            <span class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--sp-accent-soft)] text-[var(--sp-info-text)] border border-[var(--sp-link)]/30">
              {{ p.mode }}
            </span>
            <span
              v-for="tag in (p.tags || []).slice(0, 3)"
              :key="tag"
              class="px-1.5 py-0.5 rounded text-[10px] bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)]"
            >
              #{{ tag }}
            </span>
          </div>
        </div>

        <!-- 卡片下部操作栏 -->
        <div class="pt-3 mt-3 border-t border-[var(--sp-border)] flex items-center justify-between gap-2">
          <button
            type="button"
            class="text-xs text-[var(--sp-text-secondary)] hover:text-[var(--sp-info-text)] inline-flex items-center gap-1 transition-colors"
            @click="openMarketReadme(p)"
          >
            <Eye class="w-3.5 h-3.5" />
            {{ t('settings.marketDoc') }}
          </button>

          <div class="flex items-center gap-1.5">
            <!-- 未安装 / 仅从仓库加载：安装到本地目录；关闭社区插件开关时禁用 -->
            <button
              v-if="p.status === 'not_installed' || p.status === 'loaded'"
              type="button"
              class="ui-btn-primary !px-2.5 !py-1 !text-xs inline-flex items-center gap-1"
              :disabled="installingPluginId === p.id || !communityPluginsEnabled"
              :title="communityPluginsEnabled
                ? (p.status === 'loaded' ? t('settings.marketInstallLocalHint') : '')
                : t('settings.marketCommunityGateOffHint')"
              @click="handleInstallMarketPlugin(p)"
            >
              <RefreshCw v-if="installingPluginId === p.id" class="w-3 h-3 animate-spin" />
              <Download v-else class="w-3 h-3" />
              {{ installingPluginId === p.id
                ? t('settings.marketInstalling')
                : (p.status === 'loaded' ? t('settings.marketInstallLocal') : t('settings.marketInstall')) }}
            </button>

            <!-- 可更新：更新按钮；关闭社区插件开关时禁用 -->
            <button
              v-else-if="p.status === 'upgradable'"
              type="button"
              class="ui-btn-primary !px-2.5 !py-1 !text-xs inline-flex items-center gap-1"
              :disabled="installingPluginId === p.id || isUpdatingAll || !communityPluginsEnabled"
              :title="communityPluginsEnabled ? '' : t('settings.marketCommunityGateOffHint')"
              @click="handleUpdateMarketPlugin(p)"
            >
              <RefreshCw v-if="installingPluginId === p.id" class="w-3 h-3 animate-spin" />
              <Sparkles v-else class="w-3 h-3" />
              {{ installingPluginId === p.id ? t('settings.marketUpdating') : `${t('settings.marketUpdate')} v${p.version}` }}
            </button>

            <!-- 已安装：卸载按钮（非系统内置） -->
            <button
              v-if="p.installed && !p.installed_is_builtin"
              type="button"
              class="text-xs text-[var(--sp-danger-text)] hover:underline px-2 py-1 transition-colors inline-flex items-center gap-1"
              :disabled="uninstallingPluginId === p.id"
              @click="handleUninstallMarketPlugin(p)"
            >
              <RefreshCw v-if="uninstallingPluginId === p.id" class="w-3 h-3 animate-spin" />
              <Trash2 v-else class="w-3 h-3" />
              {{ uninstallingPluginId === p.id ? t('settings.marketUninstalling') : t('settings.marketUninstall') }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 空结果状态 -->
    <div
      v-else
      class="p-8 text-center text-xs text-[var(--sp-text-muted)] border border-dashed border-[var(--sp-border)] rounded-[var(--sp-radius-lg)]"
    >
      {{ t('settings.marketEmpty') }}
    </div>
  </div>
</template>
