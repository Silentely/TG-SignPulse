import { computed, ref } from 'vue'
import {
  clearPluginHistory,
  clearPluginStorage,
  clonePlugin,
  createPlugin,
  getPluginHistory,
  getPluginStorage,
  type CreatePluginRequest,
  type PluginExecutionRecord,
  type PluginInfo,
  type PluginStorageRecord,
  type PluginStorageResponse,
} from '../lib/api'
import { withToken } from '../lib/api/core'
import { copyToClipboard } from '../lib/clipboard'
import { getLocalizedErrorMessage } from '../lib/types'
import { useConfirm } from './useConfirm'
import { useI18n } from './useI18n'
import { useToast } from './useToast'

interface UsePluginsModalsOptions {
  loadPluginList: () => Promise<void>
}

export function usePluginsModals(options: UsePluginsModalsOptions) {
  const { t } = useI18n()
  const toast = useToast()
  const { confirm } = useConfirm()

  // ==================== 新建插件 ====================
  const isCreateModalOpen = ref(false)
  const createLoading = ref(false)
  const createForm = ref<CreatePluginRequest>({
    name: '',
    mode: 'reactive',
    template: 'basic_reactive',
    description: '',
    author: '',
    version: '1.0.0',
  })

  const openCreateModal = () => {
    createForm.value = {
      name: '',
      mode: 'reactive',
      template: 'basic_reactive',
      description: '',
      author: '',
      version: '1.0.0',
    }
    isCreateModalOpen.value = true
  }

  const handleTemplateChange = () => {
    if (
      createForm.value.template === 'basic_active' ||
      createForm.value.template === 'http_api_fetcher'
    ) {
      createForm.value.mode = 'active'
    } else {
      createForm.value.mode = 'reactive'
    }
  }

  const submitCreatePlugin = async () => {
    const name = createForm.value.name.trim()
    if (!name || !/^[a-zA-Z0-9_]{3,32}$/.test(name)) {
      toast.error(t('settings.pluginsCreateNamePlaceholder'))
      return
    }

    createLoading.value = true
    try {
      const res = await withToken((token) =>
        createPlugin(
          {
            ...createForm.value,
            name,
          },
          token,
        ),
      )
      if (res) {
        toast.success(t('settings.pluginsCreateSuccess', { name: res.name }))
        isCreateModalOpen.value = false
        await options.loadPluginList()
      }
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.pluginsCreateFailed')}: ${msg}`)
    } finally {
      createLoading.value = false
    }
  }

  // ==================== 开发者指南 ====================
  const isDevGuideOpen = ref(false)

  // ==================== 克隆插件 ====================
  const isCloneModalOpen = ref(false)
  const cloningPlugin = ref<PluginInfo | null>(null)
  const cloneForm = ref({ new_name: '', description: '' })
  const submittingClone = ref(false)

  const openCloneModal = (plugin: PluginInfo) => {
    cloningPlugin.value = plugin
    cloneForm.value = {
      new_name: `${plugin.name}_copy`,
      description: plugin.description || '',
    }
    isCloneModalOpen.value = true
  }

  const submitClonePlugin = async () => {
    if (!cloningPlugin.value) return
    const newName = cloneForm.value.new_name.trim()
    if (!newName || !/^[a-zA-Z0-9_]{3,32}$/.test(newName)) {
      toast.error(t('settings.pluginsCreateNamePlaceholder'))
      return
    }
    submittingClone.value = true
    try {
      const res = await withToken((token) =>
        clonePlugin(
          cloningPlugin.value!.name,
          {
            new_name: newName,
            description: cloneForm.value.description.trim() || undefined,
          },
          token,
        ),
      )
      if (res) {
        toast.success(t('settings.pluginsCloneSuccess'))
        isCloneModalOpen.value = false
        await options.loadPluginList()
      }
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    } finally {
      submittingClone.value = false
    }
  }

  // ==================== 文档弹窗 ====================
  const isDocModalOpen = ref(false)
  const docPluginName = ref('')
  const docPluginContent = ref('')

  const openDocModal = (plugin: PluginInfo) => {
    docPluginName.value = plugin.name
    docPluginContent.value = plugin.doc || ''
    isDocModalOpen.value = true
  }

  // ==================== 调用历史 ====================
  const isHistoryModalOpen = ref(false)
  const historyPluginName = ref<string>('')
  const executionHistory = ref<PluginExecutionRecord[]>([])
  const loadingHistory = ref(false)
  const clearingHistory = ref(false)

  let historyRequestSeq = 0

  const openHistoryModal = async (plugin: PluginInfo) => {
    const seq = ++historyRequestSeq
    historyPluginName.value = plugin.name
    isHistoryModalOpen.value = true
    loadingHistory.value = true
    executionHistory.value = []
    try {
      const res = await withToken((token) => getPluginHistory(plugin.name, token))
      if (seq !== historyRequestSeq) return
      if (res) {
        executionHistory.value = res.history || []
      }
    } catch (err: unknown) {
      if (seq !== historyRequestSeq) return
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    } finally {
      if (seq === historyRequestSeq) loadingHistory.value = false
    }
  }

  const handleClearHistory = async () => {
    if (!historyPluginName.value) return
    const confirmed = await confirm({
      title: t('settings.pluginsHistoryClear'),
      message: t('settings.pluginsHistoryClearConfirm'),
      confirmText: t('common.delete'),
      cancelText: t('common.cancel'),
      danger: true,
    })
    if (!confirmed) return

    clearingHistory.value = true
    try {
      await withToken((token) => clearPluginHistory(historyPluginName.value, token))
      executionHistory.value = []
      toast.success(t('settings.pluginsHistoryClearSuccess'))
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    } finally {
      clearingHistory.value = false
    }
  }

  const triggerTypeLabel = (triggerType: string) => {
    if (triggerType === 'manual_test') return t('settings.pluginsHistoryTriggerManual')
    if (triggerType === 'reactive') return t('settings.pluginsHistoryTriggerReactive')
    if (triggerType === 'active') return t('settings.pluginsHistoryTriggerActive')
    return triggerType
  }

  const handleCopyHistoryLogs = async () => {
    if (!executionHistory.value.length) return
    const delimiter = '\n---------------------\n\n'
    const content = executionHistory.value
      .map((rec, i) => {
        const status = rec.success ? '[SUCCESS]' : '[FAILED]'
        const errPart = rec.error ? `Error: ${rec.error}\n` : ''
        const logPart = rec.log_summary ? `Logs:\n${rec.log_summary}\n` : ''
        return (
          `#${i + 1} [${rec.timestamp}] ${status} (${rec.duration_ms}ms, ${triggerTypeLabel(rec.trigger_type)})\n` +
          errPart +
          logPart
        )
      })
      .join(delimiter)
    if (await copyToClipboard(content)) {
      toast.success(t('settings.pluginsHistoryExportSuccess'))
    } else {
      toast.error(t('common.copyFailed'))
    }
  }

  // ==================== 持久化存储 ====================
  const isStorageModalOpen = ref(false)
  const currentStoragePlugin = ref<PluginInfo | null>(null)
  const storageLoading = ref(false)
  const storageClearing = ref(false)
  const storageData = ref<PluginStorageResponse | null>(null)
  const selectedStorageNamespace = ref<string>('all')

  const refreshPluginStorage = async () => {
    if (!currentStoragePlugin.value) return
    storageLoading.value = true
    try {
      const res = await withToken((token) =>
        getPluginStorage(currentStoragePlugin.value!.name, token),
      )
      if (res) {
        storageData.value = res
      }
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    } finally {
      storageLoading.value = false
    }
  }

  const openStorageModal = async (plugin: PluginInfo) => {
    currentStoragePlugin.value = plugin
    selectedStorageNamespace.value = 'all'
    storageData.value = null
    isStorageModalOpen.value = true
    await refreshPluginStorage()
  }

  const handleDeleteStorageKey = async (ns: string, key: string) => {
    if (!currentStoragePlugin.value) return
    const confirmed = await confirm({
      title: t('settings.pluginsStorageDeleteKey'),
      message: t('settings.pluginsStorageDeleteKeyConfirm', { key }),
      confirmText: t('common.delete'),
      cancelText: t('common.cancel'),
      danger: true,
    })
    if (!confirmed) return

    try {
      await withToken((token) =>
        clearPluginStorage(currentStoragePlugin.value!.name, token, { namespace: ns, key }),
      )
      toast.success(t('settings.pluginsStorageDeleteKeySuccess'))
      await refreshPluginStorage()
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    }
  }

  const handleClearAllStorage = async () => {
    if (!currentStoragePlugin.value) return
    const confirmed = await confirm({
      title: t('settings.pluginsStorageClearAll'),
      message: t('settings.pluginsStorageClearConfirm', { name: currentStoragePlugin.value.name }),
      confirmText: t('common.delete'),
      cancelText: t('common.cancel'),
      danger: true,
    })
    if (!confirmed) return

    storageClearing.value = true
    try {
      const res = await withToken((token) =>
        clearPluginStorage(currentStoragePlugin.value!.name, token),
      )
      if (res?.success) {
        toast.success(t('settings.pluginsStorageClearSuccess'))
        await refreshPluginStorage()
      }
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    } finally {
      storageClearing.value = false
    }
  }

  const visibleStorageRecords = computed(() => {
    if (!storageData.value) return []
    const results: Array<{ namespace: string; is_test: boolean; record: PluginStorageRecord }> = []
    for (const ns of storageData.value.namespaces) {
      if (
        selectedStorageNamespace.value !== 'all' &&
        ns.namespace !== selectedStorageNamespace.value
      ) {
        continue
      }
      for (const r of ns.records) {
        results.push({
          namespace: ns.namespace,
          is_test: ns.is_test,
          record: r,
        })
      }
    }
    return results
  })

  const copyStorageValue = async (val: unknown) => {
    const valText = typeof val === 'object' ? JSON.stringify(val, null, 2) : String(val)
    if (await copyToClipboard(valText)) {
      toast.success(t('common.copied'))
    } else {
      toast.error(t('common.copyFailed'))
    }
  }

  return {
    // Create
    isCreateModalOpen,
    createLoading,
    createForm,
    openCreateModal,
    handleTemplateChange,
    submitCreatePlugin,
    // DevGuide
    isDevGuideOpen,
    // Clone
    isCloneModalOpen,
    cloningPlugin,
    cloneForm,
    submittingClone,
    openCloneModal,
    submitClonePlugin,
    // Doc
    isDocModalOpen,
    docPluginName,
    docPluginContent,
    openDocModal,
    // History
    isHistoryModalOpen,
    historyPluginName,
    executionHistory,
    loadingHistory,
    clearingHistory,
    openHistoryModal,
    handleClearHistory,
    triggerTypeLabel,
    handleCopyHistoryLogs,
    // Storage
    isStorageModalOpen,
    currentStoragePlugin,
    storageLoading,
    storageClearing,
    storageData,
    selectedStorageNamespace,
    visibleStorageRecords,
    openStorageModal,
    refreshPluginStorage,
    handleDeleteStorageKey,
    handleClearAllStorage,
    copyStorageValue,
  }
}
