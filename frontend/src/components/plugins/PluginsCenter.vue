<script setup lang="ts">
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
} from 'lucide-vue-next'
import { providePluginsCenter } from '../../composables/usePluginsCenter'
import { useI18n } from '../../composables/useI18n'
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

const { t } = useI18n()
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
</script>

<template>
  <section class="ui-card p-6">
    <div class="mb-6 border-b border-[var(--sp-border)] pb-3 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
      <div class="flex items-start gap-3 min-w-0">
        <span class="ui-section-icon" aria-hidden="true"><Puzzle class="w-3.5 h-3.5" /></span>
        <div class="min-w-0">
          <h2 class="text-base font-medium text-[var(--sp-text)] font-semibold">{{ t('settings.pluginsTitle') }}</h2>
          <p class="text-[10px] text-[var(--sp-text-muted)] mt-1">{{ t('settings.pluginsDesc') }}</p>
        </div>
      </div>
      <div class="flex items-center gap-2 flex-wrap shrink-0">
        <button
          type="button"
          class="ui-btn-secondary shrink-0 !px-3 !py-1 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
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
          class="ui-btn-secondary shrink-0 !px-3 !py-1 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
          :disabled="exportingAll"
          @click="handleExportAll"
        >
          <RefreshCw v-if="exportingAll" class="w-3.5 h-3.5 animate-spin" />
          <Archive v-else class="w-3.5 h-3.5 text-[var(--sp-warning)]" />
          {{ exportingAll ? t('common.loading') : t('settings.pluginsExportAll') }}
        </button>
        <button
          type="button"
          class="ui-btn-secondary shrink-0 !px-3 !py-1 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
          :disabled="uploadingPlugin"
          @click="triggerUploadPlugin"
        >
          <RefreshCw v-if="uploadingPlugin" class="w-3.5 h-3.5 animate-spin" />
          <Upload v-else class="w-3.5 h-3.5 text-[var(--ag-link)]" />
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
          class="ui-btn-primary shrink-0 !px-3 !py-1 !text-xs inline-flex items-center gap-1.5"
          @click="openCreateModal"
        >
          <Plus class="w-3.5 h-3.5" />
          {{ t('settings.pluginsCreateBtn') }}
        </button>
        <button
          type="button"
          class="ui-btn-secondary shrink-0 !px-3 !py-1 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
          @click="isDevGuideOpen = true"
        >
          <BookOpen class="w-3.5 h-3.5 text-[var(--ag-link)]" />
          {{ t('settings.pluginsDevGuideBtn') }}
        </button>
        <button
          type="button"
          class="ui-btn-secondary shrink-0 !px-3 !py-1 !text-xs inline-flex items-center gap-1.5"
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
    <div class="flex items-center gap-2 border-b border-[var(--sp-border)] mb-5">
      <button
        type="button"
        class="pb-2.5 px-3 text-xs font-medium border-b-2 flex items-center gap-2 transition-colors"
        :class="activeTab === 'installed'
          ? 'border-[var(--sp-accent)] text-[var(--sp-accent-text)] font-semibold'
          : 'border-transparent text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
        @click="activeTab = 'installed'"
      >
        <Puzzle class="w-3.5 h-3.5" />
        {{ t('settings.pluginsTabInstalled') }}
        <span class="ml-1 px-1.5 py-0.2 text-[10px] rounded-full bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] font-mono">
          {{ plugins.length }}
        </span>
      </button>
      <button
        type="button"
        class="pb-2.5 px-3 text-xs font-medium border-b-2 flex items-center gap-2 transition-colors"
        :class="activeTab === 'market'
          ? 'border-[var(--sp-accent)] text-[var(--sp-accent-text)] font-semibold'
          : 'border-transparent text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
        @click="switchTab('market')"
      >
        <Store class="w-3.5 h-3.5" />
        {{ t('settings.pluginsTabMarket') }}
        <span
          v-if="marketCatalog.length > 0"
          class="ml-1 px-1.5 py-0.2 text-[10px] rounded-full bg-[var(--sp-accent-soft)] text-[var(--sp-accent-text)] font-medium font-mono"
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
