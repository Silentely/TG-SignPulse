<script setup lang="ts">
/**
 * 数据管理区块：配置 JSON 导入/导出、WebDAV 远端备份、自动备份策略、直接下载完整归档及灾难恢复指引。
 * 父组件 Settings.vue 持有表单状态并实现 API 调用；本组件仅负责 UI 与事件转发。
 */
import { ref } from 'vue'
import {
  Database,
  Cloud,
  Clock,
  FileJson,
  HelpCircle,
} from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import { useSlidingIndicator } from '../../composables/useSlidingIndicator'
import { parseNumberInputValue, type SettingsFormState } from '../../lib/settings-form'
import type { BackupStatus, RemoteBackupFile, BackupArchiveOptions } from '../../lib/api'
import DataWebdavPanel from './DataWebdavPanel.vue'
import DataBackupActionsPanel from './DataBackupActionsPanel.vue'
import DataRestoreGuideModal from './DataRestoreGuideModal.vue'

const props = defineProps<{
  /** 全局表单状态（v-model） */
  modelValue: SettingsFormState
  /** 服务端是否已保存 WebDAV 密码 */
  webdavPasswordSet?: boolean
  /** 备份状态 */
  backupStatus: BackupStatus | null
  /** 远端 WebDAV 文件列表 */
  remoteFiles: RemoteBackupFile[]
  /** 远端列表提示消息 */
  /** 当前下载的远端文件名 */
  remoteDownloadName: string
  /** 数据加载中（导入/导出 JSON） */
  dataLoading?: boolean
  /** 完整备份导出中 */
  backupLoading?: boolean
  /** WebDAV 测试中 */
  webdavTestLoading?: boolean
  /** WebDAV 列表中 */
  webdavListLoading?: boolean
  /** 高级设置保存中（影响多个按钮禁用态） */
  advancedLoading?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: SettingsFormState): void
  (e: 'export-json'): void
  (e: 'import-json', file: File): void
  (e: 'backup-export', options?: BackupArchiveOptions): void
  (e: 'backup-download', options?: BackupArchiveOptions): void
  (e: 'archive-import', payload: { file: File; password?: string }): void
  (e: 'webdav-test'): void
  (e: 'webdav-list'): void
  (e: 'webdav-download', name: string): void
  (e: 'save-advanced'): void
}>()

const { locale, t } = useI18n()

/** 完整备份归档的格式与可选自定义加密密码（由父组件转发给 API） */
const archiveFormat = ref<'auto' | 'tar.gz' | 'spbak'>('auto')
const archivePassword = ref('')
const archiveOptions = (): BackupArchiveOptions => ({
  format: archiveFormat.value,
  password: archivePassword.value.trim() || undefined,
})

// 顶级 Tab 控制
const activeTab = ref<'remote' | 'auto' | 'migrate'>('remote')
const tabsNavRef = ref<HTMLElement | null>(null)
const { setIndicatorRef: setTabsIndicatorRef, indicatorStyle: tabsIndicatorStyle } = useSlidingIndicator(
  tabsNavRef,
  () => [activeTab.value, locale.value],
)

// 恢复指引弹窗
const showRestoreModal = ref(false)

const update = <K extends keyof SettingsFormState>(key: K, value: SettingsFormState[K]) => {
  emit('update:modelValue', { ...props.modelValue, [key]: value } as SettingsFormState)
}

const onNumberInput = (key: keyof SettingsFormState, e: Event) => {
  const v = (e.target as HTMLInputElement).value
  update(key, parseNumberInputValue(v) as never)
}

const onArchiveImport = (file: File) => {
  emit('archive-import', {
    file,
    password: archivePassword.value.trim() || undefined,
  })
}
</script>

