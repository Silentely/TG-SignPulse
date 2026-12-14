import { ref } from 'vue'

export interface ConfirmOptions {
  title: string
  message: string
  /** 确认按钮文案，默认走 i18n common.confirm */
  confirmText?: string
  /** 取消按钮文案，默认走 i18n common.cancel */
  cancelText?: string
  /** 危险操作：红色确认按钮并默认聚焦取消按钮 */
  danger?: boolean
  /** 高危二次确认：要求输入完全匹配的文本（如账号名）后才能解锁确认按钮 */
  requireMatchText?: string
  /** 输入提示标签（可选） */
  requireMatchLabel?: string
  /** 异步确认回调：执行期间保持弹窗锁定并展示 loading/error，失败时不关闭 */
  onConfirm?: () => Promise<void> | void
}

interface ConfirmState extends ConfirmOptions {
  open: boolean
  loading: boolean
  error: string
}

const state = ref<ConfirmState>({
  open: false,
  title: '',
  message: '',
  confirmText: undefined,
  cancelText: undefined,
  danger: false,
  requireMatchText: undefined,
  requireMatchLabel: undefined,
  onConfirm: undefined,
  loading: false,
  error: '',
})

let pending: {
  resolve: (value: boolean) => void
} | null = null

function close(result: boolean) {
  state.value = {
    ...state.value,
    open: false,
    loading: false,
    error: '',
    onConfirm: undefined,
  }
  const p = pending
  pending = null
  p?.resolve(result)
}

/**
 * 全局确认对话框（Promise 化），替代 window.confirm
 */
export function useConfirm() {
  const confirm = (options: ConfirmOptions): Promise<boolean> => {
    // 若已有未关闭的对话框，先以 false 结束，避免悬挂
    if (pending) {
      pending.resolve(false)
      pending = null
    }
    return new Promise<boolean>((resolve) => {
      pending = { resolve }
      state.value = {
        open: true,
        title: options.title,
        message: options.message,
        confirmText: options.confirmText,
        cancelText: options.cancelText,
        danger: !!options.danger,
        requireMatchText: options.requireMatchText,
        requireMatchLabel: options.requireMatchLabel,
        onConfirm: options.onConfirm,
        loading: false,
        error: '',
      }
    })
  }

  const accept = async () => {
    if (!state.value.open || state.value.loading) return
    const handler = state.value.onConfirm
    if (!handler) {
      close(true)
      return
    }
    state.value = {
      ...state.value,
      loading: true,
      error: '',
    }
    try {
      await handler()
      close(true)
    } catch (err: unknown) {
      const msg =
        err instanceof Error
          ? err.message
          : typeof err === 'string'
            ? err
            : 'Request failed'
      state.value = {
        ...state.value,
        loading: false,
        error: msg || 'Request failed',
      }
    }
  }

  const cancel = () => {
    if (state.value.loading) return
    close(false)
  }

  return {
    state,
    confirm,
    accept,
    cancel,
  }
}
