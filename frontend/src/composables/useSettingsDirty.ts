/**
 * 设置页分段脏检查与离开拦截守卫：复用 settings-form 的快照与段元数据。
 */
import { computed, onMounted, onUnmounted, ref, type Ref } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import {
  dirtySectionEntries,
  dirtySectionLabels,
  isAnySectionDirty,
  isSectionDirty,
  SETTINGS_SECTION_META,
  snapAllSections,
  type AiFormState,
  type SettingsFormState,
  type SettingsSection,
  type TgFormState,
} from '../lib/settings-form'
import { useI18n } from './useI18n'
import { useConfirm } from './useConfirm'

export function useSettingsDirty(options: {
  settings: Ref<SettingsFormState>
  tgConfig: Ref<TgFormState>
  aiConfig: Ref<AiFormState>
  reloadAll: () => Promise<void>
}) {
  const { t } = useI18n()
  const { confirm } = useConfirm()

  /** JEV 独立组件脏状态与全量保存钩子 */
  const jevDirty = ref(false)
  let saveJevHandler: (() => Promise<boolean>) | null = null
  const setJevDirty = (dirty: boolean) => {
    jevDirty.value = dirty
  }
  const registerJevSave = (fn: (() => Promise<boolean>) | null) => {
    saveJevHandler = fn
  }
  const saveJev = () =>
    jevDirty.value && saveJevHandler ? saveJevHandler() : Promise.resolve(true)

  /** 分段脏检查基线（分块保存只清对应段） */
  const sectionBaseline = ref<Record<SettingsSection, string> | null>(null)

  const currentSectionSnaps = () =>
    snapAllSections(options.settings.value, options.tgConfig.value, options.aiConfig.value)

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
      [section]: currentSectionSnaps()[section],
    }
  }

  const sectionLabelMap = (): Record<SettingsSection, string> => {
    const map = {} as Record<SettingsSection, string>
    for (const meta of SETTINGS_SECTION_META) {
      map[meta.key] = t(meta.labelKey)
    }
    return map
  }

  const isDirty = computed(
    () => isAnySectionDirty(sectionBaseline.value, currentSectionSnaps()) || jevDirty.value,
  )

  const dirtyLabels = computed(() => {
    const labels = dirtySectionLabels(
      sectionBaseline.value,
      currentSectionSnaps(),
      sectionLabelMap(),
    )
    if (jevDirty.value) {
      labels.push(t('settings.jevConfig'))
    }
    return labels
  })

  const dirtySectionItems = computed<Array<{ section: string; label: string }>>(() => {
    const list = dirtySectionEntries(
      sectionBaseline.value,
      currentSectionSnaps(),
      sectionLabelMap(),
    )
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
    await options.reloadAll()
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

  onMounted(() => {
    // 同步注册 beforeunload：避免异步加载期间卸载导致监听器永久泄漏
    window.addEventListener('beforeunload', onBeforeUnload)
  })

  onUnmounted(() => {
    window.removeEventListener('beforeunload', onBeforeUnload)
  })

  return {
    jevDirty,
    setJevDirty,
    registerJevSave,
    saveJev,
    markAllClean,
    markSectionClean,
    isSectionDirty: (section: SettingsSection) =>
      isSectionDirty(section, sectionBaseline.value, currentSectionSnaps()),
    isDirty,
    dirtyLabels,
    dirtySectionItems,
    discardAllChanges,
  }
}