<template>
  <section class="ui-card p-6">
    <!-- Header -->
    <div class="mb-5 border-b border-[var(--sp-border)] pb-3 flex items-start sm:items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <span class="ui-section-icon shrink-0" aria-hidden="true"><Database class="w-3.5 h-3.5" /></span>
        <h2 class="text-base font-semibold text-[var(--sp-text)] break-words sm:truncate" :title="t('settings.dataManagement')">{{ t('settings.dataManagement') }}</h2>
      </div>
      <!-- 快速灾难恢复指引入口 -->
      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium text-[var(--sp-accent-text)] bg-[var(--sp-accent-soft)] hover:opacity-90 rounded-[var(--sp-radius-lg)] transition-colors border border-[var(--sp-accent)]/30 shrink-0"
        @click="showRestoreModal = true"
      >
        <HelpCircle class="w-3.5 h-3.5" />
        {{ t('settings.restoreGuide') }}
      </button>
    </div>

    <!-- Navigation Tabs -->
    <div ref="tabsNavRef" class="relative flex border-b border-[var(--sp-border)] mb-5 gap-6 text-xs font-medium">
      <span
        :ref="setTabsIndicatorRef"
        aria-hidden="true"
        class="pointer-events-none absolute bottom-0 left-0 h-0.5 bg-[var(--sp-accent)]"
        :style="tabsIndicatorStyle"
      />
      <button
        type="button"
        :data-slide-active="activeTab === 'remote' ? 'true' : undefined"
        class="relative z-[1] pb-2.5 flex items-center gap-1.5 border-b-2 border-transparent transition-colors cursor-pointer"
        :class="activeTab === 'remote' ? 'text-[var(--sp-accent-text)] font-semibold' : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
        @click="activeTab = 'remote'"
      >
        <Cloud class="w-3.5 h-3.5" />
        {{ t('settings.tabRemoteBackup') }}
      </button>
      <button
        type="button"
        :data-slide-active="activeTab === 'auto' ? 'true' : undefined"
        class="relative z-[1] pb-2.5 flex items-center gap-1.5 border-b-2 border-transparent transition-colors cursor-pointer"
        :class="activeTab === 'auto' ? 'text-[var(--sp-accent-text)] font-semibold' : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
        @click="activeTab = 'auto'"
      >
        <Clock class="w-3.5 h-3.5" />
        {{ t('settings.tabAutoBackup') }}
      </button>
      <button
        type="button"
        :data-slide-active="activeTab === 'migrate' ? 'true' : undefined"
        class="relative z-[1] pb-2.5 flex items-center gap-1.5 border-b-2 border-transparent transition-colors cursor-pointer"
        :class="activeTab === 'migrate' ? 'text-[var(--sp-accent-text)] font-semibold' : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
        @click="activeTab = 'migrate'"
      >
        <FileJson class="w-3.5 h-3.5" />
        {{ t('settings.tabConfigMigrate') }}
      </button>
    </div>

    <!-- TAB 1: WebDAV 远端备份 -->
    <div v-show="activeTab === 'remote'">
      <DataWebdavPanel
        :model-value="modelValue"
        :webdav-password-set="webdavPasswordSet"
        :backup-status="backupStatus"
        :remote-files="remoteFiles"
        :remote-download-name="remoteDownloadName"
        :backup-loading="backupLoading"
        :webdav-test-loading="webdavTestLoading"
        :webdav-list-loading="webdavListLoading"
        :advanced-loading="advancedLoading"
        :archive-format="archiveFormat"
        :archive-password="archivePassword"
        @update:model-value="emit('update:modelValue', $event)"
        @update:archive-format="archiveFormat = $event"
        @update:archive-password="archivePassword = $event"
        @webdav-test="emit('webdav-test')"
        @webdav-list="emit('webdav-list')"
        @webdav-download="emit('webdav-download', $event)"
        @backup-export="emit('backup-export', archiveOptions())"
      />
    </div>

    <!-- TAB 2: 定时与生命周期 -->
    <div v-show="activeTab === 'auto'" class="space-y-4">
      <div class="p-4 bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] rounded-[var(--sp-radius-lg)] space-y-4">
        <div class="flex items-center justify-between gap-3">
          <div>
            <label class="text-xs font-medium text-[var(--sp-text-secondary)] block" for="settings-auto-backup-switch">{{ t('settings.autoBackup') }}</label>
            <p id="settings-auto-backup-desc" class="text-[11px] text-[var(--sp-text-muted)] mt-0.5 leading-relaxed">{{ t('settings.autoBackupDesc') }}</p>
          </div>
          <button
            id="settings-auto-backup-switch"
            type="button"
            class="ui-switch shrink-0"
            role="switch"
            :aria-label="t('settings.autoBackup')"
            :aria-checked="modelValue.autoBackupEnabled"
            aria-describedby="settings-auto-backup-desc"
            :class="modelValue.autoBackupEnabled ? 'ui-switch-on' : ''"
            @click="update('autoBackupEnabled', !modelValue.autoBackupEnabled)"
          >
            <span class="ui-switch-knob" />
          </button>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-2">
          <div class="space-y-1">
            <label class="text-xs text-[var(--sp-text-secondary)]" for="settings-auto-backup-interval" :title="t('settings.autoBackupIntervalHint')">{{ t('settings.autoBackupInterval') }}</label>
            <input
              id="settings-auto-backup-interval"
              :value="modelValue.autoBackupInterval"
              @input="onNumberInput('autoBackupInterval', $event)"
              type="number"
              min="1"
              max="168"
              :title="t('settings.autoBackupIntervalHint')"
              aria-describedby="settings-auto-backup-interval-hint"
              class="ui-input"
              :disabled="!modelValue.autoBackupEnabled"
            />
            <span id="settings-auto-backup-interval-hint" class="sr-only">{{ t('settings.autoBackupIntervalHint') }}</span>
          </div>
          <div class="space-y-1">
            <label class="text-xs text-[var(--sp-text-secondary)]" for="settings-auto-backup-keep" :title="t('settings.autoBackupKeepHint')">{{ t('settings.autoBackupKeep') }}</label>
            <input
              id="settings-auto-backup-keep"
              :value="modelValue.autoBackupKeep"
              @input="onNumberInput('autoBackupKeep', $event)"
              type="number"
              min="1"
              max="30"
              :title="t('settings.autoBackupKeepHint')"
              aria-describedby="settings-auto-backup-keep-hint"
              class="ui-input"
              :disabled="!modelValue.autoBackupEnabled"
            />
            <span id="settings-auto-backup-keep-hint" class="sr-only">{{ t('settings.autoBackupKeepHint') }}</span>
          </div>
        </div>

        <button
          type="button"
          class="ui-btn-secondary w-full !py-2 !text-xs mt-2"
          :disabled="advancedLoading"
          @click="emit('save-advanced')"
        >
          {{ advancedLoading ? t('common.saving') : t('settings.saveBackupSettings') }}
        </button>
      </div>

      <!-- 本地自动备份记录展示 -->
      <div v-if="backupStatus?.local_auto_backups?.length" class="space-y-2 pt-2">
        <h4 class="text-xs font-medium text-[var(--sp-text-secondary)]">{{ t('settings.localAutoBackups') }}</h4>
        <div class="space-y-1.5 max-h-40 overflow-y-auto">
          <div
            v-for="b in backupStatus.local_auto_backups"
            :key="b.name"
            class="flex items-center justify-between p-2 rounded bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] text-xs font-mono"
          >
            <span class="truncate">{{ b.name }}</span>
            <span class="text-[var(--sp-text-muted)] text-[11px] shrink-0">{{ b.size_human }}</span>
          </div>
        </div>
      </div>
    </div>

    <!-- TAB 3: 完整数据备份与配置迁移 -->
    <div v-show="activeTab === 'migrate'">
      <DataBackupActionsPanel
        :data-loading="dataLoading"
        :backup-loading="backupLoading"
        @backup-download="emit('backup-download', archiveOptions())"
        @archive-import="onArchiveImport"
        @export-json="emit('export-json')"
        @import-json="emit('import-json', $event)"
      />
    </div>

    <!-- 灾难恢复指引模态框 -->
    <DataRestoreGuideModal
      :open="showRestoreModal"
      :data-dir="backupStatus?.data_dir"
      @close="showRestoreModal = false"
    />
  </section>
</template>
