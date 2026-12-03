import { computed, getCurrentInstance, onScopeDispose, watch, type Ref } from 'vue'
import * as VueRouter from 'vue-router'
import { useConfirm } from './useConfirm'

export interface FormDirtyGuardOptions {
  /** 当前表单是否存在未保存改动 */
  isDirty: Ref<boolean>
  /** 当前表单/弹窗是否处于激活态，默认始终激活 */
  active?: Ref<boolean>
  /** 确认框文案构造（函数形式便于响应语言切换） */
  getPrompt: () => {
    title: string
    message: string
    confirmText: string
    cancelText: string
  }
  /** 是否拦截浏览器刷新/关闭标签页，默认 true */
  guardBeforeUnload?: boolean
  /** 是否拦截 vue-router 路由离开，默认 true */
  guardRouteLeave?: boolean
  /** 用户在路由离开确认框点击“放弃并离开”后的可选清理回调 */
  onConfirmLeave?: () => void
}

/**
 * 通用表单脏状态防丢保护基座：
 * 统一收敛弹窗关闭确认、beforeunload 与 onBeforeRouteLeave 拦截，
 * 并在作用域销毁时自动清理监听器。
 */
export function useFormDirtyGuard(options: FormDirtyGuardOptions) {
  const { confirm } = useConfirm()
  const guardBeforeUnload = options.guardBeforeUnload ?? true
  const guardRouteLeave = options.guardRouteLeave ?? true

  const shouldBlock = computed(
    () => Boolean(options.isDirty.value) && (options.active ? Boolean(options.active.value) : true),
  )

  const confirmDiscard = async (): Promise<boolean> => {
    if (!shouldBlock.value) return true
    const prompt = options.getPrompt()
    return confirm({
      title: prompt.title,
      message: prompt.message,
      confirmText: prompt.confirmText,
      cancelText: prompt.cancelText,
      danger: true,
    })
  }

  let closePending = false
  const requestClose = async (onClose: () => void, isBusy = false): Promise<boolean> => {
    if (isBusy || closePending) return false
    closePending = true
    try {
      const ok = await confirmDiscard()
      if (!ok) return false
      onClose()
      return true
    } finally {
      closePending = false
    }
  }

  let beforeUnloadBound = false
  const handleBeforeUnload = (event: BeforeUnloadEvent) => {
    if (!shouldBlock.value) return
    event.preventDefault()
    event.returnValue = ''
  }

  const syncBeforeUnload = (active: boolean) => {
    if (!guardBeforeUnload || typeof window === 'undefined') return
    if (active && !beforeUnloadBound) {
      window.addEventListener('beforeunload', handleBeforeUnload)
      beforeUnloadBound = true
    } else if (!active && beforeUnloadBound) {
      window.removeEventListener('beforeunload', handleBeforeUnload)
      beforeUnloadBound = false
    }
  }

  if (guardBeforeUnload) {
    watch(shouldBlock, syncBeforeUnload, { immediate: true })
    onScopeDispose(() => syncBeforeUnload(false))
  }

  if (guardRouteLeave && getCurrentInstance()) {
    try {
      const registerRouteLeave = VueRouter.onBeforeRouteLeave
      if (typeof registerRouteLeave === 'function') {
        registerRouteLeave(async () => {
          if (!shouldBlock.value) return true
          const ok = await confirmDiscard()
          if (ok) {
            options.onConfirmLeave?.()
          }
          return ok
        })
      }
    } catch {
      // 单测未安装 vue-router 上下文时静默跳过
    }
  }

  return {
    shouldBlock,
    confirmDiscard,
    requestClose,
  }
}
