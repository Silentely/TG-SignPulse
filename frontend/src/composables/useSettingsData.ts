/**
 * 设置页数据状态与初始加载：表单状态、密钥显隐、全局/TG/AI/运行时信息拉取。
 */
import { onUnmounted, ref } from 'vue'
import {
  getGlobalSettings,
  getTelegramConfig,
  getAIConfig,
  getRuntimeStatus,
  getMemoryStats,
  type RuntimeStatus,
  type MemoryStatsResponse,
} from '../lib/api'
import { getAuthToken } from '../lib/api/core'
import { fetchFreshQuery } from '../lib/query-client'
import { queryKeys } from '../lib/query-keys'
import { resolveApiErrorMessage } from '../lib/notify'
import { setPanelTimezone } from '../lib/datetime'
import { devLog } from '../lib/devLog'
import {
  applyGlobalSettingsToForm,
  createDefaultReplyAiFormState,
  createDefaultSettingsFormState,
  snapPrimaryAiState,
  snapReplyAiState,
  TIMEZONE_OPTIONS,
  type SettingsFormState,
  type TgFormState,
  type AiFormState,
} from '../lib/settings-form'
import { useToast } from './useToast'

export function useSettingsData() {
  const toast = useToast()

  const settings = ref<SettingsFormState>(createDefaultSettingsFormState())
  const timezoneOptions = TIMEZONE_OPTIONS

  const tgConfig = ref<TgFormState>({
    api_id: '',
    api_hash: '',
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
    fallback_providers: [],
    reply_ai: createDefaultReplyAiFormState(),
  })
  const aiPrimarySource = ref<'env' | 'file' | 'none'>('none')
  /** 服务端 AI Key 解密失败标记（APP_SECRET_KEY 不匹配） */
  const aiKeyDecryptFailed = ref(false)
  const replyAiKeyDecryptFailed = ref(false)
  /** 后端是否支持 reply_ai 字段（兼容旧后端） */
  const replyAiSupported = ref(false)
  const primaryAiBaseline = ref(snapPrimaryAiState(aiConfig.value))
  const replyAiBaseline = ref(snapReplyAiState(createDefaultReplyAiFormState()))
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
    replyAiKey: false,
    botToken: false,
  })
  const toggleReveal = (key: 'tgApiHash' | 'aiKey' | 'replyAiKey' | 'botToken') => {
    revealSecrets.value = {
      ...revealSecrets.value,
      [key]: !revealSecrets.value[key],
    }
  }

  const loadAllSettings = async (hooks: {
    setWebdavPasswordSet: (v: boolean) => void
    loadBackupStatus: (token: string) => Promise<void>
    loadVersion: (token: string) => Promise<void>
    markAllClean: () => void
  }) => {
    const token = getAuthToken()
    if (!token) {
      pageLoading.value = false
      return
    }

    try {
      const [res, tgRes, aiRes] = await Promise.all([
        fetchFreshQuery(queryKeys.settings.global(), () => getGlobalSettings(token)),
        getTelegramConfig(token).catch(() => null),
        getAIConfig(token).catch(() => null),
      ])
      const flags = applyGlobalSettingsToForm(settings.value, res)
      botTokenSet.value = flags.botTokenSet
      appriseUrlsSet.value = flags.appriseUrlsSet
      hooks.setWebdavPasswordSet(flags.webdavPasswordSet)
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
        aiPrimarySource.value = aiRes.primary_source || 'file'
        aiConfig.value.provider = aiRes.provider || 'openai'
        aiConfig.value.cloudflare_account_id = ''
        aiConfig.value.cloudflare_account_id_masked = aiRes.cloudflare_account_id_masked ?? null
        aiConfig.value.base_url = aiRes.base_url || ''
        aiConfig.value.model =
          aiRes.model ||
          (aiConfig.value.provider === 'cloudflare'
            ? '@cf/meta/llama-3.2-11b-vision-instruct'
            : 'gpt-5-nano')
        aiConfig.value.api_key_masked = aiRes.api_key_masked ?? null
        aiConfig.value.allow_private_endpoints = !!aiRes.allow_private_endpoints
        aiKeyDecryptFailed.value = !!aiRes.api_key_decrypt_failed
        aiConfig.value.fallback_providers = (aiRes.fallback_providers || []).map((p) => ({
          id: p.id,
          provider: p.provider,
          base_url: p.base_url || '',
          model: p.model || '',
          api_key: '',
          api_key_masked: p.api_key_masked ?? null,
        }))
        aiConfigLoaded.value = true
      } else {
        aiPrimarySource.value = aiRes?.primary_source || 'none'
        aiKeyDecryptFailed.value = false
        aiConfig.value.fallback_providers = []
        // 未成功读取到 AI 配置：标记为未加载，保存时不得提交空备用节点覆盖服务端
        aiConfigLoaded.value = !!aiRes
      }

      replyAiSupported.value = !!(aiRes && 'reply_ai' in aiRes)
      if (aiRes?.reply_ai) {
        const r = aiRes.reply_ai
        aiConfig.value.reply_ai = {
          enabled: !!r.enabled,
          provider: r.provider || 'openai',
          cloudflare_account_id: '',
          cloudflare_account_id_masked: r.cloudflare_account_id_masked ?? null,
          base_url: r.base_url || '',
          model: r.model || '',
          api_key: '',
          api_key_masked: r.api_key_masked ?? null,
          allow_private_endpoints: !!r.allow_private_endpoints,
        }
        replyAiKeyDecryptFailed.value = !!r.api_key_decrypt_failed
      } else {
        aiConfig.value.reply_ai = createDefaultReplyAiFormState()
        replyAiKeyDecryptFailed.value = false
      }
      primaryAiBaseline.value = snapPrimaryAiState(aiConfig.value)
      replyAiBaseline.value = snapReplyAiState(aiConfig.value.reply_ai)

      // 运行信息互不依赖，并行请求可以减少设置页首屏等待；单项失败仍然降级。
      const [backupResult, runtimeResult, memoryResult, versionResult] = await Promise.allSettled([
        hooks.loadBackupStatus(token),
        getRuntimeStatus(token),
        getMemoryStats(token),
        hooks.loadVersion(token),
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
      hooks.markAllClean()
      loadFailed.value = false
    } catch (e: unknown) {
      devLog.error('Failed to load settings', e)
      loadFailed.value = true
      toast.error(resolveApiErrorMessage(e, 'settings.loadFailed'))
    } finally {
      if (!disposed) pageLoading.value = false
    }
  }

  onUnmounted(() => {
    disposed = true
  })

  return {
    settings,
    timezoneOptions,
    tgConfig,
    tgHasApiHash,
    tgApiHashMasked,
    afterTgSaved,
    afterTgReset,
    aiConfig,
    aiPrimarySource,
    aiKeyDecryptFailed,
    replyAiKeyDecryptFailed,
    replyAiSupported,
    primaryAiBaseline,
    replyAiBaseline,
    aiConfigLoaded,
    runtimeStatus,
    memoryStats,
    pageLoading,
    loadFailed,
    botTokenSet,
    appriseUrlsSet,
    proxySet,
    afterBotTokenSaved,
    revealSecrets,
    toggleReveal,
    loadAllSettings,
  }
}
