<script setup lang="ts">
import { ref } from 'vue'
import {
  Archive,
  BookOpen,
  FileText,
  Plus,
  Puzzle,
  RefreshCw,
  ShieldCheck,
  Store,
  Upload,
} from '@lucide/vue'
import { providePluginsCenter } from '../../composables/usePluginsCenter'
import { useI18n } from '../../composables/useI18n'
import { useSlidingIndicator } from '../../composables/useSlidingIndicator'
import PluginCloneModal from './PluginCloneModal.vue'
import PluginCreateModal from './PluginCreateModal.vue'
import PluginDevGuideModal from './PluginDevGuideModal.vue'
import PluginDocModal from './PluginDocModal.vue'
import PluginEditorModal from './PluginEditorModal.vue'
import PluginHistoryModal from './PluginHistoryModal.vue'
import PluginMarketReadmeModal from './PluginMarketReadmeModal.vue'
import PluginsInstalledTab from './PluginsInstalledTab.vue'
import PluginsMarketTab from './PluginsMarketTab.vue'
import PluginStorageModal from './PluginStorageModal.vue'
import PluginTestModal from './PluginTestModal.vue'

const { locale, t } = useI18n()
const tabsNavRef = ref<HTMLElement | null>(null)
const {
  activeTab,
  plugins,
  loading,
  reloadLoading,
  exportingManifest,
  exportingAll,
  uploadingPlugin,
  fileInputRef,
  isDevGuideOpen,
  communityPluginsEnabled,
  communityPluginsSaving,
  communityPluginsSource,
  communityPluginsReadError,
  communityPluginsSourceLabel,
  marketCatalog,
  handleExportManifest,
  handleExportAll,
  triggerUploadPlugin,
  handleFileUpload,
  openCreateModal,
  handleReload,
  toggleCommunityPlugins,
  switchTab,
} = providePluginsCenter()

const setFileInputRef = (el: unknown) => {
  fileInputRef.value = el instanceof HTMLInputElement ? el : null
}

const { setIndicatorRef: setTabsIndicatorRef, indicatorStyle: tabsIndicatorStyle } = useSlidingIndicator(
  tabsNavRef,
  () => [activeTab.value, locale.value, plugins.value.length, marketCatalog.value.length],
)
</script>

