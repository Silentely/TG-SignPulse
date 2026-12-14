import { computed, inject, onBeforeUnmount, onMounted, provide, ref, type InjectionKey } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  batchTogglePlugins,
  deletePlugin,
  exportAllPlugins,
  exportPlugin,
  getPluginDiagnostics,
  getPlugins,
  getPluginsManifest,
  importPluginsBundle,
  reloadPlugins,
  resetAllPluginMetrics,
  resetPluginMetrics,
  togglePlugin,
  uploadPlugin,
  type PluginInfo,
  type PluginLoadErrorItem,
} from '../lib/api'
import { withToken } from '../lib/api/core'
import { fetchFreshQuery } from '../lib/query-client'
import { queryKeys } from '../lib/query-keys'
import { getGlobalSettings, saveGlobalSettings } from '../lib/api/settings'
import { copyToClipboard } from '../lib/clipboard'
import { getLocalizedErrorMessage } from '../lib/types'
import { useConfirm } from './useConfirm'
import { useI18n } from './useI18n'
import { useToast } from './useToast'
import { usePluginsEditor } from './usePluginsEditor'
import { usePluginsMarket } from './usePluginsMarket'
import { usePluginsModals } from './usePluginsModals'
import { usePluginsPlayground } from './usePluginsPlayground'
import {
  downloadBlob,
  type PluginFilterMode,
  type PluginFilterType,
  type PluginsCenterTab,
  type PluginSortBy,
} from './usePluginsTypes'

