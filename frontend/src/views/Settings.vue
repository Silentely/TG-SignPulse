<script setup lang="ts">
import { defineAsyncComponent, ref, watch } from 'vue'
import GeneralSettings from '../components/settings/GeneralSettings.vue'
import TelegramApiSettings from '../components/settings/TelegramApiSettings.vue'
import TaskRuntimeSettings from '../components/settings/TaskRuntimeSettings.vue'
import PageRetry from '../components/PageRetry.vue'
import { useSettingsPage } from '../composables/useSettingsPage'

const AiSettings = defineAsyncComponent(() => import('../components/settings/AiSettings.vue').then((m) => m.default))
const JevSettings = defineAsyncComponent(() => import('../components/settings/JevSettings.vue').then((m) => m.default))
const BotNotifySettings = defineAsyncComponent(() => import('../components/settings/BotNotifySettings.vue').then((m) => m.default))
const DataManagementSettings = defineAsyncComponent(() => import('../components/settings/DataManagementSettings.vue').then((m) => m.default))
const DataDictSettings = defineAsyncComponent(() => import('../components/settings/DataDictSettings.vue').then((m) => m.default))
const RuntimeDiagnosticsSettings = defineAsyncComponent(() => import('../components/settings/RuntimeDiagnosticsSettings.vue'))
const AboutSettings = defineAsyncComponent(() => import('../components/settings/AboutSettings.vue').then((m) => m.default))

const {
  t,
  settings,
  timezoneOptions,
  tgConfig,
  tgHasApiHash,
  tgApiHashMasked,
  aiConfig,
  aiKeyDecryptFailed,
  loading,
  tgLoading,
  aiLoading,
  aiRuntimeLoading,
  dataLoading,
  backupLoading,
  backupStatus,
  runtimeStatus,
  memoryStats,
  advancedLoading,
  botTestLoading,
  pageLoading,
  loadFailed,
  revealSecrets,
  isDirty,
  dirtyLabels,
  setJevDirty,
  registerJevSave,
  appVersion,
  versionLoading,
  checkLoading,
  versionBanner,
  botLoading,
  keepaliveLoading,
  saveAllLoading,
  webdavTestLoading,
  webdavListLoading,
  remoteWebdavFiles,
  remoteWebdavMessage,
  webdavPasswordSet,
  botTokenSet,
  proxySet,
  remoteDownloadName,
  saveSettings,
  runKeepaliveNow,
  saveBotSettings,
  saveAdvancedSettings,
  saveAllSettings,
  testBot,
  saveTgConfig,
  resetTgConfig,
  saveAiConfig,
  saveAiRuntime,
  testAi,
  handleExport,
  handleImportFile,
  handleBackupExport,
  handleDirectDownloadBackup,
  handleArchiveImport,
  handleWebdavTest,
  handleListRemoteBackups,
  handleDownloadRemoteBackup,
  handleCheckUpdate,
  toggleReveal,
  reload: reloadData,
} = useSettingsPage()

const jevSettingsRef = ref<{ save?: () => Promise<boolean> } | null>(null)

watch(
  jevSettingsRef,
  (inst) => {
    const saveFn = inst?.save
    registerJevSave?.(typeof saveFn === 'function' ? () => saveFn() : null)
  },
  { immediate: true },
)
</script>