<template>
  <section class="ui-card p-6">
    <div class="mb-5 border-b border-[var(--sp-border)] pb-3 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <span class="ui-section-icon shrink-0" aria-hidden="true"><Puzzle class="w-3.5 h-3.5" /></span>
        <h2 class="text-base font-semibold text-[var(--sp-text)] break-words sm:truncate" :title="t('settings.pluginsTitle')">{{ t('settings.pluginsTitle') }}</h2>
      </div>
      <div class="flex items-center gap-2 flex-wrap shrink-0">
        <button
          type="button"
          class="ui-btn-secondary shrink-0 !px-2.5 !py-1.5 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
          :disabled="exportingManifest"
          :title="t('settings.pluginsExportManifest')"
          @click="handleExportManifest"
        >
          <RefreshCw v-if="exportingManifest" class="w-3.5 h-3.5 animate-spin" />
          <FileText v-else class="w-3.5 h-3.5" />
          {{ exportingManifest ? t('common.loading') : t('settings.pluginsExportManifest') }}
        </button>
        <button
          type="button"
          class="ui-btn-secondary shrink-0 !px-2.5 !py-1.5 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
          :disabled="exportingAll"
          @click="handleExportAll"
        >
          <RefreshCw v-if="exportingAll" class="w-3.5 h-3.5 animate-spin" />
          <Archive v-else class="w-3.5 h-3.5" />
          {{ exportingAll ? t('common.loading') : t('settings.pluginsExportAll') }}
        </button>
        <button
          type="button"
          class="ui-btn-secondary shrink-0 !px-2.5 !py-1.5 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
          :disabled="uploadingPlugin"
          @click="triggerUploadPlugin"
        >
          <RefreshCw v-if="uploadingPlugin" class="w-3.5 h-3.5 animate-spin" />
          <Upload v-else class="w-3.5 h-3.5" />
          {{ uploadingPlugin ? t('settings.pluginsReloading') : t('settings.pluginsUpload') }}
        </button>
        <input
          :ref="setFileInputRef"
          type="file"
          accept=".py,.zip"
          class="hidden"
          @change="handleFileUpload"
        />
        <button
          type="button"
          class="ui-btn-primary shrink-0 !px-2.5 !py-1.5 !text-xs inline-flex items-center gap-1.5"
          @click="openCreateModal"
        >
          <Plus class="w-3.5 h-3.5" />
          {{ t('settings.pluginsCreateBtn') }}
        </button>
        <button
          type="button"
          class="ui-btn-secondary shrink-0 !px-2.5 !py-1.5 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
          @click="isDevGuideOpen = true"
        >
          <BookOpen class="w-3.5 h-3.5" />
          {{ t('settings.pluginsDevGuideBtn') }}
        </button>
        <button
          type="button"
          class="ui-btn-secondary shrink-0 !px-2.5 !py-1.5 !text-xs inline-flex items-center gap-1.5"
          :disabled="reloadLoading || loading"
          @click="handleReload"
        >
          <RefreshCw class="w-3.5 h-3.5" :class="reloadLoading ? 'animate-spin' : ''" />
          {{ reloadLoading ? t('settings.pluginsReloading') : t('settings.pluginsReload') }}
        </button>
      </div>
    </div>

    <!-- 社区插件加载开关：默认关闭，切换后自动重新加载插件 -->
    <div class="mb-5 flex flex-col sm:flex-row sm:items-center justify-between gap-3 px-4 py-3 rounded-[var(--sp-radius-sm)] border border-[var(--sp-warning)]/30 bg-[var(--sp-warning-soft)]">
      <div class="min-w-0">
        <div class="flex items-center gap-1.5 text-xs font-medium text-[var(--sp-text)]">
          <ShieldCheck class="w-3.5 h-3.5 text-[var(--sp-warning)] shrink-0" />
          {{ t('settings.communityPluginsTitle') }}
        </div>
        <p class="text-[10px] text-[var(--sp-text-muted)] mt-1">{{ t('settings.communityPluginsDesc') }}</p>
        <p v-if="communityPluginsReadError" class="text-[10px] text-[var(--sp-danger-text)] mt-1">
          {{ communityPluginsReadError }}
        </p>
        <p v-else-if="communityPluginsSource" class="text-[10px] text-[var(--sp-text-muted)] mt-1">
          {{ t('settings.communityPluginsSourceLabel', { source: communityPluginsSourceLabel }) }}
        </p>
      </div>
      <button
        type="button"
        class="ui-switch shrink-0"
        role="switch"
        :aria-label="t('settings.communityPluginsTitle')"
        :aria-checked="communityPluginsEnabled"
        :class="communityPluginsEnabled ? 'ui-switch-on' : ''"
        :disabled="communityPluginsSaving || !!communityPluginsReadError"
        @click="toggleCommunityPlugins"
      >
        <span class="ui-switch-knob" />
      </button>
    </div>

    <!-- 顶部主标签页切换：已安装插件 / 插件市场 -->
    <div ref="tabsNavRef" class="relative flex items-center gap-2 border-b border-[var(--sp-border)] mb-5">
      <span
        :ref="setTabsIndicatorRef"
        aria-hidden="true"
        class="pointer-events-none absolute bottom-0 left-0 h-0.5 bg-[var(--sp-accent)]"
        :style="tabsIndicatorStyle"
      />
      <button
        type="button"
        :data-slide-active="activeTab === 'installed' ? 'true' : undefined"
        class="relative z-[1] pb-2.5 px-3 text-xs border-b-2 border-transparent flex items-center gap-2 transition-colors cursor-pointer"
        :class="activeTab === 'installed'
          ? 'text-[var(--sp-accent-text)] font-semibold'
          : 'text-[var(--sp-text-muted)] font-medium hover:text-[var(--sp-text)]'"
        @click="activeTab = 'installed'"
      >
        <Puzzle class="w-3.5 h-3.5" />
        {{ t('settings.pluginsTabInstalled') }}
        <span class="ml-1 px-1.5 py-0.5 text-[10px] rounded-full bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] font-mono sp-tabular">
          {{ plugins.length }}
        </span>
      </button>
      <button
        type="button"
        :data-slide-active="activeTab === 'market' ? 'true' : undefined"
        class="relative z-[1] pb-2.5 px-3 text-xs border-b-2 border-transparent flex items-center gap-2 transition-colors cursor-pointer"
        :class="activeTab === 'market'
          ? 'text-[var(--sp-accent-text)] font-semibold'
          : 'text-[var(--sp-text-muted)] font-medium hover:text-[var(--sp-text)]'"
        @click="switchTab('market')"
      >
        <Store class="w-3.5 h-3.5" />
        {{ t('settings.pluginsTabMarket') }}
        <span
          v-if="marketCatalog.length > 0"
          class="ml-1 px-1.5 py-0.5 text-[10px] rounded-full bg-[var(--sp-accent-soft)] text-[var(--sp-accent-text)] font-medium font-mono sp-tabular"
        >
          {{ marketCatalog.length }}
        </span>
      </button>
    </div>

    <!-- 标签内容区 -->
    <PluginsInstalledTab v-if="activeTab === 'installed'" />
    <PluginsMarketTab v-else-if="activeTab === 'market'" />

    <!-- 全生命周期弹窗集合 -->
    <PluginEditorModal />
    <PluginTestModal />
    <PluginCreateModal />
    <PluginDevGuideModal />
    <PluginCloneModal />
    <PluginDocModal />
    <PluginHistoryModal />
    <PluginMarketReadmeModal />
    <PluginStorageModal />
  </section>
</template>
