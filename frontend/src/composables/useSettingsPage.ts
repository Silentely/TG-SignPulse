/**
 * 系统设置页业务逻辑：加载/保存/脏检查/备份/版本检查。
 * Settings.vue 仅负责布局与子组件接线。
 */
import { ref, onMounted, onUnmounted, computed } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import {
  getGlobalSettings,
  getTelegramConfig,
  getAIConfig,
  getRuntimeStatus,
  getMemoryStats,
} from '../lib/api'
import { getAuthToken } from '../lib/api/core'
import { fetchFreshQuery } from '../lib/query-client'
import { queryKeys } from '../lib/query-keys'
import type { RuntimeStatus, MemoryStatsResponse } from '../lib/api'
import { useI18n } from './useI18n'
import { useToast } from './useToast'
import { useConfirm } from './useConfirm'
import { resolveApiErrorMessage } from '../lib/notify'
import { setPanelTimezone } from '../lib/datetime'
import { devLog } from '../lib/devLog'
import {
  applyGlobalSettingsToForm,
  buildAdvancedPayload as buildAdvancedPayloadOf,
  buildAiRuntimePayload as buildAiRuntimePayloadOf,
  buildBackupPayload as buildBackupPayloadOf,
  buildBotPayload as buildBotPayloadOf,
  buildGeneralPayload as buildGeneralPayloadOf,
  dirtySectionLabels,
  isAnySectionDirty,
  snapAllSections,
  type SettingsSection,
  type SettingsFormState,
  type TgFormState,
  type AiFormState,
} from '../lib/settings-form'
import { useSettingsVersionCheck } from './useSettingsVersionCheck'
import { useSettingsBackup } from './useSettingsBackup'
import { useSettingsSave } from './useSettingsSave'