<template>
  <div class="max-w-7xl mx-auto pb-10">
    <div
      v-if="isDirty && !pageLoading"
      class="sticky top-[3.75rem] z-20 mb-4 flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-xs border border-[var(--sp-warning)]/40 bg-[var(--sp-warning-soft)] rounded-[var(--sp-radius)] backdrop-blur-md text-[var(--sp-text)] shadow-[var(--sp-shadow-sm)]"
      role="status"
    >
      <div class="min-w-0">
        <div class="font-medium text-[var(--sp-warning-text)]">{{ t('settings.unsavedBanner') }}</div>
        <div v-if="dirtyLabels.length" class="mt-0.5 text-[10px] text-[var(--sp-text-secondary)]">
          {{ t('settings.dirtySections') }}: {{ dirtyLabels.join(' · ') }}
        </div>
      </div>
      <button
        type="button"
        class="ui-btn-primary !px-3 !py-1.5 !text-xs shrink-0 cursor-pointer"
        :disabled="saveAllLoading || loading || botLoading || advancedLoading || tgLoading || aiLoading || aiRuntimeLoading"
        @click="saveAllSettings"
      >
        {{ saveAllLoading ? t('common.saving') : t('settings.saveAll') }}
      </button>
    </div>
    <div v-if="pageLoading" class="grid grid-cols-1 lg:grid-cols-2 gap-6" aria-busy="true">
      <div v-for="i in 4" :key="i" class="ui-card p-6 space-y-4">
        <div class="ui-skeleton h-5 w-32" />
        <div class="ui-skeleton h-3 w-48" />
        <div class="ui-skeleton h-10 w-full" />
        <div class="ui-skeleton h-10 w-full" />
        <div class="ui-skeleton h-10 w-2/3" />
      </div>
    </div>
    <!-- 加载失败：错误态 + 重试，而非渲染默认空表单 -->
    <div v-else-if="loadFailed" class="max-w-xl mx-auto my-12">
      <PageRetry @retry="reloadData" />
    </div>
    <div v-else class="space-y-6">

      <!-- 配置卡片双列平衡布局 -->
      <div class="grid grid-cols-1 lg:grid-cols-2 gap-6 items-start">
        <!-- 左列配置卡片：通用设置 + Telegram API + 数据管理 -->
        <div class="flex flex-col gap-6">
          <GeneralSettings
            v-model="settings"
            :timezone-options="timezoneOptions"
            :loading="loading"
            :keepalive-loading="keepaliveLoading"
            :proxy-set="proxySet"
            @save="saveSettings"
            @run-keepalive="runKeepaliveNow"
          />
          <TelegramApiSettings
            v-model="tgConfig"
            :reveal="{ tgApiHash: revealSecrets.tgApiHash }"
            :has-api-hash="tgHasApiHash"
            :api-hash-masked="tgApiHashMasked"
            :loading="tgLoading"
            @save="saveTgConfig"
            @reset="resetTgConfig"
            @toggle-reveal="toggleReveal"
          />
          <DataManagementSettings
            v-model="settings"
            :webdav-password-set="webdavPasswordSet"
            :backup-status="backupStatus"
            :remote-files="remoteWebdavFiles"
            :remote-message="remoteWebdavMessage"
            :remote-download-name="remoteDownloadName"
            :data-loading="dataLoading"
            :backup-loading="backupLoading"
            :webdav-test-loading="webdavTestLoading"
            :webdav-list-loading="webdavListLoading"
            :advanced-loading="advancedLoading"
            @export-json="handleExport"
            @import-json="handleImportFile"
            @backup-export="(opts) => handleBackupExport('webdav', opts)"
            @backup-download="(opts) => handleDirectDownloadBackup(opts)"
            @archive-import="(payload) => handleArchiveImport(payload.file, payload.password)"
            @webdav-test="handleWebdavTest"
            @webdav-list="handleListRemoteBackups"
            @webdav-download="handleDownloadRemoteBackup"
            @save-advanced="saveAdvancedSettings"
          />
        </div>

        <!-- 右列配置卡片：AI 配置 + JEV 语义接口 + Bot 通知 + 任务执行策略 -->
        <div class="flex flex-col gap-6">
          <AiSettings
            v-model:ai-model-value="aiConfig"
            :reveal="{ aiKey: revealSecrets.aiKey }"
            :ai-loading="aiLoading"
            :key-decrypt-failed="aiKeyDecryptFailed"
            @save-ai="saveAiConfig"
            @test-ai="testAi"
            @toggle-reveal="toggleReveal"
          />
          <JevSettings
            ref="jevSettingsRef"
            @update:dirty="setJevDirty?.($event)"
          />
          <BotNotifySettings
            v-model="settings"
            :bot-token-set="botTokenSet"
            :reveal="{ botToken: revealSecrets.botToken }"
            :bot-loading="botLoading"
            :bot-test-loading="botTestLoading"
            @save="saveBotSettings"
            @test="testBot"
            @toggle-reveal="toggleReveal"
          />
          <TaskRuntimeSettings
            v-model="settings"
            :loading="aiRuntimeLoading"
            @save="saveAiRuntime"
          />
        </div>
      </div>

      <!-- 素材数据字典（底部通栏，双栏展示使用概览与我的字典） -->
      <DataDictSettings />

      <RuntimeDiagnosticsSettings :runtime-status="runtimeStatus" />

      <!-- 关于与系统信息卡片（底部通栏） -->
      <AboutSettings
        :app-version="appVersion"
        :version-loading="versionLoading"
        :check-loading="checkLoading"
        :version-banner="versionBanner"
        :runtime-status="runtimeStatus"
        :memory-stats="memoryStats"
        @check-update="handleCheckUpdate(true)"
      />
    </div>
  </div>
</template>
