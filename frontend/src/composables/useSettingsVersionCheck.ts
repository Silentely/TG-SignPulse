/**
 * 应用版本加载与更新检查（模块级共享状态，供 Layout 顶栏与 Settings 设置页复用）。
 */
import { computed, ref } from 'vue'
import {
  getAppVersion,
  checkAppVersion,
  type AppVersionInfo,
  type UpdateCheckInfo,
} from '../lib/api'
import { getAuthToken, withToken } from '../lib/api/core'
import { useI18n } from './useI18n'
import { useToast } from './useToast'
import { devLog } from '../lib/devLog'
import {
  fetchGithubLatestRelease,
  friendlyGithubError,
  isUpdateAvailable,
  loadCachedUpdateCheck,
  safeHttpUrl,
  saveCachedUpdateCheck,
} from '../lib/version-utils'

export type VersionBanner = {
  kind: 'update' | 'latest' | 'error' | 'info'
  text: string
  url?: string | null
}

const DISMISSED_FOREVER_KEY = 'sp_dismissed_version_forever'
const DISMISSED_SESSION_KEY = 'sp_dismissed_version_session'

/** 归一化版本号标签：去除首尾空白及前导 v/V，确保 v2.12.0 与 2.12.0 等价。 */
export function normalizeVersionTag(version: string): string {
  return String(version || '').trim().replace(/^[vV]+/, '')
}

function safeReadStorage(storage: Storage | undefined, key: string): string {
  try {
    return storage?.getItem(key) ?? ''
  } catch {
    return ''
  }
}

function safeWriteStorage(
  storage: Storage | undefined,
  key: string,
  value: string,
): void {
  try {
    storage?.setItem(key, value)
  } catch {
    // 隐私模式或禁用存储时静默降级
  }
}

// 模块级共享状态：防止 Layout.vue 与 Settings.vue 重复发请求或状态不同步
const sharedAppVersion = ref<AppVersionInfo | null>(null)
const sharedVersionLoading = ref(false)
const sharedCheckLoading = ref(false)
const sharedVersionBanner = ref<VersionBanner | null>(null)
const sharedLatestVersion = ref<string>('')
const sharedLatestUrl = ref<string | null>(null)
const sharedUpdateAvailable = ref(false)
const dismissedRevision = ref(0)

let inFlightVersionLoad: Promise<AppVersionInfo | null> | null = null
let inFlightSilentCheck: Promise<void> | null = null
let silentCheckDone = false

export function dismissVersion(
  version: string,
  mode: 'session' | 'forever',
): void {
  const normalized = normalizeVersionTag(version)
  if (!normalized) return
  if (mode === 'forever') {
    safeWriteStorage(
      typeof localStorage !== 'undefined' ? localStorage : undefined,
      DISMISSED_FOREVER_KEY,
      normalized,
    )
  } else {
    safeWriteStorage(
      typeof sessionStorage !== 'undefined' ? sessionStorage : undefined,
      DISMISSED_SESSION_KEY,
      normalized,
    )
  }
  dismissedRevision.value += 1
}

export function isVersionDismissed(version: string): boolean {
  const normalized = normalizeVersionTag(version)
  if (!normalized) return false
  const forever = normalizeVersionTag(
    safeReadStorage(
      typeof localStorage !== 'undefined' ? localStorage : undefined,
      DISMISSED_FOREVER_KEY,
    ),
  )
  if (forever && forever === normalized) return true
  const session = normalizeVersionTag(
    safeReadStorage(
      typeof sessionStorage !== 'undefined' ? sessionStorage : undefined,
      DISMISSED_SESSION_KEY,
    ),
  )
  return Boolean(session && session === normalized)
}

/** 仅供测试清理模块级共享状态。 */
export function resetSharedVersionCheckState(): void {
  sharedAppVersion.value = null
  sharedVersionLoading.value = false
  sharedCheckLoading.value = false
  sharedVersionBanner.value = null
  sharedLatestVersion.value = ''
  sharedLatestUrl.value = null
  sharedUpdateAvailable.value = false
  dismissedRevision.value = 0
  inFlightVersionLoad = null
  inFlightSilentCheck = null
  silentCheckDone = false
}

