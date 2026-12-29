/**
 * 系统设置页编排器：组合数据加载、分段脏检查、保存动作、备份与版本检查。
 * Settings.vue 仅负责布局与子组件接线。
 */
import { onMounted } from 'vue'
import { useI18n } from './useI18n'
import {
  buildAdvancedPayload as buildAdvancedPayloadOf,
  buildAiRuntimePayload as buildAiRuntimePayloadOf,
  buildBackupPayload as buildBackupPayloadOf,
  buildBotPayload as buildBotPayloadOf,
  buildGeneralPayload as buildGeneralPayloadOf,
} from '../lib/settings-form'
import { useSettingsVersionCheck } from './useSettingsVersionCheck'
import { useSettingsBackup } from './useSettingsBackup'
import { useSettingsSave } from './useSettingsSave'
import { useSettingsData } from './useSettingsData'
import { useSettingsDirty } from './useSettingsDirty'

export function useSettingsPage() {
  const { t } = useI18n()

  const data = useSettingsData()
  const version = useSettingsVersionCheck()

  const buildGeneralPayload = () => buildGeneralPayloadOf(data.settings.value)
  const buildBotPayload = () => buildBotPayloadOf(data.settings.value)
  const buildAdvancedPayload = () => buildAdvancedPayloadOf(data.settings.value)
  const buildAiRuntimePayload = () => buildAiRuntimePayloadOf(data.settings.value)
  const buildBackupPayload = () => buildBackupPayloadOf(data.settings.value)

  let reloadAll: () => Promise<void> = async () => {}

  const dirty = useSettingsDirty({
    settings: data.settings,
    tgConfig: data.tgConfig,
    aiConfig: data.aiConfig,
    reloadAll: () => reloadAll(),
  })

  const backup = useSettingsBackup({
    settings: data.settings,
    buildBackupPayload,
    markSectionClean: (section) => dirty.markSectionClean(section),
  })

  const save = useSettingsSave({
    tgConfig: data.tgConfig,
    tgHasApiHash: data.tgHasApiHash,
    tgApiHashMasked: data.tgApiHashMasked,
    aiConfig: data.aiConfig,
    aiKeyDecryptFailed: data.aiKeyDecryptFailed,
    aiPrimarySource: data.aiPrimarySource,
    replyAiKeyDecryptFailed: data.replyAiKeyDecryptFailed,
    replyAiSupported: data.replyAiSupported,
    primaryAiBaseline: data.primaryAiBaseline,
    replyAiBaseline: data.replyAiBaseline,
    aiConfigLoaded: data.aiConfigLoaded,
    isSectionDirty: dirty.isSectionDirty,
    jevDirty: dirty.jevDirty,
    saveJev: dirty.saveJev,
    buildGeneralPayload,
    buildBotPayload,
    buildAdvancedPayload,
    buildAiRuntimePayload,
    buildBackupPayload,
    markSectionClean: dirty.markSectionClean,
    afterBotTokenSaved: data.afterBotTokenSaved,
    afterWebdavSettingsSaved: backup.afterWebdavSettingsSaved,
    afterTgSaved: data.afterTgSaved,
    afterTgReset: data.afterTgReset,
    loadBackupStatus: backup.loadBackupStatus,
  })

  reloadAll = () =>
    data.loadAllSettings({
      setWebdavPasswordSet: (v) => {
        backup.webdavPasswordSet.value = v
      },
      loadBackupStatus: backup.loadBackupStatus,
      loadVersion: version.loadVersion,
      markAllClean: dirty.markAllClean,
    })

  onMounted(async () => {
    await reloadAll()
  })

  return {
    t,
    settings: data.settings,
    timezoneOptions: data.timezoneOptions,
    tgConfig: data.tgConfig,
    tgHasApiHash: data.tgHasApiHash,
    tgApiHashMasked: data.tgApiHashMasked,
    aiConfig: data.aiConfig,
    aiPrimarySource: data.aiPrimarySource,
    aiKeyDecryptFailed: data.aiKeyDecryptFailed,
    replyAiKeyDecryptFailed: data.replyAiKeyDecryptFailed,
    replyAiSupported: data.replyAiSupported,
    loading: save.loading,
    tgLoading: save.tgLoading,
    aiLoading: save.aiLoading,
    replyAiTestLoading: save.replyAiTestLoading,
    aiRuntimeLoading: save.aiRuntimeLoading,
    dataLoading: backup.dataLoading,
    backupLoading: backup.backupLoading,
    backupStatus: backup.backupStatus,
    runtimeStatus: data.runtimeStatus,
    memoryStats: data.memoryStats,
    advancedLoading: save.advancedLoading,
    botTestLoading: save.botTestLoading,
    pageLoading: data.pageLoading,
    loadFailed: data.loadFailed,
    /** 重新加载全局设置（失败重试入口） */
    reload: reloadAll,
    revealSecrets: data.revealSecrets,
    isDirty: dirty.isDirty,
    dirtyLabels: dirty.dirtyLabels,
    dirtySectionItems: dirty.dirtySectionItems,
    discardAllChanges: dirty.discardAllChanges,
    setJevDirty: dirty.setJevDirty,
    registerJevSave: dirty.registerJevSave,
    appVersion: version.appVersion,
    versionLoading: version.versionLoading,
    checkLoading: version.checkLoading,
    versionBanner: version.versionBanner,
    botLoading: save.botLoading,
    keepaliveLoading: save.keepaliveLoading,
    saveAllLoading: save.saveAllLoading,
    webdavTestLoading: backup.webdavTestLoading,
    webdavListLoading: backup.webdavListLoading,
    remoteWebdavFiles: backup.remoteWebdavFiles,
    webdavPasswordSet: backup.webdavPasswordSet,
    botTokenSet: data.botTokenSet,
    appriseUrlsSet: data.appriseUrlsSet,
    proxySet: data.proxySet,
    remoteDownloadName: backup.remoteDownloadName,
    saveSettings: save.saveSettings,
    runKeepaliveNow: save.runKeepaliveNow,
    saveBotSettings: save.saveBotSettings,
    saveAdvancedSettings: save.saveAdvancedSettings,
    saveAllSettings: save.saveAllSettings,
    testBot: save.testBot,
    saveTgConfig: save.saveTgConfig,
    resetTgConfig: save.resetTgConfig,
    saveAiConfig: save.saveAiConfig,
    saveAiRuntime: save.saveAiRuntime,
    testAi: save.testAi,
    testReplyAi: save.testReplyAi,
    handleExport: backup.handleExport,
    handleImportFile: backup.handleImportFile,
    handleBackupExport: backup.handleBackupExport,
    handleDirectDownloadBackup: backup.handleDirectDownloadBackup,
    handleArchiveImport: backup.handleArchiveImport,
    handleWebdavTest: backup.handleWebdavTest,
    handleListRemoteBackups: backup.handleListRemoteBackups,
    handleDownloadRemoteBackup: backup.handleDownloadRemoteBackup,
    afterWebdavSettingsSaved: backup.afterWebdavSettingsSaved,
    handleCheckUpdate: version.handleCheckUpdate,
    toggleReveal: data.toggleReveal,
  }
}
