import { computed } from 'vue'
import { useI18n as vueUseI18n } from 'vue-i18n'
import { loadLocaleMessages, type SupportedLocale } from '../i18n'
import { devLog } from '../lib/devLog'
import { storageSet } from '../lib/safe-storage'

let localeSwitchSeq = 0

/**
 * 项目级 i18n 包装器，保持与 vue-i18n 的桥接兼容。
 * 所有翻译已迁移至 vue-i18n（locales/zh-CN.json、locales/en-US.json），
 * 此 composable 仅提供旧版 API 兼容接口，并负责在切换至英文时按需懒加载语言包。
 */
export function useI18n() {
  const { locale, t: vueT, te: vueTe } = vueUseI18n()

  const applyLocale = async (target: SupportedLocale) => {
    const seq = ++localeSwitchSeq
    try {
      await loadLocaleMessages(target)
    } catch (err: unknown) {
      devLog.warn('按需加载语言包失败，保持当前语言', { target, err })
      return
    }
    if (seq !== localeSwitchSeq) return
    locale.value = target
    storageSet('tg-signer-locale', target === 'zh-CN' ? 'zh' : 'en')
  }

  // 兼容旧版 locale 值：vue-i18n 使用 'zh-CN'/'en-US'，旧代码使用 'zh'/'en'
  const legacyLocale = computed({
    get: () => (locale.value === 'zh-CN' ? 'zh' : 'en'),
    set: (val: string) => {
      const target: SupportedLocale = val === 'en' ? 'en-US' : 'zh-CN'
      void applyLocale(target)
    },
  })

  const toggleLanguage = async () => {
    const newLocale: SupportedLocale = locale.value === 'zh-CN' ? 'en-US' : 'zh-CN'
    await applyLocale(newLocale)
  }

  // 包装 vue-i18n 的 t 函数，支持嵌套 key 与命名插值
  function t(key: string, named?: Record<string, unknown>): string {
    return named ? String(vueT(key, named)) : String(vueT(key))
  }

  return { locale: legacyLocale, toggleLanguage, t, te: vueTe }
}