export function useSettingsVersionCheck() {
  const { t } = useI18n()
  const toast = useToast()

  const setUpdateBanner = (
    kind: VersionBanner['kind'],
    text: string,
    url?: string | null,
  ) => {
    sharedVersionBanner.value = { kind, text, url: safeHttpUrl(url ?? null) }
  }

  const recordUpdateState = (
    available: boolean,
    latestVersion: string | null | undefined,
    latestUrl: string | null | undefined,
  ) => {
    const safeUrl = safeHttpUrl(latestUrl ?? null)
    sharedUpdateAvailable.value = Boolean(available && latestVersion)
    sharedLatestVersion.value = latestVersion ? String(latestVersion) : ''
    sharedLatestUrl.value = safeUrl
  }

  const applyClientCache = () => {
    const cached = loadCachedUpdateCheck()
    if (!cached?.update_available || !cached.latest_version) return
    recordUpdateState(true, cached.latest_version, cached.latest_url)
    setUpdateBanner(
      'update',
      t('settings.updateAvailable', { version: cached.latest_version }),
      cached.latest_url,
    )
  }

  const loadVersion = async (token: string) => {
    if (inFlightVersionLoad) {
      await inFlightVersionLoad
      return
    }
    sharedVersionLoading.value = true
    const run = (async () => {
      try {
        const info = await getAppVersion(token)
        sharedAppVersion.value = info
        applyClientCache()
        return info
      } catch (e: unknown) {
        devLog.error('Failed to load app version', e)
        return null
      } finally {
        sharedVersionLoading.value = false
        inFlightVersionLoad = null
      }
    })()
    inFlightVersionLoad = run
    await run
  }

  const runBrowserFallbackCheck = async (
    currentVersion: string,
    silent = false,
  ) => {
    const latest = await fetchGithubLatestRelease()
    const available = isUpdateAvailable(currentVersion, latest.version)
    const safeUrl = safeHttpUrl(latest.url)
    saveCachedUpdateCheck({
      latest_version: latest.version,
      latest_url: safeUrl,
      update_available: available,
      checked_at: new Date().toISOString(),
      error: null,
    })
    recordUpdateState(available, latest.version, safeUrl)
    if (available) {
      setUpdateBanner(
        'update',
        t('settings.updateAvailable', { version: latest.version }),
        safeUrl,
      )
    } else if (!silent) {
      setUpdateBanner('latest', t('settings.alreadyLatest'))
    }
  }

  const showFromRemote = (uc: UpdateCheckInfo, silent = false) => {
    if (uc.error && !uc.latest_version) {
      if (!silent) {
        setUpdateBanner(
          'error',
          t('settings.updateCheckFailed', { error: uc.error }),
        )
      }
      return
    }
    const safeUrl = safeHttpUrl(uc.latest_url)
    if (uc.update_available && uc.latest_version) {
      saveCachedUpdateCheck({
        latest_version: uc.latest_version,
        latest_url: safeUrl,
        update_available: true,
        checked_at: uc.checked_at || new Date().toISOString(),
        error: null,
      })
      recordUpdateState(true, uc.latest_version, safeUrl)
      setUpdateBanner(
        'update',
        t('settings.updateAvailable', { version: uc.latest_version }),
        safeUrl,
      )
      return
    }
    saveCachedUpdateCheck({
      latest_version: uc.latest_version,
      latest_url: safeUrl,
      update_available: false,
      checked_at: uc.checked_at || new Date().toISOString(),
      error: null,
    })
    recordUpdateState(false, uc.latest_version, safeUrl)
    if (!silent) {
      setUpdateBanner('latest', t('settings.alreadyLatest'))
    }
  }

  /**
   * 静默版本检查：供 Layout 顶栏与 Settings 页共享，失败绝不弹 Toast，并发自动去重。
   */
  const checkLatestVersionSilently = async (explicitToken?: string) => {
    const token = explicitToken || getAuthToken()
    if (!token) return
    if (silentCheckDone) return
    if (inFlightSilentCheck) {
      await inFlightSilentCheck
      return
    }

    const task = (async () => {
      try {
        if (!sharedAppVersion.value) {
          await loadVersion(token)
        }
        const currentInfo = sharedAppVersion.value
        if (!currentInfo) return

        // 若本地缓存已明确提示有新版本，直接复用避免冗余外网请求
        const cached = loadCachedUpdateCheck()
        if (cached && cached.checked_at && !cached.error) {
          if (cached.update_available && cached.latest_version) {
            recordUpdateState(true, cached.latest_version, cached.latest_url)
            setUpdateBanner(
              'update',
              t('settings.updateAvailable', { version: cached.latest_version }),
              cached.latest_url,
            )
          }
          silentCheckDone = true
          return
        }

        if (currentInfo.update_check_enabled) {
          try {
            const res = await checkAppVersion(token, false)
            sharedAppVersion.value = {
              version: res.version,
              git_sha: res.git_sha,
              git_branch: res.git_branch,
              build_time: res.build_time,
              app_name: res.app_name,
              python: res.python,
              update_check_enabled: res.update_check_enabled,
            }
            if (res.update_check.error && !res.update_check.latest_version) {
              try {
                await runBrowserFallbackCheck(res.version, true)
              } catch {
                // 静默失败：离线或 GitHub 限流不弹 Toast
              }
            } else {
              showFromRemote(res.update_check, true)
            }
            silentCheckDone = true
            return
          } catch {
            try {
              await runBrowserFallbackCheck(currentInfo.version, true)
            } catch {
              // 静默失败
            }
            silentCheckDone = true
            return
          }
        }
        silentCheckDone = true
      } catch {
        // 静默失败：不抛错、不弹 Toast
      } finally {
        inFlightSilentCheck = null
      }
    })()

    inFlightSilentCheck = task
    await task
  }

  const handleCheckUpdate = async (force = true) => {
    if (!sharedAppVersion.value) return
    return withToken(async (token) => {
      if (!sharedAppVersion.value) return
      sharedCheckLoading.value = true
      sharedVersionBanner.value = null
      const current = sharedAppVersion.value.version

      try {
        if (sharedAppVersion.value.update_check_enabled) {
          try {
            const res = await checkAppVersion(token, force)
            sharedAppVersion.value = {
              version: res.version,
              git_sha: res.git_sha,
              git_branch: res.git_branch,
              build_time: res.build_time,
              app_name: res.app_name,
              python: res.python,
              update_check_enabled: res.update_check_enabled,
            }
            if (res.update_check.error && !res.update_check.latest_version) {
              try {
                await runBrowserFallbackCheck(res.version)
              } catch (browserErr) {
                const msg =
                  res.update_check.error || friendlyGithubError(browserErr)
                setUpdateBanner(
                  'error',
                  t('settings.updateCheckFailed', { error: msg }),
                )
              }
              return
            }
            showFromRemote(res.update_check)
            return
          } catch {
            try {
              await runBrowserFallbackCheck(current)
            } catch (browserErr) {
              setUpdateBanner(
                'error',
                t('settings.updateCheckFailed', {
                  error: friendlyGithubError(browserErr),
                }),
              )
            }
            return
          }
        }
        setUpdateBanner('info', t('settings.updateCheckDisabled'))
        try {
          await runBrowserFallbackCheck(current)
        } catch (browserErr) {
          setUpdateBanner(
            'error',
            t('settings.updateCheckFailed', {
              error: friendlyGithubError(browserErr),
            }),
          )
        }
      } finally {
        sharedCheckLoading.value = false
        const result = sharedVersionBanner.value as VersionBanner | null
        if (result?.kind === 'error') toast.error(result.text)
        else if (result?.kind === 'update') toast.info(result.text)
        else if (result?.kind === 'latest') toast.success(result.text)
      }
    })
  }

  const hasVisibleUpdate = computed(() => {
    void dismissedRevision.value
    return (
      sharedUpdateAvailable.value &&
      Boolean(sharedLatestVersion.value) &&
      !isVersionDismissed(sharedLatestVersion.value)
    )
  })

  return {
    appVersion: sharedAppVersion,
    versionLoading: sharedVersionLoading,
    checkLoading: sharedCheckLoading,
    versionBanner: sharedVersionBanner,
    latestVersion: sharedLatestVersion,
    latestUrl: sharedLatestUrl,
    hasVisibleUpdate,
    loadVersion,
    handleCheckUpdate,
    checkLatestVersionSilently,
    dismissVersion,
    isVersionDismissed,
    normalizeVersionTag,
  }
}
