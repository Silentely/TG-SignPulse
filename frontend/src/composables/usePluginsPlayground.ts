import { computed, ref } from 'vue'
import { testPlugin, type PluginInfo, type PluginTestResponse } from '../lib/api'
import { withToken } from '../lib/api/core'
import { copyToClipboard } from '../lib/clipboard'
import { storageGet, storageSet } from '../lib/safe-storage'
import { getLocalizedErrorMessage } from '../lib/types'
import { useI18n } from './useI18n'
import { useToast } from './useToast'
import type { TestSnapshot } from './usePluginsTypes'

export function usePluginsPlayground() {
  const { t } = useI18n()
  const toast = useToast()

  const isTestModalOpen = ref(false)
  const currentTestPlugin = ref<PluginInfo | null>(null)
  const testInputText = ref('')
  const testParams = ref<Record<string, unknown>>({})
  const testRunning = ref(false)
  const testResult = ref<PluginTestResponse | null>(null)
  const resetStorage = ref(false)
  const showAdvancedMock = ref(false)
  const mockChatId = ref('')
  const mockSenderName = ref('')
  const mockTimeout = ref('')
  const testSnapshots = ref<Record<string, TestSnapshot[]>>({})

  const saveTestSnapshot = (pluginName: string, text: string, params: Record<string, unknown>) => {
    if (!text.trim() && Object.keys(params).length === 0) return
    const list = testSnapshots.value[pluginName] || []
    const exists = list.some(
      (item) => item.text === text && JSON.stringify(item.params) === JSON.stringify(params),
    )
    if (!exists) {
      list.unshift({ text, params: { ...params } })
      if (list.length > 3) list.pop()
      testSnapshots.value[pluginName] = list
    }
  }

  const applyTestSnapshot = (item: TestSnapshot) => {
    testInputText.value = item.text
    testParams.value = { ...item.params }
  }

  const resetTestParamsToDefault = () => {
    if (!currentTestPlugin.value?.params_schema) return
    const defaults: Record<string, unknown> = {}
    for (const field of currentTestPlugin.value.params_schema) {
      if (field.name && field.default !== undefined) {
        defaults[field.name] = field.default
      }
    }
    testParams.value = defaults
    toast.success(t('settings.pluginsConfigResetSuccess'))
  }

  const savePlaygroundPreset = () => {
    if (!currentTestPlugin.value) return
    const key = `tg_signer_test_preset_${currentTestPlugin.value.name}`
    const payload = {
      testInput: testInputText.value,
      testParams: testParams.value,
      mockChatId: mockChatId.value,
      mockSenderName: mockSenderName.value,
      mockTimeout: mockTimeout.value,
      resetStorage: resetStorage.value,
    }
    storageSet(key, JSON.stringify(payload))
    toast.success(t('settings.pluginsPlaygroundPresetSaved'))
  }

  const loadPlaygroundPreset = () => {
    if (!currentTestPlugin.value) return
    const key = `tg_signer_test_preset_${currentTestPlugin.value.name}`
    const saved = storageGet(key)
    if (!saved) {
      toast.info(t('settings.pluginsPlaygroundNoPreset'))
      return
    }
    try {
      const data = JSON.parse(saved)
      if (data.testInput !== undefined) testInputText.value = data.testInput
      if (data.testParams) testParams.value = { ...testParams.value, ...data.testParams }
      if (data.mockChatId !== undefined) mockChatId.value = data.mockChatId
      if (data.mockSenderName !== undefined) mockSenderName.value = data.mockSenderName
      if (data.mockTimeout !== undefined) mockTimeout.value = data.mockTimeout
      if (data.resetStorage !== undefined) resetStorage.value = data.resetStorage
      toast.success(t('settings.pluginsPlaygroundPresetLoaded'))
    } catch {
      toast.error(t('settings.pluginsPlaygroundPresetCorrupted'))
    }
  }

  const canFormatReplyJson = computed(() => {
    if (!testResult.value?.reply_text) return false
    const text = testResult.value.reply_text.trim()
    return (
      (text.startsWith('{') && text.endsWith('}')) ||
      (text.startsWith('[') && text.endsWith(']'))
    )
  })

  const formatReplyJson = () => {
    if (!testResult.value?.reply_text) return
    try {
      const parsed = JSON.parse(testResult.value.reply_text)
      testResult.value.reply_text = JSON.stringify(parsed, null, 2)
    } catch {
      // ignore
    }
  }

  const copyTraceback = async (tb?: string | null) => {
    if (!tb) return
    if (await copyToClipboard(tb)) {
      toast.success(t('settings.pluginsPlaygroundCopiedTraceback'))
    } else {
      toast.error(t('settings.pluginsCopyFailed'))
    }
  }

  const handleResetPlaygroundInputs = () => {
    testInputText.value = ''
    testParams.value = {}
    mockChatId.value = ''
    mockSenderName.value = ''
    mockTimeout.value = ''
    testResult.value = null
    toast.info(t('settings.pluginsPlaygroundResetInputSuccess'))
  }

  const handleCopyTestResult = async () => {
    if (!testResult.value) return
    const r = testResult.value
    const lines = [
      `=== ${t('settings.pluginsCopyTestResultTitle', { name: r.name })} ===`,
      `${t('settings.pluginsCopyTestResultStatus')}: ${r.success ? t('common.success') : t('common.failed')} | ${t('settings.pluginsCopyTestResultHandled')}: ${r.handled ? t('common.yes') : t('common.no')} | ${t('settings.pluginsCopyTestResultDuration')}: ${r.duration_ms}ms`,
    ]
    if (r.reply_text) lines.push(`${t('settings.pluginsCopyTestResultReply')}: ${r.reply_text}`)
    if (r.error) lines.push(`${t('settings.pluginsCopyTestResultError')}: ${r.error}`)
    if (r.sent_messages?.length) {
      lines.push(`${t('settings.pluginsCopyTestResultSent')}: ${r.sent_messages.length}`)
    }
    if (r.reacted_emojis?.length) {
      lines.push(`${t('settings.pluginsCopyTestResultReactions')}: ${r.reacted_emojis.join(', ')}`)
    }
    if (r.logs?.length) {
      lines.push(`\n--- ${t('settings.pluginsCopyTestResultLogs')} ---`)
      lines.push(...r.logs)
    }
    if (await copyToClipboard(lines.join('\n'))) {
      toast.success(t('settings.pluginsCopyTestResultSuccess'))
    } else {
      toast.error(t('common.copyFailed'))
    }
  }

  const openTestModal = (plugin: PluginInfo) => {
    currentTestPlugin.value = plugin
    testResult.value = null
    resetStorage.value = false
    showAdvancedMock.value = false
    mockChatId.value = ''
    mockSenderName.value = ''
    mockTimeout.value = ''

    if (plugin.name === 'math_solver') {
      testInputText.value = '请在 30 秒内输入 2*31 的答案'
    } else if (plugin.name === 'regex_reply') {
      testInputText.value = '本次验证码为：9527，请在 60 秒内输入'
    } else {
      testInputText.value = ''
    }

    const initialParams: Record<string, unknown> = {}
    if (plugin.params_schema) {
      for (const field of plugin.params_schema) {
        if (field.default !== undefined) {
          initialParams[field.name] = field.default
        }
      }
    }
    testParams.value = initialParams
    testRequestSeq++
    testRunning.value = false
    isTestModalOpen.value = true
  }

  let testRequestSeq = 0

  const runPluginTest = async () => {
    if (!currentTestPlugin.value) return
    const seq = ++testRequestSeq
    testRunning.value = true
    testResult.value = null
    const testName = currentTestPlugin.value.name
    const parsedTimeout = mockTimeout.value !== '' ? Number(mockTimeout.value) : Number.NaN
    const safeTimeout =
      Number.isFinite(parsedTimeout) && parsedTimeout > 0
        ? Math.min(parsedTimeout, 300)
        : undefined

    try {
      const res = await withToken((token) =>
        testPlugin(
          testName,
          {
            text: testInputText.value,
            params: testParams.value,
            reset_storage: resetStorage.value,
            chat_id: mockChatId.value ? mockChatId.value : undefined,
            sender_name: mockSenderName.value.trim() || undefined,
            // 输入钳制到后端契约上限，过滤 NaN / 负数等非法值
            timeout: safeTimeout,
          },
          token,
        ),
      )
      if (!res) return
      if (seq !== testRequestSeq || currentTestPlugin.value?.name !== testName || !isTestModalOpen.value) return
      testResult.value = res
      saveTestSnapshot(testName, testInputText.value, testParams.value)
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      // 仅当弹窗仍停留在发起请求的插件且序号未过期时才回填错误结果，防止过期覆盖
      if (seq !== testRequestSeq || currentTestPlugin.value?.name !== testName || !isTestModalOpen.value) return
      testResult.value = {
        name: testName,
        success: false,
        handled: false,
        isolation: undefined,
        killed: false,
        logs: [`[error] ${t('settings.pluginsTestApiError')}: ${msg}`],
        duration_ms: 0,
        error: msg,
      }
    } finally {
      if (seq === testRequestSeq) {
        testRunning.value = false
      }
    }
  }

  return {
    isTestModalOpen,
    currentTestPlugin,
    testInputText,
    testParams,
    testRunning,
    testResult,
    resetStorage,
    showAdvancedMock,
    mockChatId,
    mockSenderName,
    mockTimeout,
    testSnapshots,
    canFormatReplyJson,
    applyTestSnapshot,
    resetTestParamsToDefault,
    savePlaygroundPreset,
    loadPlaygroundPreset,
    formatReplyJson,
    copyTraceback,
    handleResetPlaygroundInputs,
    handleCopyTestResult,
    openTestModal,
    runPluginTest,
  }
}
