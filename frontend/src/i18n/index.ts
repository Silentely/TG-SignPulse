import { createI18n } from 'vue-i18n'
import { watch } from 'vue'
import zhCN from '../locales/zh-CN.json'
import { storageGet } from '../lib/safe-storage'

export type SupportedLocale = 'zh-CN' | 'en-US'

// 从 localStorage 读取用户语言偏好，默认中文（存储不可用环境回退默认）
const savedLocale = storageGet('tg-signer-locale') || 'zh'
const initialLocale: SupportedLocale = savedLocale === 'en' ? 'en-US' : 'zh-CN'

const loadedLocales = new Set<SupportedLocale>(['zh-CN'])
let pendingEnLoad: Promise<void> | null = null

const i18n = createI18n({
  legacy: false, // 使用 Composition API 模式
  locale: initialLocale,
  fallbackLocale: 'zh-CN',
  messages: {
    'zh-CN': zhCN,
  },
})

/**
 * 按需懒加载非默认语言包（en-US 单独拆包，避免首屏同时打包 170KB 双语 JSON）。
 */
export async function loadLocaleMessages(target: SupportedLocale): Promise<void> {
  if (loadedLocales.has(target)) return
  if (target === 'en-US') {
    if (!pendingEnLoad) {
      pendingEnLoad = import('../locales/en-US.json')
        .then((mod) => {
          i18n.global.setLocaleMessage('en-US', mod.default)
          loadedLocales.add('en-US')
        })
        .finally(() => {
          pendingEnLoad = null
        })
    }
    await pendingEnLoad
  }
}

export async function ensureInitialLocaleLoaded(): Promise<void> {
  if (initialLocale === 'en-US') {
    try {
      await loadLocaleMessages('en-US')
    } catch {
      // 网络异常时回落默认中文，并同步 <html lang> 与实际展示内容一致
      i18n.global.locale.value = 'zh-CN'
    }
  }
}

if (initialLocale === 'en-US') {
  void ensureInitialLocaleLoaded()
}

// 语言切换时同步 <html lang>：仅首帧初始化不够，运行时切换语言后
// 屏读器发音与页面语言声明需与界面保持一致（含返回 zh 的默认分支）
watch(
  i18n.global.locale,
  (val) => {
    document.documentElement.lang = String(val) === 'en-US' ? 'en-US' : 'zh-CN'
  },
  { immediate: true },
)

export default i18n