export function useSettingsPage() {
  const { t } = useI18n()
  const toast = useToast()
  const { confirm } = useConfirm()

  const settings = ref<SettingsFormState>({
    checkInterval: '',
    logDays: 7,
    dataDir: '',
    proxy: '',
    proxyClearRequested: false,
    requireProxyForTelegram: false,
    concurrency: 1,
    deviceKeepaliveEnabled: true,
    deviceKeepaliveIntervalDays: 30,
    botEnabled: false,
    botLoginNotify: false,
    botTaskFailure: false,
    botTaskSuccess: false,
    quietEnabled: false,
    quietStart: '23:00',
    quietEnd: '07:00',
    botToken: '',
    botChatId: '',
    botThreadId: '',
    chatopsEnabled: false,
    chatopsAdminIds: '',
    appriseUrls: '',
    appriseUrlsClearRequested: false,
    timezone: 'Asia/Hong_Kong',
    execTimeout: '' as string | number,
    accountCooldown: '' as string | number,
    flowRetry: '' as string | number,
    historyMaxAge: '' as string | number,
    aiVisionTimeout: '' as string | number,
    aiVisionRetry: '' as string | number,
    aiVisionReasoningEffort: '',
    autoBackupEnabled: false,
    autoBackupInterval: 24,
    autoBackupKeep: 3,
    webdavUrl: '',
    webdavUsername: '',
    webdavPassword: '',
    webdavRemoteDir: 'tg-signpulse-backups',
    webdavSkipSslVerify: false,
    webdavAllowPrivate: false,
    backupTarget: 'auto',
    executionEngine: 'v4',
  })

  // 时区选项列表
  const timezoneOptions = [
    { label: 'Asia/Shanghai (UTC+8)', value: 'Asia/Shanghai' },
    { label: 'Asia/Hong_Kong (UTC+8)', value: 'Asia/Hong_Kong' },
    { label: 'Asia/Tokyo (UTC+9)', value: 'Asia/Tokyo' },
    { label: 'Asia/Seoul (UTC+9)', value: 'Asia/Seoul' },
    { label: 'Asia/Singapore (UTC+8)', value: 'Asia/Singapore' },
    { label: 'Asia/Taipei (UTC+8)', value: 'Asia/Taipei' },
    { label: 'Asia/Bangkok (UTC+7)', value: 'Asia/Bangkok' },
    { label: 'Asia/Dubai (UTC+4)', value: 'Asia/Dubai' },
    { label: 'Asia/Kolkata (UTC+5:30)', value: 'Asia/Kolkata' },
    { label: 'Australia/Sydney (UTC+10/+11)', value: 'Australia/Sydney' },
    { label: 'America/New_York (UTC-5/-4)', value: 'America/New_York' },
    { label: 'America/Chicago (UTC-6/-5)', value: 'America/Chicago' },
    { label: 'America/Denver (UTC-7/-6)', value: 'America/Denver' },
    { label: 'America/Los_Angeles (UTC-8/-7)', value: 'America/Los_Angeles' },
    { label: 'America/Sao_Paulo (UTC-3)', value: 'America/Sao_Paulo' },
    { label: 'Europe/London (UTC+0/+1)', value: 'Europe/London' },
    { label: 'Europe/Berlin (UTC+1/+2)', value: 'Europe/Berlin' },
    { label: 'Europe/Paris (UTC+1/+2)', value: 'Europe/Paris' },
    { label: 'Europe/Moscow (UTC+3)', value: 'Europe/Moscow' },
    { label: 'Africa/Cairo (UTC+2)', value: 'Africa/Cairo' },
    { label: 'Pacific/Auckland (UTC+12/+13)', value: 'Pacific/Auckland' },
    { label: 'UTC', value: 'UTC' },
  ]

  const tgConfig = ref<TgFormState>({
    api_id: '',
    api_hash: ''
  })
  /** 全局 API Hash 已保存（GET 仅返回脱敏值） */
  const tgHasApiHash = ref(false)
  const tgApiHashMasked = ref('')
  const afterTgSaved = () => {
    tgHasApiHash.value = true
    tgApiHashMasked.value = ''
    tgConfig.value.api_hash = ''
  }
  const afterTgReset = () => {
    tgHasApiHash.value = false
    tgApiHashMasked.value = ''
  }

  const aiConfig = ref<AiFormState>({
    provider: 'openai',
    cloudflare_account_id: '',
    cloudflare_account_id_masked: null,
    base_url: '',
    model: 'gpt-5-nano',
    api_key: '',
    api_key_masked: null,
    fallback_providers: []
  })
  /** 服务端 AI Key 解密失败标记（APP_SECRET_KEY 不匹配） */
  const aiKeyDecryptFailed = ref(false)
  /** 服务端 AI 配置是否已成功加载（决定保存时是否提交备用节点，避免误清空） */
  const aiConfigLoaded = ref(false)

  const runtimeStatus = ref<RuntimeStatus | null>(null)
  const memoryStats = ref<MemoryStatsResponse | null>(null)
  const pageLoading = ref(true)
  /** 全局设置加载失败标记：失败时展示错误态与重试，而非默认空表单 */
  const loadFailed = ref(false)
  // 卸载标记：异步加载期间离开页面时停止后续副作用
  let disposed = false
  const botTokenSet = ref(false)
  const appriseUrlsSet = ref(false)
  /** 全局代理是否已配置（服务端不回传代理明文） */
  const proxySet = ref(false)
  const afterBotTokenSaved = () => {
    if (settings.value.botToken) {
      botTokenSet.value = true
      settings.value.botToken = ''
    }
    if (settings.value.appriseUrlsClearRequested) {
      appriseUrlsSet.value = false
      settings.value.appriseUrlsClearRequested = false
      settings.value.appriseUrls = ''
    } else if ((settings.value.appriseUrls || '').trim()) {
      appriseUrlsSet.value = true
      settings.value.appriseUrls = ''
    }
  }
  /** 密钥字段显隐（默认隐藏） */
  const revealSecrets = ref({
    tgApiHash: false,
    aiKey: false,
    botToken: false,
  })

  /** JEV 独立组件脏状态与全量保存钩子 */
  const jevDirty = ref(false)
  let saveJevHandler: (() => Promise<boolean>) | null = null
  const setJevDirty = (dirty: boolean) => {
    jevDirty.value = dirty
  }
  const registerJevSave = (fn: (() => Promise<boolean>) | null) => {
    saveJevHandler = fn
  }

  /** 分段脏检查基线（分块保存只清对应段） */
  const sectionBaseline = ref<Record<SettingsSection, string> | null>(null)

  const currentSectionSnaps = () =>
    snapAllSections(settings.value, tgConfig.value, aiConfig.value)

  const markAllClean = () => {
    sectionBaseline.value = currentSectionSnaps()
  }

  const markSectionClean = (section: SettingsSection) => {
    if (!sectionBaseline.value) {
      markAllClean()
      return
    }
    sectionBaseline.value = {
      ...sectionBaseline.value,
      [section]: snapSectionFor(section),
    }
  }

  const snapSectionFor = (section: SettingsSection) =>
    currentSectionSnaps()[section]

  const isDirty = computed(() =>
    isAnySectionDirty(sectionBaseline.value, currentSectionSnaps()) || jevDirty.value,
  )

  const dirtyLabels = computed(() => {
    const labels = dirtySectionLabels(sectionBaseline.value, currentSectionSnaps(), {
      general: t('settings.general'),
      bot: t('settings.botNotify'),
      // advanced 段仅含备份/WebDAV（数据管理）
      advanced: t('settings.dataManagement'),
      tg: t('settings.tgApi'),
      ai: t('settings.aiConfig'),
      runtime: t('settings.taskRuntime'),
    })
    if (jevDirty.value) {
      labels.push(t('settings.jevConfig'))
    }
    return labels
  })

  const dirtySectionItems = computed<Array<{ section: string; label: string }>>(() => {
    const snaps = currentSectionSnaps()
    const baseline = sectionBaseline.value
    const list: Array<{ section: string; label: string }> = []
    if (baseline) {
      const mapping: Array<[SettingsSection, string, string]> = [
        ['general', 'general', t('settings.general')],
        ['tg', 'tg', t('settings.tgApi')],
        ['advanced', 'data', t('settings.dataManagement')],
        ['ai', 'ai', t('settings.aiConfig')],
        ['bot', 'notify', t('settings.botNotify')],
        ['runtime', 'runtime', t('settings.taskRuntime')],
      ]
      for (const [key, sectionId, label] of mapping) {
        if (baseline[key] !== snaps[key]) {
          list.push({ section: sectionId, label })
        }
      }
    }
    if (jevDirty.value) {
      list.push({ section: 'jev', label: t('settings.jevConfig') })
    }
    return list
  })

  const discardAllChanges = async () => {
    if (!isDirty.value) return
    const ok = await confirm({
      title: t('settings.discardAllChanges'),
      message: t('settings.discardAllConfirm'),
      confirmText: t('settings.discardAllChanges'),
      cancelText: t('common.cancel'),
      danger: true,
    })
    if (!ok) return
    jevDirty.value = false
    await loadAllSettings()
  }

  const onBeforeUnload = (e: BeforeUnloadEvent) => {
    if (!isDirty.value) return
    e.preventDefault()
    e.returnValue = ''
  }

  onBeforeRouteLeave(async () => {
    if (!isDirty.value) return true
    const ok = await confirm({
      title: t('settings.unsavedTitle'),
      message: t('settings.unsavedMessage'),
      confirmText: t('settings.leaveAnyway'),
      danger: true,
    })
    return ok
  })

  const {
    appVersion,
    versionLoading,
    checkLoading,
    versionBanner,
    loadVersion,
    handleCheckUpdate,
  } = useSettingsVersionCheck()

  const buildGeneralPayload = () => buildGeneralPayloadOf(settings.value)
  const buildBotPayload = () => buildBotPayloadOf(settings.value)
  const buildAdvancedPayload = () => buildAdvancedPayloadOf(settings.value)
  const buildAiRuntimePayload = () => buildAiRuntimePayloadOf(settings.value)
  const buildBackupPayload = () => buildBackupPayloadOf(settings.value)

  const {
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
  } = useSettingsBackup({
    settings,
    buildBackupPayload,
    markSectionClean: (section) => markSectionClean(section),
  })

  const {
    loading,
    botLoading,
    advancedLoading,
    saveAllLoading,
    tgLoading,
    aiLoading,
    aiRuntimeLoading,
    botTestLoading,
    keepaliveLoading,
    saveSettings,
    runKeepaliveNow,
    saveBotSettings,
    saveAdvancedSettings,
    saveAllSettings,
    saveAiRuntime,
    testBot,
    saveTgConfig,
    resetTgConfig,
    saveAiConfig,
    testAi,
  } = useSettingsSave({
    tgConfig,
    tgHasApiHash,
    tgApiHashMasked,
    aiConfig,
    aiKeyDecryptFailed,
    aiConfigLoaded,
    jevDirty,
    saveJev: () => (jevDirty.value && saveJevHandler ? saveJevHandler() : Promise.resolve(true)),
    buildGeneralPayload,
    buildBotPayload,
    buildAdvancedPayload,
    buildAiRuntimePayload,
    buildBackupPayload,
    markSectionClean,
    afterBotTokenSaved,
    afterWebdavSettingsSaved,
    afterTgSaved,
    afterTgReset,
    loadBackupStatus,
  })

  const loadAllSettings = async () => {
    const token = getAuthToken()
    if (!token) {
      pageLoading.value = false
      return
    }

    try {
      const [res, tgRes, aiRes] = await Promise.all([
        fetchFreshQuery(queryKeys.settings.global(), () => getGlobalSettings(token)),
        getTelegramConfig(token).catch(() => null),
        getAIConfig(token).catch(() => null)
      ])
      const flags = applyGlobalSettingsToForm(settings.value, res)
      botTokenSet.value = flags.botTokenSet
      appriseUrlsSet.value = flags.appriseUrlsSet
      webdavPasswordSet.value = flags.webdavPasswordSet
      proxySet.value = flags.proxySet
      // 同步面板展示时区：Settings 加载后，Dashboard/Logs 等页的时间格式跟随
      setPanelTimezone(res.timezone)

      if (tgRes) {
        tgHasApiHash.value = !!tgRes.has_api_hash
        tgApiHashMasked.value = tgRes.api_hash || ''
        if (tgRes.is_custom) {
          tgConfig.value.api_id = tgRes.api_id
          // GET 只返回脱敏 Hash，输入框保持空白；留空保存表示保留现有值
          tgConfig.value.api_hash = ''
        }
      }

      if (aiRes && aiRes.has_config) {
        aiConfig.value.provider = aiRes.provider || 'openai'
        aiConfig.value.cloudflare_account_id = ''
        aiConfig.value.cloudflare_account_id_masked = aiRes.cloudflare_account_id_masked ?? null
        aiConfig.value.base_url = aiRes.base_url || ''
        aiConfig.value.model = aiRes.model || (
          aiConfig.value.provider === 'cloudflare'
            ? '@cf/meta/llama-3.2-11b-vision-instruct'
            : 'gpt-5-nano'
        )
        aiConfig.value.api_key_masked = aiRes.api_key_masked ?? null
        aiConfig.value.allow_private_endpoints = !!aiRes.allow_private_endpoints
        aiKeyDecryptFailed.value = !!aiRes.api_key_decrypt_failed
        aiConfig.value.fallback_providers = (aiRes.fallback_providers || []).map(
          (p) => ({
            id: p.id,
            provider: p.provider,
            base_url: p.base_url || '',
            model: p.model || '',
            api_key: '',
            api_key_masked: p.api_key_masked ?? null
          })
        )
        aiConfigLoaded.value = true
      } else {
        aiKeyDecryptFailed.value = false
        aiConfig.value.fallback_providers = []
        // 未成功读取到 AI 配置：标记为未加载，保存时不得提交空备用节点覆盖服务端
        aiConfigLoaded.value = !!aiRes
      }

      // 运行信息互不依赖，并行请求可以减少设置页首屏等待；单项失败仍然降级。
      const [backupResult, runtimeResult, memoryResult, versionResult] =
        await Promise.allSettled([
          loadBackupStatus(token),
          getRuntimeStatus(token),
          getMemoryStats(token),
          loadVersion(token),
        ])
      if (backupResult.status === 'rejected') {
        devLog.error('Failed to load backup status', backupResult.reason)
      }
      if (runtimeResult.status === 'fulfilled') {
        runtimeStatus.value = runtimeResult.value
      } else {
        devLog.error('Failed to load runtime status', runtimeResult.reason)
      }
      if (memoryResult.status === 'fulfilled') {
        memoryStats.value = memoryResult.value
      } else {
        devLog.error('Failed to load memory stats', memoryResult.reason)
      }
      if (versionResult.status === 'rejected') {
        devLog.error('Failed to load app version', versionResult.reason)
      }
      if (disposed) return // 加载期间已卸载：不再标记干净或注册监听
      markAllClean()
      loadFailed.value = false
    } catch (e: unknown) {
      devLog.error('Failed to load settings', e)
      loadFailed.value = true
      toast.error(resolveApiErrorMessage(e, 'settings.loadFailed'))
    } finally {
      if (!disposed) pageLoading.value = false
    }
  }

  onMounted(async () => {
    // 同步注册 beforeunload：避免异步加载期间卸载导致监听器永久泄漏
    window.addEventListener('beforeunload', onBeforeUnload)
    await loadAllSettings()
  })

  onUnmounted(() => {
    disposed = true
    window.removeEventListener('beforeunload', onBeforeUnload)
  })


  const toggleReveal = (key: 'tgApiHash' | 'aiKey' | 'botToken') => {
    revealSecrets.value = {
      ...revealSecrets.value,
      [key]: !revealSecrets.value[key],
    }
  }

  return {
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
    /** 重新加载全局设置（失败重试入口） */
    reload: loadAllSettings,
    revealSecrets,
    isDirty,
    dirtyLabels,
    dirtySectionItems,
    discardAllChanges,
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
    webdavPasswordSet,
    botTokenSet,
    appriseUrlsSet,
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
    afterWebdavSettingsSaved,
    handleCheckUpdate,
    toggleReveal,
  }
}