export function createPluginsCenterState() {
  const { t } = useI18n()
  const toast = useToast()
  const route = useRoute()
  const router = useRouter()
  const { confirm } = useConfirm()

  const activeTab = ref<PluginsCenterTab>('installed')
  const plugins = ref<PluginInfo[]>([])
  const loading = ref(false)
  const reloadLoading = ref(false)
  const togglingPluginName = ref<string | null>(null)
  const deletingPluginName = ref<string | null>(null)

  // 社区插件加载开关（全局设置 allow_community_plugins，默认关闭）
  const communityPluginsEnabled = ref(false)
  const communityPluginsSaving = ref(false)
  const communityPluginsSource = ref<'file' | 'env' | 'default' | null>(null)
  const communityPluginsReadError = ref('')

  // 批量/指标状态
  const resettingMetricsPlugin = ref<string | null>(null)
  const batchToggling = ref(false)
  const resettingAllMetrics = ref(false)

  // 导入/导出状态
  const fileInputRef = ref<HTMLInputElement | null>(null)
  const uploadingPlugin = ref(false)
  const exportingPluginName = ref<string | null>(null)
  const exportingAll = ref(false)
  const exportingManifest = ref(false)

  // 诊断状态
  const loadErrors = ref<PluginLoadErrorItem[]>([])
  const isDiagOpen = ref(false)
  const copiedDiagIndex = ref<number | null>(null)

  // 筛选与排序
  const searchQuery = ref('')
  const filterMode = ref<PluginFilterMode>('all')
  const filterType = ref<PluginFilterType>('all')
  const filterCategory = ref<string>('all')
  const sortBy = ref<PluginSortBy>('default')

  // 卡片更多菜单
  const activeMoreDropdownPlugin = ref<string | null>(null)

  // 组件卸载时清理复制状态的延时回调，避免悬挂定时器
  const copyTimers = new Set<ReturnType<typeof setTimeout>>()
  const registerCopyTimer = (fn: () => void, delay: number) => {
    const id = setTimeout(() => {
      copyTimers.delete(id)
      fn()
    }, delay)
    copyTimers.add(id)
  }

  // 子 composables
  const playground = usePluginsPlayground()

  const checkRouteForTestPlugin = () => {
    const targetName = route.query.testPlugin as string | undefined
    if (!targetName) return
    const found = plugins.value.find((p) => p.name === targetName)
    if (found) {
      playground.openTestModal(found)
      const customInput = route.query.testInput as string | undefined
      if (customInput) {
        playground.testInputText.value = customInput
      }
    }
    // 命中后立即清除 URL 参数，避免后续 loadPluginList 反复自动弹出调试台
    void router.replace({ query: { ...route.query, testPlugin: undefined, testInput: undefined } })
  }

  const loadPluginList = async () => {
    loading.value = true
    try {
      plugins.value =
        (await withToken((token) =>
          fetchFreshQuery(queryKeys.plugins.installed(), () => getPlugins(token)),
        )) ?? []
      checkRouteForTestPlugin()
      try {
        const diag = await withToken((token) =>
          fetchFreshQuery(queryKeys.plugins.diagnostics(), () => getPluginDiagnostics(token)),
        )
        if (diag) {
          loadErrors.value = diag.load_errors || []
        }
      } catch {
        // 诊断非核心阻断
      }
    } catch {
      // 允许离线或降级
    } finally {
      loading.value = false
    }
  }

  const editor = usePluginsEditor({
    loadPluginList,
    openTestModal: playground.openTestModal,
    registerCopyTimer,
  })

  const market = usePluginsMarket({
    loadPluginList,
    communityPluginsEnabled,
  })

  const modals = usePluginsModals({
    loadPluginList,
  })

  const availableCategories = computed(() => {
    const counts: Record<string, number> = {
      all: plugins.value.length,
      utility: 0,
      message: 0,
      notification: 0,
      helper: 0,
      entertainment: 0,
      other: 0,
    }
    for (const p of plugins.value) {
      const cat = (p.category || 'utility').toLowerCase()
      if (cat in counts) {
        counts[cat]++
      } else {
        counts.other++
      }
    }
    return [
      { key: 'all', label: t('settings.pluginsCategoryAll'), count: counts.all },
      { key: 'utility', label: t('settings.pluginsCategoryUtility'), count: counts.utility },
      { key: 'message', label: t('settings.pluginsCategoryMessage'), count: counts.message },
      {
        key: 'notification',
        label: t('settings.pluginsCategoryNotification'),
        count: counts.notification,
      },
      { key: 'helper', label: t('settings.pluginsCategoryHelper'), count: counts.helper },
      {
        key: 'entertainment',
        label: t('settings.pluginsCategoryEntertainment'),
        count: counts.entertainment,
      },
      { key: 'other', label: t('settings.pluginsCategoryOther'), count: counts.other },
    ]
  })

  const issuePluginsCount = computed(
    () =>
      plugins.value.filter(
        (p) => p.metrics?.last_error || (p.metrics?.failure_count ?? 0) > 0,
      ).length,
  )

  const filteredPlugins = computed(() => {
    const list = plugins.value.filter((p) => {
      if (searchQuery.value.trim()) {
        const q = searchQuery.value.trim().toLowerCase()
        const matchName = p.name.toLowerCase().includes(q)
        const matchDesc = (p.description || '').toLowerCase().includes(q)
        const matchAuthor = (p.author || '').toLowerCase().includes(q)
        const matchCategory = (p.category || '').toLowerCase().includes(q)
        const matchTags = (p.tags || []).some((tag) => tag.toLowerCase().includes(q))
        if (!matchName && !matchDesc && !matchAuthor && !matchCategory && !matchTags) return false
      }
      if (filterMode.value !== 'all' && p.mode !== filterMode.value) {
        return false
      }
      if (filterCategory.value !== 'all') {
        const cat = (p.category || 'utility').toLowerCase()
        if (filterCategory.value === 'other') {
          if (['utility', 'message', 'notification', 'helper', 'entertainment'].includes(cat)) {
            return false
          }
        } else if (cat !== filterCategory.value) {
          return false
        }
      }
      if (filterType.value === 'builtin' && !p.builtin) return false
      if (filterType.value === 'custom' && p.builtin) return false
      if (
        filterType.value === 'issue' &&
        !(p.metrics?.last_error || (p.metrics?.failure_count ?? 0) > 0)
      ) {
        return false
      }
      return true
    })
    if (sortBy.value === 'runs') {
      return [...list].sort((a, b) => (b.metrics?.run_count || 0) - (a.metrics?.run_count || 0))
    }
    if (sortBy.value === 'success_rate') {
      return [...list].sort(
        (a, b) => (b.metrics?.success_rate || 0) - (a.metrics?.success_rate || 0),
      )
    }
    if (sortBy.value === 'duration') {
      return [...list].sort(
        (a, b) => (b.metrics?.avg_duration_ms || 0) - (a.metrics?.avg_duration_ms || 0),
      )
    }
    if (sortBy.value === 'name') {
      return [...list].sort((a, b) => a.name.localeCompare(b.name))
    }
    return list
  })

  const communityPluginsSourceLabel = computed(() => {
    if (communityPluginsSource.value === 'file') return t('settings.communityPluginsSourceFile')
    if (communityPluginsSource.value === 'env') return t('settings.communityPluginsSourceEnv')
    if (communityPluginsSource.value === 'default') {
      return t('settings.communityPluginsSourceDefault')
    }
    return ''
  })

  const loadCommunityPluginGate = async () => {
    try {
      const res = await withToken((token) => getGlobalSettings(token))
      communityPluginsReadError.value = ''
      if (res) {
        communityPluginsEnabled.value = !!res.allow_community_plugins
        communityPluginsSource.value = res.allow_community_plugins_source ?? null
      }
    } catch {
      communityPluginsReadError.value = t('settings.communityPluginsReadFailed')
      communityPluginsSource.value = null
    }
  }

  const toggleCommunityPlugins = async () => {
    if (communityPluginsSaving.value || communityPluginsReadError.value) return
    const next = !communityPluginsEnabled.value
    communityPluginsSaving.value = true
    try {
      const saved = await withToken((token) =>
        saveGlobalSettings(token, { allow_community_plugins: next }),
      )
      if (!saved) return
      communityPluginsEnabled.value = next
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.communityPluginsSaveFailed')}: ${msg}`)
      communityPluginsSaving.value = false
      return
    }

    try {
      await loadCommunityPluginGate()
      const res = await withToken((token) => reloadPlugins(token))
      if (res) {
        plugins.value = res.plugins
        try {
          const diag = await withToken((token) => getPluginDiagnostics(token))
          if (diag) {
            loadErrors.value = diag.load_errors || []
          }
        } catch {
          // 诊断非核心阻断
        }
      }
      if (market.marketCatalog.value.length > 0) {
        await market.fetchMarketCatalog()
      }
      toast.success(
        t(next ? 'settings.communityPluginsEnabled' : 'settings.communityPluginsDisabled'),
      )
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.pluginsReloadFailed')}: ${msg}`)
    } finally {
      communityPluginsSaving.value = false
    }
  }

  const handleReload = async () => {
    reloadLoading.value = true
    try {
      const res = await withToken((token) => reloadPlugins(token))
      if (!res) return
      plugins.value = res.plugins
      try {
        const diag = await withToken((token) => getPluginDiagnostics(token))
        if (diag) {
          loadErrors.value = diag.load_errors || []
        }
      } catch {
        // 诊断非核心阻断
      }
      if (market.marketCatalog.value.length > 0) {
        await market.fetchMarketCatalog()
      }
      toast.success(t('settings.pluginsReloadSuccess', { count: res.count }))
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.pluginsReloadFailed')}: ${msg}`)
    } finally {
      reloadLoading.value = false
    }
  }

  const handleToggle = async (plugin: PluginInfo) => {
    togglingPluginName.value = plugin.name
    try {
      const res = await withToken((token) => togglePlugin(plugin.name, token))
      if (!res) return
      plugin.enabled = res.enabled
      toast.success(
        res.enabled ? t('settings.pluginEnabledSuccess') : t('settings.pluginDisabledSuccess'),
      )
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.pluginToggleFailed')}: ${msg}`)
    } finally {
      togglingPluginName.value = null
    }
  }

  const handleDelete = async (plugin: PluginInfo) => {
    if (plugin.builtin) return
    const confirmed = await confirm({
      title: t('settings.pluginsDeleteBtn'),
      message: t('settings.pluginsDeleteConfirm', { name: plugin.name }),
      danger: true,
    })
    if (!confirmed) return

    deletingPluginName.value = plugin.name
    try {
      const res = await withToken((token) => deletePlugin(plugin.name, token))
      if (res?.success) {
        toast.success(t('settings.pluginsDeleteSuccess', { name: plugin.name }))
        await loadPluginList()
      }
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.pluginsDeleteFailed')}: ${msg}`)
    } finally {
      deletingPluginName.value = null
    }
  }

  const handleResetMetrics = async (plugin: PluginInfo) => {
    const confirmed = await confirm({
      title: t('settings.pluginsMetricsReset'),
      message: t('settings.pluginsMetricsResetConfirm', { name: plugin.name }),
      confirmText: t('settings.pluginsMetricsReset'),
      cancelText: t('common.cancel'),
      danger: true,
    })
    if (!confirmed) return
    resettingMetricsPlugin.value = plugin.name
    try {
      await withToken((token) => resetPluginMetrics(plugin.name, token))
      toast.success(t('settings.pluginsMetricsResetSuccess'))
      await loadPluginList()
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.pluginsMetricsResetFailed')}: ${msg}`)
    } finally {
      resettingMetricsPlugin.value = null
    }
  }

  const handleBatchToggle = async (enabled: boolean) => {
    batchToggling.value = true
    try {
      const res = await withToken((token) => batchTogglePlugins(enabled, token))
      if (res) {
        toast.success(t('settings.pluginsBatchSuccess', { count: res.count }))
        await loadPluginList()
      }
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    } finally {
      batchToggling.value = false
    }
  }

  const handleResetAllMetrics = async () => {
    const confirmed = await confirm({
      title: t('settings.pluginsResetAllMetrics'),
      message: t('settings.pluginsResetAllMetricsConfirm'),
      confirmText: t('common.confirm'),
      cancelText: t('common.cancel'),
      danger: true,
    })
    if (!confirmed) return

    resettingAllMetrics.value = true
    try {
      await withToken((token) => resetAllPluginMetrics(token))
      toast.success(t('settings.pluginsResetAllMetricsSuccess'))
      await loadPluginList()
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    } finally {
      resettingAllMetrics.value = false
    }
  }

  const handleExportManifest = async () => {
    exportingManifest.value = true
    try {
      const list = await withToken((token) => getPluginsManifest(token))
      if (!list) return
      const blob = new Blob([JSON.stringify(list, null, 2)], { type: 'application/json' })
      downloadBlob(blob, `plugins-manifest-${new Date().toISOString().slice(0, 10)}.json`)
      toast.success(t('settings.pluginsExportManifestSuccess'))
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    } finally {
      exportingManifest.value = false
    }
  }

  const handleExportAll = async () => {
    exportingAll.value = true
    try {
      const blob = await withToken((token) => exportAllPlugins(token))
      if (!blob) return
      downloadBlob(blob, `tg_signer_plugins_${new Date().toISOString().slice(0, 10)}.zip`)
      toast.success(t('settings.pluginsExportAllSuccess'))
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.pluginsExportAllFailed')}: ${msg}`)
    } finally {
      exportingAll.value = false
    }
  }

  const handleExportPlugin = async (plugin: PluginInfo) => {
    exportingPluginName.value = plugin.name
    try {
      const blob = await withToken((token) => exportPlugin(plugin.name, token))
      if (!blob) return
      downloadBlob(blob, `${plugin.name}.py`)
      toast.success(t('settings.pluginsExportSuccess'))
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.pluginsExportFailed')}: ${msg}`)
    } finally {
      exportingPluginName.value = null
    }
  }

  const triggerUploadPlugin = () => {
    fileInputRef.value?.click()
  }

  const handleFileUpload = async (event: Event) => {
    const target = event.target as HTMLInputElement
    const file = target.files?.[0]
    if (!file) return

    const lowerName = file.name.toLowerCase()
    if (!lowerName.endsWith('.py') && !lowerName.endsWith('.zip')) {
      toast.error(`${t('settings.pluginsUploadFailed')}: ${t('settings.pluginsUploadTypeInvalid')}`)
      target.value = ''
      return
    }

    uploadingPlugin.value = true
    try {
      if (lowerName.endsWith('.zip')) {
        const res = await withToken((token) => importPluginsBundle(file, token))
        if (res) {
          toast.success(t('settings.pluginsImportBundleSuccess', { count: res.imported_count }))
          if (res.errors && res.errors.length) {
            toast.error(res.errors.join('; '))
          }
          await loadPluginList()
        }
      } else {
        await withToken((token) => uploadPlugin(file, token))
        toast.success(t('settings.pluginsUploadSuccess'))
        await loadPluginList()
      }
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.pluginsUploadFailed')}: ${msg}`)
    } finally {
      uploadingPlugin.value = false
      target.value = ''
    }
  }

  const copyInstallCommand = async (cmd: string, idx: number) => {
    if (!(await copyToClipboard(cmd))) {
      toast.error(cmd)
      return
    }
    copiedDiagIndex.value = idx
    toast.success(t('settings.pluginsDiagCopied'))
    registerCopyTimer(() => {
      if (copiedDiagIndex.value === idx) copiedDiagIndex.value = null
    }, 2000)
  }

  const toggleMoreDropdown = (pluginName: string) => {
    activeMoreDropdownPlugin.value =
      activeMoreDropdownPlugin.value === pluginName ? null : pluginName
  }

  const switchTab = (tab: PluginsCenterTab) => {
    activeTab.value = tab
    if (tab === 'market' && market.marketCatalog.value.length === 0) {
      void market.fetchMarketCatalog()
      void market.fetchMarketSource()
    }
  }

  /** 工作台跨弹窗一键切换：无需退回列表页，带未保存编辑守卫 */
  const switchPluginWorkspace = async (
    target: 'editor' | 'test' | 'history' | 'storage' | 'doc',
    pluginName: string,
  ) => {
    const plugin =
      plugins.value.find((p) => p.name === pluginName) ||
      (editor.currentSourcePlugin.value?.name === pluginName ? editor.currentSourcePlugin.value : null) ||
      (playground.currentTestPlugin.value?.name === pluginName ? playground.currentTestPlugin.value : null) ||
      (modals.currentStoragePlugin.value?.name === pluginName ? modals.currentStoragePlugin.value : null)
    if (!plugin) return

    if (
      editor.isSourceModalOpen.value &&
      target !== 'editor' &&
      editor.isEditingSource.value &&
      !editor.currentSourcePlugin.value?.builtin &&
      editor.editedSourceCode.value !== editor.sourceCode.value
    ) {
      const confirmed = await confirm({
        title: t('settings.pluginsUnsavedChangesTitle'),
        message: t('settings.pluginsUnsavedChangesMsg'),
        confirmText: t('settings.pluginsDiscardAndClose'),
        cancelText: t('common.cancel'),
        danger: true,
      })
      if (!confirmed) return
    }

    editor.isSourceModalOpen.value = false
    editor.isEditingSource.value = false
    editor.showDiffView.value = false
    playground.isTestModalOpen.value = false
    modals.isHistoryModalOpen.value = false
    modals.isStorageModalOpen.value = false
    modals.isDocModalOpen.value = false

    if (target === 'editor') {
      await editor.openSourceModal(plugin)
    } else if (target === 'test') {
      playground.openTestModal(plugin)
    } else if (target === 'history') {
      void modals.openHistoryModal(plugin)
    } else if (target === 'storage') {
      void modals.openStorageModal(plugin)
    } else if (target === 'doc') {
      modals.openDocModal(plugin)
    }
  }

  /** 从调试报错行号直达源码编辑对应行 */
  const openEditorAtLine = async (pluginName: string, lineNo: number) => {
    await switchPluginWorkspace('editor', pluginName)
    const plugin = editor.currentSourcePlugin.value
    if (plugin && !plugin.builtin && !editor.isEditingSource.value) {
      editor.isEditingSource.value = true
      editor.editedSourceCode.value = editor.sourceCode.value
    }
    setTimeout(() => {
      editor.jumpToSourceLine(lineNo)
    }, 60)
  }

  const handleDocumentClick = (e: MouseEvent) => {
    const target = e.target as HTMLElement
    if (!target.closest('.plugin-more-dropdown-container')) {
      activeMoreDropdownPlugin.value = null
    }
    if (!target.closest('.plugin-snippet-dropdown-container')) {
      editor.showSnippetDropdown.value = false
    }
  }

  onMounted(() => {
    document.addEventListener('click', handleDocumentClick)
    void loadPluginList()
    void loadCommunityPluginGate()
  })

  onBeforeUnmount(() => {
    document.removeEventListener('click', handleDocumentClick)
    for (const id of copyTimers) clearTimeout(id)
    copyTimers.clear()
  })

  return {
    // Core tab & list
    activeTab,
    plugins,
    loading,
    reloadLoading,
    togglingPluginName,
    deletingPluginName,
    communityPluginsEnabled,
    communityPluginsSaving,
    communityPluginsSource,
    communityPluginsReadError,
    communityPluginsSourceLabel,
    resettingMetricsPlugin,
    batchToggling,
    resettingAllMetrics,
    fileInputRef,
    uploadingPlugin,
    exportingPluginName,
    exportingAll,
    exportingManifest,
    loadErrors,
    isDiagOpen,
    copiedDiagIndex,
    searchQuery,
    filterMode,
    filterType,
    filterCategory,
    sortBy,
    availableCategories,
    issuePluginsCount,
    filteredPlugins,
    activeMoreDropdownPlugin,
    loadPluginList,
    handleReload,
    toggleCommunityPlugins,
    handleToggle,
    handleDelete,
    handleResetMetrics,
    handleBatchToggle,
    handleResetAllMetrics,
    handleExportManifest,
    handleExportAll,
    handleExportPlugin,
    triggerUploadPlugin,
    handleFileUpload,
    copyInstallCommand,
    toggleMoreDropdown,
    switchTab,
    switchPluginWorkspace,
    openEditorAtLine,
    // Sub-modules
    ...playground,
    ...editor,
    ...market,
    ...modals,
  }
}

export type PluginsCenterContext = ReturnType<typeof createPluginsCenterState>

const PLUGINS_CENTER_KEY: InjectionKey<PluginsCenterContext> = Symbol('PluginsCenterContext')

export function providePluginsCenter(): PluginsCenterContext {
  const state = createPluginsCenterState()
  provide(PLUGINS_CENTER_KEY, state)
  return state
}

export function usePluginsCenterContext(): PluginsCenterContext {
  const ctx = inject(PLUGINS_CENTER_KEY)
  if (!ctx) {
    throw new Error('usePluginsCenterContext must be used inside PluginsCenter')
  }
  return ctx
}
