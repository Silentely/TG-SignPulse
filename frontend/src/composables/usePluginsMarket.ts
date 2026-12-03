import { computed, ref, type Ref } from 'vue'
import {
  getMarketCatalog,
  getMarketPluginReadme,
  getMarketSource,
  installMarketPlugin,
  uninstallMarketPlugin,
  updateMarketPlugin,
  updateMarketSource,
  type MarketPluginItem,
  type MarketSourceConfig,
} from '../lib/api'
import { withToken } from '../lib/api/core'
import { fetchFreshQuery } from '../lib/query-client'
import { queryKeys } from '../lib/query-keys'
import { renderMarkdown } from '../lib/markdown'
import { getLocalizedErrorMessage } from '../lib/types'
import { useConfirm } from './useConfirm'
import { useI18n } from './useI18n'
import { useToast } from './useToast'
import {
  normalizeMarketSourceType,
  type MarketSortBy,
  type MarketSourceType,
  type MarketStatusFilter,
} from './usePluginsTypes'

interface UsePluginsMarketOptions {
  loadPluginList: () => Promise<void>
  communityPluginsEnabled: Ref<boolean>
}

export function usePluginsMarket(options: UsePluginsMarketOptions) {
  const { t } = useI18n()
  const toast = useToast()
  const { confirm } = useConfirm()

  const marketCatalog = ref<MarketPluginItem[]>([])
  const marketLoading = ref(false)
  const marketCatalogError = ref<string | null>(null)
  const marketSourceConfig = ref<MarketSourceConfig | null>(null)
  const marketSourceType = ref<MarketSourceType>('github')
  const marketCustomUrl = ref('')
  const isSavingSource = ref(false)
  const marketSearchQuery = ref('')
  const marketSelectedCategory = ref('all')
  const marketSelectedStatus = ref<MarketStatusFilter>('all')
  const marketSortBy = ref<MarketSortBy>('default')
  const installingPluginId = ref<string | null>(null)
  const uninstallingPluginId = ref<string | null>(null)
  const isUpdatingAll = ref(false)
  const updateAllProgress = ref({ current: 0, total: 0, currentName: '' })

  // 市场插件文档弹窗
  const isMarketReadmeOpen = ref(false)
  const marketReadmeTitle = ref('')
  const marketReadmeContent = ref('')
  const renderedMarketReadme = computed(() => renderMarkdown(marketReadmeContent.value))
  const marketReadmePlugin = ref<MarketPluginItem | null>(null)
  const loadingMarketReadme = ref(false)

  const upgradableMarketPlugins = computed(() => {
    return marketCatalog.value.filter((p) => p.status === 'upgradable')
  })

  const marketStatusOptions = computed<Array<{ key: MarketStatusFilter; label: string }>>(() => [
    { key: 'all', label: t('settings.marketStatusAll') },
    { key: 'not_installed', label: t('settings.marketStatusNotInstalled') },
    { key: 'loaded', label: t('settings.marketStatusLoaded') },
    { key: 'installed', label: t('settings.marketStatusInstalled') },
    {
      key: 'upgradable',
      label: upgradableMarketPlugins.value.length
        ? `${t('settings.marketStatusUpgradable')} (${upgradableMarketPlugins.value.length})`
        : t('settings.marketStatusUpgradable'),
    },
  ])

  const marketCategoryOptions = computed(() => [
    { key: 'all', label: t('settings.marketCategoryAll') },
    { key: 'utility', label: t('settings.marketCategoryUtility') },
    { key: 'notification', label: t('settings.marketCategoryNotification') },
    { key: 'message', label: t('settings.marketCategoryMessage') },
    { key: 'captcha', label: t('settings.marketCategoryCaptcha') },
    { key: 'helper', label: t('settings.marketCategoryHelper') },
    { key: 'entertainment', label: t('settings.marketCategoryEntertainment') },
  ])

  const fetchMarketCatalog = async (refresh = false) => {
    marketLoading.value = true
    marketCatalogError.value = null
    try {
      await withToken(async (token) => {
        const res = await fetchFreshQuery(queryKeys.plugins.market(), () =>
          getMarketCatalog(token, refresh),
        )
        marketCatalog.value = res.plugins
        if (!marketSourceConfig.value) {
          const normalizedType = normalizeMarketSourceType(res.source_type)
          marketSourceConfig.value = {
            source_type: normalizedType,
            custom_url: '',
            active_url: res.source_url,
          }
          marketSourceType.value = normalizedType
        }
      })
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t, t('settings.marketFetchFailed'))
      marketCatalogError.value = msg
      toast.error(msg)
    } finally {
      marketLoading.value = false
    }
  }

  const fetchMarketSource = async () => {
    try {
      await withToken(async (token) => {
        const res = await getMarketSource(token)
        marketSourceConfig.value = res
        marketSourceType.value = res.source_type
        marketCustomUrl.value = res.custom_url || ''
      })
    } catch {
      // ignore
    }
  }

  const handleSourceChange = async () => {
    isSavingSource.value = true
    try {
      await withToken(async (token) => {
        const res = await updateMarketSource(
          marketSourceType.value,
          marketSourceType.value === 'custom' ? marketCustomUrl.value : undefined,
          token,
        )
        marketSourceConfig.value = res
        toast.success(t('settings.marketSourceSaveSuccess'))
        await fetchMarketCatalog(true)
      })
    } catch (err: unknown) {
      toast.error(getLocalizedErrorMessage(err, t, '切换市场源失败'))
    } finally {
      isSavingSource.value = false
    }
  }

  const quickSwitchSource = async (newType: 'github' | 'jsdelivr' | 'ghproxy') => {
    marketSourceType.value = newType
    await handleSourceChange()
  }

  const handleBatchUpdateAll = async () => {
    if (!options.communityPluginsEnabled.value) {
      toast.error(t('settings.marketCommunityGateOffHint'))
      return
    }
    const targets = upgradableMarketPlugins.value
    if (targets.length === 0 || isUpdatingAll.value) return

    const ok = await confirm({
      title: t('settings.marketUpdateAllConfirmTitle'),
      message: t('settings.marketUpdateAllConfirmMsg', { count: targets.length }),
      confirmText: t('settings.marketUpdateAllBtn', { count: targets.length }),
      cancelText: t('common.cancel'),
    })
    if (!ok) return

    isUpdatingAll.value = true
    updateAllProgress.value = { current: 0, total: targets.length, currentName: '' }
    let successCount = 0

    try {
      for (let i = 0; i < targets.length; i++) {
        const p = targets[i]
        updateAllProgress.value = { current: i + 1, total: targets.length, currentName: p.name }
        try {
          await withToken(async (token) => {
            await updateMarketPlugin(p.id, token)
          })
          successCount++
        } catch (err: unknown) {
          toast.error(`${p.name}: ${getLocalizedErrorMessage(err, t, '更新失败')}`)
        }
      }
      if (successCount > 0) {
        toast.success(t('settings.marketUpdateAllSuccess', { count: successCount }))
        await Promise.all([options.loadPluginList(), fetchMarketCatalog(true)])
      }
    } finally {
      isUpdatingAll.value = false
      updateAllProgress.value = { current: 0, total: 0, currentName: '' }
    }
  }

  const handleInstallMarketPlugin = async (item: MarketPluginItem) => {
    if (!options.communityPluginsEnabled.value) {
      toast.error(t('settings.marketCommunityGateOffHint'))
      return
    }
    installingPluginId.value = item.id
    try {
      await withToken(async (token) => {
        await installMarketPlugin(item.id, token)
        toast.success(t('settings.marketInstallSuccess', { name: item.name }))
        await Promise.all([options.loadPluginList(), fetchMarketCatalog(true)])
      })
    } catch (err: unknown) {
      toast.error(getLocalizedErrorMessage(err, t, '安装插件失败'))
    } finally {
      installingPluginId.value = null
    }
  }

  const handleUpdateMarketPlugin = async (item: MarketPluginItem) => {
    if (!options.communityPluginsEnabled.value) {
      toast.error(t('settings.marketCommunityGateOffHint'))
      return
    }
    installingPluginId.value = item.id
    try {
      await withToken(async (token) => {
        await updateMarketPlugin(item.id, token)
        toast.success(t('settings.marketUpdateSuccess', { name: item.name }))
        await Promise.all([options.loadPluginList(), fetchMarketCatalog(true)])
      })
    } catch (err: unknown) {
      toast.error(getLocalizedErrorMessage(err, t, '更新插件失败'))
    } finally {
      installingPluginId.value = null
    }
  }

  const handleUninstallMarketPlugin = async (item: MarketPluginItem) => {
    const ok = await confirm({
      title: `${t('settings.marketUninstall')} ${item.name}`,
      message: `确定要卸载插件「${item.name}」吗？卸载后本地插件代码将被清除。`,
      confirmText: t('settings.marketUninstall'),
      cancelText: t('common.cancel'),
      danger: true,
    })
    if (!ok) return

    uninstallingPluginId.value = item.id
    try {
      await withToken(async (token) => {
        await uninstallMarketPlugin(item.id, token)
        toast.success(t('settings.marketUninstallSuccess', { name: item.name }))
        await Promise.all([options.loadPluginList(), fetchMarketCatalog(true)])
      })
    } catch (err: unknown) {
      toast.error(getLocalizedErrorMessage(err, t, '卸载插件失败'))
    } finally {
      uninstallingPluginId.value = null
    }
  }

  let readmeRequestSeq = 0

  const openMarketReadme = async (item: MarketPluginItem) => {
    const seq = ++readmeRequestSeq
    marketReadmePlugin.value = item
    marketReadmeTitle.value = item.name
    marketReadmeContent.value = item.readme || ''
    loadingMarketReadme.value = false
    isMarketReadmeOpen.value = true
    if (!item.readme) {
      loadingMarketReadme.value = true
      try {
        await withToken(async (token) => {
          const res = await getMarketPluginReadme(item.id, token)
          if (seq !== readmeRequestSeq || !isMarketReadmeOpen.value) return
          marketReadmeContent.value = res.readme
        })
      } catch {
        if (seq !== readmeRequestSeq || !isMarketReadmeOpen.value) return
        marketReadmeContent.value = `# ${item.name}\n\n${item.description}`
      } finally {
        if (seq === readmeRequestSeq) {
          loadingMarketReadme.value = false
        }
      }
    }
  }

  const filteredMarketPlugins = computed(() => {
    const list = marketCatalog.value.filter((p) => {
      if (marketSearchQuery.value.trim()) {
        const q = marketSearchQuery.value.toLowerCase().trim()
        const match =
          p.name.toLowerCase().includes(q) ||
          p.id.toLowerCase().includes(q) ||
          (p.description && p.description.toLowerCase().includes(q)) ||
          (p.author && p.author.toLowerCase().includes(q)) ||
          (p.tags && p.tags.some((tag) => tag.toLowerCase().includes(q)))
        if (!match) return false
      }
      if (marketSelectedCategory.value !== 'all') {
        if (p.category !== marketSelectedCategory.value) return false
      }
      if (marketSelectedStatus.value !== 'all') {
        if (p.status !== marketSelectedStatus.value) return false
      }
      return true
    })

    if (marketSortBy.value === 'updated') {
      return [...list].sort((a, b) => (b.updated_at || '').localeCompare(a.updated_at || ''))
    }
    if (marketSortBy.value === 'name') {
      return [...list].sort((a, b) => a.name.localeCompare(b.name))
    }
    if (marketSortBy.value === 'status') {
      const statusOrder: Record<string, number> = {
        upgradable: 0,
        not_installed: 1,
        loaded: 2,
        installed: 3,
      }
      return [...list].sort((a, b) => (statusOrder[a.status] ?? 3) - (statusOrder[b.status] ?? 3))
    }
    return list
  })

  return {
    marketCatalog,
    marketLoading,
    marketCatalogError,
    marketSourceConfig,
    marketSourceType,
    marketCustomUrl,
    isSavingSource,
    marketSearchQuery,
    marketSelectedCategory,
    marketSelectedStatus,
    marketSortBy,
    installingPluginId,
    uninstallingPluginId,
    isUpdatingAll,
    updateAllProgress,
    isMarketReadmeOpen,
    marketReadmeTitle,
    marketReadmeContent,
    renderedMarketReadme,
    marketReadmePlugin,
    loadingMarketReadme,
    upgradableMarketPlugins,
    marketStatusOptions,
    marketCategoryOptions,
    filteredMarketPlugins,
    fetchMarketCatalog,
    fetchMarketSource,
    handleSourceChange,
    quickSwitchSource,
    handleBatchUpdateAll,
    handleInstallMarketPlugin,
    handleUpdateMarketPlugin,
    handleUninstallMarketPlugin,
    openMarketReadme,
  }
}
