import { computed, getCurrentInstance, onScopeDispose, ref, watch } from 'vue'
import * as VueRouter from 'vue-router'
import {
  auditPluginSource,
  checkPluginSyntax,
  formatPluginSource,
  getPluginDependencies,
  getPluginSource,
  updatePluginSource,
  type AuditPluginWarning,
  type PluginDependency,
  type PluginInfo,
} from '../lib/api'
import { withToken } from '../lib/api/core'
import { copyToClipboard } from '../lib/clipboard'
import { computeLineDiff, type DiffLine } from '../lib/diff'
import { getLocalizedErrorMessage } from '../lib/types'
import { useConfirm } from './useConfirm'
import { useI18n } from './useI18n'
import { useToast } from './useToast'
import { extractPluginAuditError } from './usePluginsTypes'

export interface PythonCodeEditorHandle {
  insertAtCursor: (text: string) => void
  jumpToLine: (lineNo: number) => void
  focus?: () => void
  getTextarea?: () => HTMLTextAreaElement | null
}

interface UsePluginsEditorOptions {
  loadPluginList: () => Promise<void>
  openTestModal: (plugin: PluginInfo) => void
  registerCopyTimer: (fn: () => void, delay: number) => void
}

export function usePluginsEditor(options: UsePluginsEditorOptions) {
  const { t } = useI18n()
  const toast = useToast()
  const { confirm } = useConfirm()

  const isSourceModalOpen = ref(false)
  const currentSourcePlugin = ref<PluginInfo | null>(null)
  const sourceCode = ref('')
  const sourceLoading = ref(false)
  const sourceCopied = ref(false)
  const isEditingSource = ref(false)
  const editedSourceCode = ref('')
  const savingSource = ref(false)
  const isEditorFullscreen = ref(false)
  const showSnippetDropdown = ref(false)

  // 依赖体检状态
  const pluginDeps = ref<PluginDependency[]>([])
  const loadingDeps = ref(false)

  // 语法检查
  const syntaxChecking = ref(false)
  const syntaxResult = ref<{ valid: boolean; message: string } | null>(null)

  // 静态安全审计
  const auditingSource = ref(false)
  const auditWarnings = ref<AuditPluginWarning[]>([])
  const auditCapabilities = ref<string[]>([])
  const auditScore = ref<number | null>(null)
  const auditRiskLevel = ref<string>('safe')
  const auditDeclared = ref<string[]>([])
  const auditUndeclared = ref<string[]>([])
  const auditCanSaveSafely = ref<boolean>(true)
  const sourceEditorTextarea = ref<HTMLTextAreaElement | null>(null)
  const sourceEditorHandle = ref<PythonCodeEditorHandle | null>(null)

  // 脏状态与页面级防丢拦截（编辑态、非只读内置插件、存在未保存改动）
  const isSourceDirty = computed(
    () =>
      isEditingSource.value &&
      !currentSourcePlugin.value?.builtin &&
      editedSourceCode.value !== sourceCode.value,
  )
  const shouldBlockLeave = computed(() => isSourceModalOpen.value && isSourceDirty.value)

  let beforeUnloadBound = false
  const handleBeforeUnload = (event: BeforeUnloadEvent) => {
    if (!shouldBlockLeave.value) return
    event.preventDefault()
    // 兼容主流浏览器 beforeunload 提示规范
    event.returnValue = ''
  }

  const syncBeforeUnloadListener = (active: boolean) => {
    if (typeof window === 'undefined') return
    if (active && !beforeUnloadBound) {
      window.addEventListener('beforeunload', handleBeforeUnload)
      beforeUnloadBound = true
    } else if (!active && beforeUnloadBound) {
      window.removeEventListener('beforeunload', handleBeforeUnload)
      beforeUnloadBound = false
    }
  }

  watch(
    shouldBlockLeave,
    (active) => {
      syncBeforeUnloadListener(active)
    },
    { immediate: true },
  )

  onScopeDispose(() => {
    syncBeforeUnloadListener(false)
  })

  if (getCurrentInstance()) {
    try {
      const registerRouteLeave = VueRouter.onBeforeRouteLeave
      if (typeof registerRouteLeave === 'function') {
        registerRouteLeave(async () => {
          if (!shouldBlockLeave.value) return true
          const confirmed = await confirm({
            title: t('settings.pluginsUnsavedChangesTitle'),
            message: t('settings.pluginsUnsavedChangesMsg'),
            confirmText: t('settings.pluginsDiscardAndClose'),
            cancelText: t('common.cancel'),
            danger: true,
          })
          if (confirmed) {
            isSourceModalOpen.value = false
            isEditingSource.value = false
            showDiffView.value = false
            syncBeforeUnloadListener(false)
          }
          return confirmed
        })
      }
    } catch {
      // 非路由组件上下文或单测未提供 onBeforeRouteLeave / 未安装 vue-router 时安全降级
    }
  }

  // 格式化与 Diff
  const formattingSource = ref(false)
  const showDiffView = ref(false)
  const sourceDiffLines = computed<DiffLine[]>(() => {
    if (!showDiffView.value) return []
    return computeLineDiff(sourceCode.value, editedSourceCode.value)
  })

  // 源码弹窗请求时序计数：快速切换插件时，晚到的过期响应不得覆盖当前插件
  let sourceRequestSeq = 0

  const copyDepInstall = async (cmd: string) => {
    if (await copyToClipboard(cmd)) {
      toast.success(t('settings.pluginsDependencyCopied', { cmd }))
    } else {
      toast.error(cmd)
    }
  }

  const handleCopyMissingDeps = async () => {
    const missing = pluginDeps.value.filter((d) => !d.installed).map((d) => d.module)
    if (!missing.length) return
    const cmd = `pip install ${missing.join(' ')}`
    if (await copyToClipboard(cmd)) {
      toast.success(t('settings.pluginsCopyPipCommandSuccess'))
    } else {
      toast.error(t('common.copyFailed'))
    }
  }

  const openSourceModal = async (plugin: PluginInfo) => {
    const seq = ++sourceRequestSeq
    currentSourcePlugin.value = plugin
    sourceCode.value = ''
    sourceCopied.value = false
    isEditingSource.value = false
    editedSourceCode.value = ''
    // 一并清理编辑派生状态，避免上一插件的审计告警/Diff/语法结果泄漏到新插件
    auditWarnings.value = []
    auditCapabilities.value = []
    auditScore.value = null
    auditRiskLevel.value = 'safe'
    auditDeclared.value = []
    auditUndeclared.value = []
    auditCanSaveSafely.value = true
    showDiffView.value = false
    syntaxResult.value = null
    isSourceModalOpen.value = true
    sourceLoading.value = true
    pluginDeps.value = []
    loadingDeps.value = true

    void (async () => {
      try {
        const res = await withToken((token) => getPluginDependencies(plugin.name, token))
        if (seq !== sourceRequestSeq) return
        if (res && res.dependencies) {
          pluginDeps.value = res.dependencies
        }
      } catch {
        if (seq !== sourceRequestSeq) return
        pluginDeps.value = []
      } finally {
        if (seq === sourceRequestSeq) loadingDeps.value = false
      }
    })()

    try {
      const res = await withToken((token) => getPluginSource(plugin.name, token))
      if (seq !== sourceRequestSeq) return
      if (res) {
        sourceCode.value = res.source
      }
    } catch (err: unknown) {
      if (seq !== sourceRequestSeq) return
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(`${t('settings.pluginsSourceLoading')}: ${msg}`)
    } finally {
      if (seq === sourceRequestSeq) sourceLoading.value = false
    }
  }

  const toggleEditSource = async () => {
    // 编辑 → 查看方向存在未保存改动时先确认，防止静默丢弃编辑内容
    if (isEditingSource.value && editedSourceCode.value !== sourceCode.value) {
      const confirmed = await confirm({
        title: t('settings.pluginsUnsavedChangesTitle'),
        message: t('settings.pluginsUnsavedChangesMsg'),
        confirmText: t('settings.pluginsDiscardAndClose'),
        cancelText: t('common.cancel'),
        danger: true,
      })
      if (!confirmed) return
    }
    isEditingSource.value = !isEditingSource.value
    syntaxResult.value = null
    if (isEditingSource.value) {
      editedSourceCode.value = sourceCode.value
    } else {
      showDiffView.value = false
    }
  }

  const openTestFromSource = async () => {
    if (!currentSourcePlugin.value) return
    // 与关闭弹窗相同的未保存守卫：编辑态有改动时先确认，防止静默丢弃
    if (isEditingSource.value && editedSourceCode.value !== sourceCode.value) {
      const confirmed = await confirm({
        title: t('settings.pluginsUnsavedChangesTitle'),
        message: t('settings.pluginsUnsavedChangesMsg'),
        confirmText: t('settings.pluginsDiscardAndClose'),
        cancelText: t('common.cancel'),
        danger: true,
      })
      if (!confirmed) return
    }
    const p = currentSourcePlugin.value
    isSourceModalOpen.value = false
    isEditingSource.value = false
    showDiffView.value = false
    options.openTestModal(p)
  }

  const jumpToSourceLine = (lineNo: number) => {
    if (sourceEditorHandle.value) {
      sourceEditorHandle.value.jumpToLine(lineNo)
      return
    }
    if (!sourceEditorTextarea.value) return
    const lines = editedSourceCode.value.split('\n')
    const validLine = Math.max(1, Math.min(Math.floor(Number(lineNo) || 1), lines.length || 1))
    let pos = 0
    for (let i = 0; i < validLine - 1; i++) {
      pos += lines[i].length + 1
    }
    sourceEditorTextarea.value.focus()
    sourceEditorTextarea.value.setSelectionRange(pos, pos + (lines[validLine - 1]?.length || 0))
    const computedLineHeight = sourceEditorTextarea.value
      ? parseFloat(window.getComputedStyle(sourceEditorTextarea.value).lineHeight) || 18
      : 18
    sourceEditorTextarea.value.scrollTop = Math.max(0, (validLine - 4) * computedLineHeight)
  }

  const insertSnippet = (code: string) => {
    showSnippetDropdown.value = false
    if (sourceEditorHandle.value) {
      const prefix = editedSourceCode.value ? '\n' : ''
      sourceEditorHandle.value.insertAtCursor(`${prefix}${code}`)
    } else if (!editedSourceCode.value) {
      editedSourceCode.value = code
    } else {
      editedSourceCode.value = `${editedSourceCode.value}\n\n${code}`
    }
    toast.success(t('settings.pluginsSnippetInserted'))
  }

  const handleAuditSource = async () => {
    if (!editedSourceCode.value) return
    auditingSource.value = true
    auditWarnings.value = []
    auditCapabilities.value = []
    auditScore.value = null
    auditRiskLevel.value = 'safe'
    auditDeclared.value = []
    auditUndeclared.value = []
    auditCanSaveSafely.value = true
    try {
      const res = await withToken((token) => auditPluginSource(editedSourceCode.value, token))
      if (!res) return
      auditWarnings.value = res.warnings || []
      auditCapabilities.value = res.detected_capabilities || []
      auditDeclared.value = res.declared_permissions || []
      auditUndeclared.value = res.undeclared_capabilities || []
      auditScore.value = res.score ?? (res.passed ? 100 : 70)
      auditRiskLevel.value = res.risk_level ?? (res.passed ? 'safe' : 'warning')
      auditCanSaveSafely.value = res.can_save_safely !== false

      if (res.passed) {
        toast.success(t('settings.pluginsAuditSafe'))
      } else {
        toast.warning(t('settings.pluginsAuditWarnings', { n: res.warnings.length }))
      }
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    } finally {
      auditingSource.value = false
    }
  }

  const handleFormatSource = async () => {
    if (!editedSourceCode.value) return
    formattingSource.value = true
    try {
      const res = await withToken((token) => formatPluginSource(editedSourceCode.value, token))
      if (!res) return
      editedSourceCode.value = res.formatted
      if (res.lossy) {
        // 后端 black 缺失降级为 ast.unparse，注释已丢失，明确提示用户
        toast.warning(t('settings.pluginsFormatLossyWarning'))
      } else if (res.changed) {
        toast.success(t('settings.pluginsFormatSuccess'))
      } else {
        toast.info(t('settings.pluginsFormatUnchanged'))
      }
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      toast.error(msg)
    } finally {
      formattingSource.value = false
    }
  }

  const handleCheckSyntax = async () => {
    if (!editedSourceCode.value) return
    syntaxChecking.value = true
    syntaxResult.value = null
    try {
      const res = await withToken((token) => checkPluginSyntax(editedSourceCode.value, token))
      if (!res) return
      if (res.valid) {
        syntaxResult.value = { valid: true, message: t('settings.pluginsSyntaxValid') }
        toast.success(t('settings.pluginsSyntaxValid'))
      } else {
        const msg = res.error || '语法错误'
        syntaxResult.value = { valid: false, message: msg }
        toast.error(msg)
      }
    } catch (err: unknown) {
      const msg = getLocalizedErrorMessage(err, t)
      syntaxResult.value = { valid: false, message: msg }
      toast.error(msg)
    } finally {
      syntaxChecking.value = false
    }
  }

  const toggleDiffView = () => {
    showDiffView.value = !showDiffView.value
  }

  const handleCancelEditSource = async () => {
    if (editedSourceCode.value !== sourceCode.value) {
      const confirmed = await confirm({
        title: t('settings.pluginsUnsavedChangesTitle'),
        message: t('settings.pluginsUnsavedChangesMsg'),
        confirmText: t('settings.pluginsDiscardAndClose'),
        cancelText: t('common.cancel'),
        danger: true,
      })
      if (!confirmed) return
    }
    isEditingSource.value = false
    showDiffView.value = false
  }

  const handleCloseSourceModal = async () => {
    if (isEditingSource.value && editedSourceCode.value !== sourceCode.value) {
      const confirmed = await confirm({
        title: t('settings.pluginsUnsavedChangesTitle'),
        message: t('settings.pluginsUnsavedChangesMsg'),
        confirmText: t('settings.pluginsDiscardAndClose'),
        cancelText: t('common.cancel'),
        danger: true,
      })
      if (!confirmed) return
    }
    isSourceModalOpen.value = false
    isEditingSource.value = false
    showDiffView.value = false
  }

  const saveSourceCode = async (forceSave = false) => {
    if (!currentSourcePlugin.value) return
    savingSource.value = true
    try {
      const res = await withToken((token) =>
        updatePluginSource(currentSourcePlugin.value!.name, editedSourceCode.value, token, forceSave),
      )
      if (res) {
        sourceCode.value = editedSourceCode.value
        isEditingSource.value = false
        toast.success(t('settings.pluginsSaveSourceSuccess'))
        await options.loadPluginList()
      }
    } catch (err: unknown) {
      const { code, message: msg } = extractPluginAuditError(err)
      if (
        !forceSave &&
        (code === 'PLUGIN_AUDIT_BLOCKED' ||
          msg.includes('安全审查未通过') ||
          msg.includes('高危') ||
          msg.includes('critical'))
      ) {
        const confirmed = await confirm({
          title: t('settings.pluginsAuditRiskAlertTitle'),
          message: `${msg}\n\n${t('settings.pluginsAuditRiskAlertConfirm')}`,
          confirmText: t('settings.pluginsAuditForceSave'),
          cancelText: t('common.cancel'),
          danger: true,
        })
        if (confirmed) {
          savingSource.value = false
          await saveSourceCode(true)
          return
        }
      }
      toast.error(`${t('settings.pluginsSaveSourceFailed')}: ${msg}`)
    } finally {
      savingSource.value = false
    }
  }

  const copySourceCode = async () => {
    if (!sourceCode.value) return
    if (!(await copyToClipboard(sourceCode.value))) {
      toast.error(t('settings.pluginsSourceCopyFailed'))
      return
    }
    sourceCopied.value = true
    toast.success(t('settings.pluginsSourceCopied'))
    options.registerCopyTimer(() => {
      sourceCopied.value = false
    }, 2000)
  }

  return {
    isSourceModalOpen,
    currentSourcePlugin,
    sourceCode,
    sourceLoading,
    sourceCopied,
    isEditingSource,
    editedSourceCode,
    savingSource,
    isEditorFullscreen,
    showSnippetDropdown,
    pluginDeps,
    loadingDeps,
    syntaxChecking,
    syntaxResult,
    auditingSource,
    auditWarnings,
    auditCapabilities,
    auditScore,
    auditRiskLevel,
    auditDeclared,
    auditUndeclared,
    auditCanSaveSafely,
    sourceEditorTextarea,
    sourceEditorHandle,
    isSourceDirty,
    formattingSource,
    showDiffView,
    sourceDiffLines,
    copyDepInstall,
    handleCopyMissingDeps,
    openSourceModal,
    toggleEditSource,
    openTestFromSource,
    jumpToSourceLine,
    insertSnippet,
    handleAuditSource,
    handleFormatSource,
    handleCheckSyntax,
    toggleDiffView,
    handleCancelEditSource,
    handleCloseSourceModal,
    saveSourceCode,
    copySourceCode,
  }
}
