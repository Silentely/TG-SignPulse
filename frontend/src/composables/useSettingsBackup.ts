/**
 * 设置页：配置导入导出、WebDAV 备份与完整备份。
 */
import { ref, type Ref } from 'vue'
import {
  exportAllConfigs,
  importAllConfigs,
  importConfigPreview,
  getBackupStatus,
  exportBackupArchive,
  importBackupArchive,
  testWebdavBackup,
  listWebdavBackupFiles,
  downloadWebdavBackup,
  saveGlobalSettings,
  type BackupStatus,
  type BackupArchiveOptions,
  type RemoteBackupFile,
} from '../lib/api'
import { getAuthToken } from '../lib/api/core'
import { downloadBlob } from '../lib/download'
import { useI18n } from './useI18n'
import { useConfirm } from './useConfirm'
import { resolveApiErrorMessage } from '../lib/notify'
import type { SettingsFormState } from '../lib/settings-form'
import { useSettingsAction } from './useSettingsAction'

export function useSettingsBackup(options: {
  settings: Ref<SettingsFormState>
  buildBackupPayload: () => Record<string, unknown>
  markSectionClean: (section: 'advanced') => void
}) {
  const { t } = useI18n()
  const { confirm } = useConfirm()
  const { notifySuccess, notifyError, runSettingAction } = useSettingsAction()

  const dataLoading = ref(false)
  const backupLoading = ref(false)
  const backupStatus = ref<BackupStatus | null>(null)
  const webdavTestLoading = ref(false)
  const webdavListLoading = ref(false)
  const remoteWebdavFiles = ref<RemoteBackupFile[]>([])
  const webdavPasswordSet = ref(false)
  const remoteDownloadName = ref('')

  const validateWebdavForm = (): boolean => {
    if (!options.settings.value.webdavUrl.trim()) {
      notifyError(t('settings.webdavRequired'))
      return false
    }
    if (!options.settings.value.webdavUsername.trim()) {
      notifyError(t('settings.webdavUsernameRequired'))
      return false
    }
    if (!options.settings.value.webdavPassword && !webdavPasswordSet.value) {
      notifyError(t('settings.webdavPasswordRequired'))
      return false
    }
    return true
  }

  const afterWebdavSettingsSaved = () => {
    if (options.settings.value.webdavPassword) {
      webdavPasswordSet.value = true
      options.settings.value.webdavPassword = ''
    }
  }

  const saveWebdavBackupSection = async (token: string) => {
    await saveGlobalSettings(token, options.buildBackupPayload())
    afterWebdavSettingsSaved()
    options.markSectionClean('advanced')
  }

  const loadBackupStatus = async (token?: string) => {
    backupStatus.value = await getBackupStatus(token)
  }

  const handleExport = () =>
    runSettingAction({ loading: dataLoading, fallbackErrorKey: 'settings.exportFailed' }, async () => {
      const jsonStr = await exportAllConfigs()
      const blob = new Blob([jsonStr], { type: 'application/json' })
      downloadBlob(blob, `tg-signpulse-export-${new Date().toISOString().split('T')[0]}.json`)
      notifySuccess(t('settings.exportSuccess'))
    })

  const handleListRemoteBackups = async () => {
    if (!options.settings.value.webdavUrl.trim()) {
      notifyError(t('settings.webdavRequired'))
      return
    }
    await runSettingAction(
      {
        loading: webdavListLoading,
        fallbackErrorKey: 'settings.webdavListFailed',
        onError: () => {
          remoteWebdavFiles.value = []
        },
      },
      async () => {
        const token = getAuthToken()
        await saveWebdavBackupSection(token)
        const res = await listWebdavBackupFiles()
        if (!res.success) {
          remoteWebdavFiles.value = []
          notifyError(res.message || t('settings.webdavListFailed'))
          return
        }
        remoteWebdavFiles.value = res.files || []
        notifySuccess(
          res.message ||
            (remoteWebdavFiles.value.length
              ? t('settings.webdavListOk')
              : t('settings.webdavListEmpty')),
        )
      },
    )
  }

  const handleDownloadRemoteBackup = async (name: string) => {
    if (!name) return
    remoteDownloadName.value = name
    try {
      await runSettingAction({ fallbackErrorKey: 'settings.webdavDownloadFailed' }, async () => {
        const res = await downloadWebdavBackup(name)
        notifySuccess(`${t('settings.webdavDownloadOk')}: ${res.filename}`)
      })
    } finally {
      remoteDownloadName.value = ''
    }
  }

  const handleBackupExport = async (
    target: 'auto' | 'webdav' | 'download' = 'webdav',
    archiveOpts?: BackupArchiveOptions,
  ) => {
    if (target !== 'download' && !validateWebdavForm()) return
    await runSettingAction(
      { loading: backupLoading, fallbackErrorKey: 'settings.backupExportFailed' },
      async () => {
        const token = getAuthToken()
        if (target !== 'download') {
          await saveWebdavBackupSection(token)
        }
        const res = await exportBackupArchive(token, target, archiveOpts)
        if (res.mode === 'download') {
          notifySuccess(t('settings.backupExportSuccess'))
        } else {
          const label = t('settings.backupWebdavSuccess')
          notifySuccess(res.filename ? `${label}: ${res.filename}` : label)
        }
        try {
          backupStatus.value = await getBackupStatus(token)
        } catch {
          /* ignore refresh errors */
        }
      },
    )
  }

  const handleDirectDownloadBackup = (archiveOpts?: BackupArchiveOptions) =>
    handleBackupExport('download', archiveOpts)

  const handleArchiveImport = (file: File, password?: string) =>
    runSettingAction(
      { loading: backupLoading, fallbackErrorKey: 'settings.backupImportFailed', rethrow: true },
      async () => {
        const res = await importBackupArchive(file, password)
        notifySuccess(res.message || t('settings.backupImportSuccess'))
        try {
          backupStatus.value = await getBackupStatus()
        } catch {
          /* ignore refresh errors */
        }
        return res
      },
    )

  const handleWebdavTest = async () => {
    if (!validateWebdavForm()) return
    await runSettingAction(
      { loading: webdavTestLoading, fallbackErrorKey: 'settings.webdavTestFailed' },
      async () => {
        const token = getAuthToken()
        await saveWebdavBackupSection(token)
        const res = await testWebdavBackup()
        if (res.success) {
          notifySuccess(res.message || t('settings.webdavTestOk'))
          try {
            await loadBackupStatus()
          } catch {
            // non-blocking
          }
        } else {
          notifyError(res.message || t('settings.webdavTestFailed'))
        }
      },
    )
  }

  const handleImportFile = async (file: File) => {
    const token = getAuthToken()
    const reader = new FileReader()
    reader.onerror = () => {
      notifyError(resolveApiErrorMessage(reader.error, 'settings.importFailed'))
    }
    reader.onload = async (ev) => {
      const jsonStr = ev.target?.result as string
      await runSettingAction(
        { loading: dataLoading, fallbackErrorKey: 'settings.importFailed' },
        async () => {
          const preview = await importConfigPreview(token, jsonStr)
          if (preview.errors?.length) {
            notifyError(`${t('settings.importFailed')}: ${preview.errors.slice(0, 2).join('; ')}`)
            return
          }
          const conflictHint = preview.conflicts?.length
            ? `\n${t('settings.importConflicts')}: ${preview.conflicts.slice(0, 5).join(', ')}${preview.conflicts.length > 5 ? '…' : ''}`
            : ''
          const ok = await confirm({
            title: t('settings.importPreviewTitle'),
            message: `signs=${preview.signs_count}, monitors=${preview.monitors_count}, settings=${(preview.settings_keys || []).join(',') || '-'}${conflictHint}`,
            confirmText: t('common.continue'),
            danger: Boolean(preview.conflicts?.length),
          })
          if (!ok) return
          const result = await importAllConfigs(token, jsonStr, true)
          const warnings = result.warnings || []
          const errors = result.errors || []
          const summary = [
            result.message,
            warnings.length ? warnings.slice(0, 3).join('; ') : '',
            errors.length ? errors.slice(0, 3).join('; ') : '',
          ]
            .filter(Boolean)
            .join(' · ')
          if (errors.length) {
            notifyError(`${t('settings.importWithErrors')}: ${summary}`)
          } else if (warnings.length) {
            notifySuccess(`${t('settings.importPartial')}: ${summary}`)
          } else {
            notifySuccess(t('settings.importSuccess'))
          }
        },
      )
    }
    reader.readAsText(file)
  }

  return {
    dataLoading,
    backupLoading,
    backupStatus,
    webdavTestLoading,
    webdavListLoading,
    remoteWebdavFiles,
    webdavPasswordSet,
    remoteDownloadName,
    afterWebdavSettingsSaved,
    handleExport,
    handleListRemoteBackups,
    handleDownloadRemoteBackup,
    handleBackupExport,
    handleDirectDownloadBackup,
    handleArchiveImport,
    handleWebdavTest,
    handleImportFile,
    loadBackupStatus,
  }
}
