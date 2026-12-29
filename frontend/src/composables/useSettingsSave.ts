/**
 * 设置页：分块保存 / 全量保存 / TG·AI 保存与测试。
 */
import { ref, type Ref } from 'vue'
import {
  saveGlobalSettings,
  saveTelegramConfig,
  resetTelegramConfig,
  saveAIConfig,
  testAIConnection,
  type AITestResult,
  runDeviceKeepalive,
  testBotNotification,
} from '../lib/api'
import {
  maskSecret,
  snapPrimaryAiState,
  snapReplyAiState,
  type AiFormState,
  type SettingsSection,
  type TgFormState,
} from '../lib/settings-form'
import { devLog } from '../lib/devLog'
import { setPanelTimezone } from '../lib/datetime'
import { useI18n } from './useI18n'
import { useConfirm } from './useConfirm'
import { useSettingsAction } from './useSettingsAction'

export function useSettingsSave(options: {
  tgConfig: Ref<TgFormState>
  /** 全局 API Hash 是否已保存（GET 只返回脱敏值） */
  tgHasApiHash: Ref<boolean>
  tgApiHashMasked: Ref<string>
  aiConfig: Ref<AiFormState>
  aiKeyDecryptFailed: Ref<boolean>
  aiPrimarySource?: Ref<'env' | 'file' | 'none'>
  replyAiKeyDecryptFailed?: Ref<boolean>
  replyAiSupported?: Ref<boolean>
  primaryAiBaseline?: Ref<string>
  replyAiBaseline?: Ref<string>
  buildGeneralPayload: () => Record<string, unknown>
  buildBotPayload: () => Record<string, unknown>
  buildAdvancedPayload: () => Record<string, unknown>
  buildAiRuntimePayload: () => Record<string, unknown>
  buildBackupPayload: () => Record<string, unknown>
  markSectionClean: (section: SettingsSection) => void
  isSectionDirty?: (section: SettingsSection) => boolean
  afterBotTokenSaved: () => void
  afterWebdavSettingsSaved: () => void
  afterTgSaved: () => void
  afterTgReset: () => void
  loadBackupStatus: (token: string) => Promise<void>
  /** 服务端 AI 配置是否已成功加载；未加载时不得用空列表覆盖已保存的备用节点 */
  aiConfigLoaded?: Ref<boolean>
  /** JEV 区块是否存在未保存改动，以及对应的全量保存钩子 */
  jevDirty?: Ref<boolean>
  saveJev?: () => Promise<boolean>
}) {
  const { t } = useI18n()
  const { confirm } = useConfirm()
  const { notifySuccess, notifyError, runSettingAction } = useSettingsAction()

  const loading = ref(false)
  const botLoading = ref(false)
  const advancedLoading = ref(false)
  const saveAllLoading = ref(false)
  const tgLoading = ref(false)
  const aiLoading = ref(false)
  const replyAiTestLoading = ref(false)
  const aiRuntimeLoading = ref(false)
  const botTestLoading = ref(false)
  const keepaliveLoading = ref(false)

  const isReplyAiModified = () => {
    const reply = options.aiConfig.value.reply_ai
    if (!reply || options.replyAiSupported?.value === false) return false
    if (options.replyAiBaseline) {
      return snapReplyAiState(reply) !== options.replyAiBaseline.value
    }
    return !!(
      reply.enabled ||
      reply.api_key ||
      reply.cloudflare_account_id ||
      reply.base_url ||
      reply.model
    )
  }

  const hasPrimaryOrFallbackAiInput = () => {
    const ai = options.aiConfig.value
    const hasPrimary = !!(
      ai.provider === 'cloudflare'
        ? ai.cloudflare_account_id || ai.api_key || ai.model
        : ai.base_url || ai.model || ai.api_key
    )
    const hasFallback = (ai.fallback_providers || []).some(
      (p) => (p.base_url || '').trim() || (p.api_key || '').trim() || (p.model || '').trim(),
    )
    return hasPrimary || hasFallback || isReplyAiModified()
  }

  const isPrimaryAiModified = () => {
    const ai = options.aiConfig.value
    if (options.primaryAiBaseline) {
      return snapPrimaryAiState(ai) !== options.primaryAiBaseline.value
    }
    return !!(
      ai.api_key ||
      ai.cloudflare_account_id ||
      (ai.fallback_providers || []).some((p) => (p.api_key || '').trim())
    )
  }

  const submitAiConfig = async (token: string) => {
    const ai = options.aiConfig.value
    const reply = ai.reply_ai
    const replyModified = isReplyAiModified()
    const primaryModified = isPrimaryAiModified()
    const replyPayload =
      reply && replyModified
        ? {
            enabled: !!reply.enabled,
            provider: reply.provider || 'openai',
            cloudflare_account_id:
              reply.provider === 'cloudflare'
                ? reply.cloudflare_account_id?.trim() || undefined
                : undefined,
            // 非 Cloudflare 明确传空字符串以便后端清除旧自定义代理地址并触发 D1 校验
            base_url:
              reply.provider === 'cloudflare' ? undefined : reply.base_url.trim(),
            model: reply.model.trim() || undefined,
            api_key: reply.api_key || undefined,
            allow_private_endpoints: !!reply.allow_private_endpoints,
          }
        : undefined

    const replyOnlySave = !!replyPayload && !primaryModified

    if (replyOnlySave) {
      await saveAIConfig(token, { reply_ai: replyPayload })
    } else {
      // 仅当服务端 AI 配置已成功加载时才提交备用节点，避免用空数组清空已保存的密钥
      const fallbackPayload =
        options.aiConfigLoaded?.value === false
          ? undefined
          : (ai.fallback_providers || [])
              // 无 base_url 且无 api_key 的空行不提交
              .filter((p) => (p.base_url || '').trim() || (p.api_key || '').trim())
              .map((p) => ({
                id: p.id,
                ...(p.provider ? { provider: p.provider } : {}),
                base_url: p.base_url || undefined,
                model: p.model || undefined,
                // 留空表示沿用已保存密钥，不发送该字段
                api_key: p.api_key || undefined,
              }))

      await saveAIConfig(token, {
        provider: ai.provider || 'openai',
        cloudflare_account_id: ai.cloudflare_account_id?.trim() || undefined,
        base_url: ai.provider === 'cloudflare' ? undefined : ai.base_url || undefined,
        model: ai.model || undefined,
        api_key: ai.api_key || undefined,
        ...(ai.allow_private_endpoints !== undefined
          ? { allow_private_endpoints: ai.allow_private_endpoints }
          : {}),
        fallback_providers: fallbackPayload,
        ...(replyPayload ? { reply_ai: replyPayload } : {}),
      })

      if (ai.cloudflare_account_id) {
        ai.cloudflare_account_id_masked = maskSecret(ai.cloudflare_account_id)
        ai.cloudflare_account_id = ''
      }
      if (ai.api_key) {
        options.aiKeyDecryptFailed.value = false
        ai.api_key_masked = maskSecret(ai.api_key)
      }
      ai.api_key = ''
      for (const p of ai.fallback_providers || []) {
        if (p.api_key) {
          p.api_key_masked = maskSecret(p.api_key)
          p.api_key = ''
        }
      }
      if (options.primaryAiBaseline) {
        options.primaryAiBaseline.value = snapPrimaryAiState(ai)
      }
    }

    if (reply && replyPayload) {
      if (reply.cloudflare_account_id) {
        reply.cloudflare_account_id_masked = maskSecret(reply.cloudflare_account_id)
        reply.cloudflare_account_id = ''
      }
      if (reply.api_key) {
        if (options.replyAiKeyDecryptFailed) options.replyAiKeyDecryptFailed.value = false
        reply.api_key_masked = maskSecret(reply.api_key)
      }
      reply.api_key = ''
      if (options.replyAiBaseline) {
        options.replyAiBaseline.value = snapReplyAiState(reply)
      }
    }
  }

  const saveSettings = () =>
    runSettingAction(
      { loading, fallbackErrorKey: 'settings.saveFailed', requireToken: true },
      async (token) => {
        const generalPayload = options.buildGeneralPayload()
        await saveGlobalSettings(token, generalPayload)
        // 保存成功后立即同步面板展示时区，Dashboard/Logs 等页时间格式跟随
        setPanelTimezone(String(generalPayload.timezone || ''))
        options.markSectionClean('general')
        notifySuccess(t('settings.saveSuccess'))
      },
    )

  const runKeepaliveNow = () =>
    runSettingAction(
      { loading: keepaliveLoading, fallbackErrorKey: 'settings.keepaliveFailed', requireToken: true },
      async (token) => {
        const res = await runDeviceKeepalive(token)
        // 整句走 i18n 插值：标点与语序交给词条，避免英文界面混入中文全角标点
        notifySuccess(
          t('settings.keepaliveSummary', {
            kept: res.kept_alive,
            checked: res.checked,
            failed: res.failed,
          }),
        )
      },
    )

  const saveBotSettings = () =>
    runSettingAction(
      { loading: botLoading, fallbackErrorKey: 'settings.saveFailed', requireToken: true },
      async (token) => {
        await saveGlobalSettings(token, options.buildBotPayload())
        options.afterBotTokenSaved()
        options.markSectionClean('bot')
        notifySuccess(t('settings.saveSuccess'))
      },
    )

  const saveAdvancedSettings = () =>
    runSettingAction(
      { loading: advancedLoading, fallbackErrorKey: 'settings.saveFailed', requireToken: true },
      async (token) => {
        await saveGlobalSettings(token, options.buildBackupPayload())
        options.afterWebdavSettingsSaved()
        options.markSectionClean('advanced')
        notifySuccess(t('settings.saveSuccess'))
        try {
          await options.loadBackupStatus(token)
        } catch {
          /* ignore */
        }
      },
    )

  const saveAllSettings = () =>
    runSettingAction(
      { loading: saveAllLoading, fallbackErrorKey: 'settings.saveFailed', requireToken: true },
      async (token) => {
        const partial: string[] = []
        const generalPayload = options.buildGeneralPayload()
        await saveGlobalSettings(token, {
          ...generalPayload,
          ...options.buildBotPayload(),
          ...options.buildAdvancedPayload(),
          ...options.buildAiRuntimePayload(),
        })
        // 保存成功后立即同步面板展示时区，Dashboard/Logs 等页时间格式跟随
        setPanelTimezone(String(generalPayload.timezone || ''))
        options.afterWebdavSettingsSaved()
        options.afterBotTokenSaved()
        options.markSectionClean('general')
        options.markSectionClean('bot')
        options.markSectionClean('advanced')
        options.markSectionClean('runtime')
        try {
          await options.loadBackupStatus(token)
        } catch {
          /* ignore */
        }
        // 已保存的 API ID 和默认 AI 模型也会出现在未修改的表单里。
        if (
          options.isSectionDirty?.('tg') !== false &&
          (options.tgConfig.value.api_id || options.tgConfig.value.api_hash)
        ) {
          try {
            await saveTelegramConfig(token, {
              api_id: options.tgConfig.value.api_id,
              api_hash: options.tgConfig.value.api_hash,
            })
            options.afterTgSaved()
            options.markSectionClean('tg')
          } catch (e: unknown) {
            partial.push(t('settings.tgApi'))
            devLog.error('saveAll tg failed', e)
          }
        } else {
          options.markSectionClean('tg')
        }
        if (options.isSectionDirty?.('ai') !== false && hasPrimaryOrFallbackAiInput()) {
          try {
            await submitAiConfig(token)
            options.markSectionClean('ai')
          } catch (e: unknown) {
            partial.push(t('settings.aiConfig'))
            devLog.error('saveAll ai failed', e)
          }
        } else {
          options.markSectionClean('ai')
        }
        if (options.jevDirty?.value && options.saveJev) {
          try {
            const ok = await options.saveJev()
            if (!ok) partial.push(t('settings.jevConfig'))
          } catch (e: unknown) {
            partial.push(t('settings.jevConfig'))
            devLog.error('saveAll jev failed', e)
          }
        }
        if (partial.length) {
          notifyError(`${t('settings.saveAllPartial')}: ${partial.join(', ')}`)
        } else {
          notifySuccess(t('settings.saveAllSuccess'))
        }
      },
    )

  const testBot = () =>
    runSettingAction(
      { loading: botTestLoading, fallbackErrorKey: 'settings.testFailed', requireToken: true },
      async (token) => {
        const res = await testBotNotification(token)
        if (res.success) notifySuccess(res.message)
        else notifyError(res.message)
      },
    )

  const saveTgConfig = () =>
    runSettingAction(
      { loading: tgLoading, fallbackErrorKey: 'settings.saveFailed', requireToken: true },
      async (token) => {
        await saveTelegramConfig(token, {
          api_id: options.tgConfig.value.api_id,
          api_hash: options.tgConfig.value.api_hash,
        })
        options.afterTgSaved()
        options.markSectionClean('tg')
        notifySuccess(t('settings.tgConfigSaved'))
      },
    )

  const resetTgConfig = () =>
    runSettingAction(
      { fallbackErrorKey: 'settings.resetFailed', requireToken: true },
      async (token) => {
        const ok = await confirm({
          title: t('settings.resetDefault'),
          message: t('settings.resetConfirm'),
          confirmText: t('common.continue'),
          danger: true,
        })
        if (!ok) return
        tgLoading.value = true
        try {
          await resetTelegramConfig(token)
          options.tgConfig.value.api_id = ''
          options.tgConfig.value.api_hash = ''
          options.afterTgReset()
          options.markSectionClean('tg')
          notifySuccess(t('settings.resetSuccess'))
        } finally {
          tgLoading.value = false
        }
      },
    )

  const saveAiConfig = () =>
    runSettingAction(
      { loading: aiLoading, fallbackErrorKey: 'settings.saveFailed', requireToken: true },
      async (token) => {
        const hasAiInput = hasPrimaryOrFallbackAiInput()
        try {
          await submitAiConfig(token)
        } catch (e: unknown) {
          if (hasAiInput) throw e
          devLog.error('saveAi model skipped (no key yet)', e)
        }
        options.markSectionClean('ai')
        notifySuccess(t('settings.aiConfigSaved'))
      },
    )

  const saveAiRuntime = () =>
    runSettingAction(
      { loading: aiRuntimeLoading, fallbackErrorKey: 'settings.saveFailed', requireToken: true },
      async (token) => {
        await saveGlobalSettings(token, options.buildAiRuntimePayload())
        options.markSectionClean('runtime')
        notifySuccess(t('settings.saveSuccess'))
      },
    )

  function showAiTestFailure(result: AITestResult) {
    const reason = result.error_summary?.trim() || result.message?.trim() || t('settings.testFailed')
    const details = [
      result.model_used && t('settings.aiTestModel', { model: result.model_used }),
      result.latency_ms != null && t('settings.aiTestLatency', { ms: result.latency_ms }),
    ].filter(Boolean)
    notifyError([reason, ...details].join(' · '))
  }

  const testAi = () =>
    runSettingAction(
      { loading: aiLoading, fallbackErrorKey: 'settings.testFailed', requireToken: true },
      async (token) => {
        const res = await testAIConnection(token)
        if (res.success) {
          notifySuccess(res.message || t('settings.testSuccess'))
        } else {
          showAiTestFailure(res)
        }
      },
    )

  const testReplyAi = () =>
    runSettingAction(
      { loading: replyAiTestLoading, fallbackErrorKey: 'settings.testFailed', requireToken: true },
      async (token) => {
        const res = await testAIConnection(token, 'reply')
        if (res.success) {
          notifySuccess(res.message || t('settings.testSuccess'))
        } else {
          showAiTestFailure(res)
        }
      },
    )

  return {
    loading,
    botLoading,
    advancedLoading,
    saveAllLoading,
    tgLoading,
    aiLoading,
    replyAiTestLoading,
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
    testReplyAi,
  }
}
