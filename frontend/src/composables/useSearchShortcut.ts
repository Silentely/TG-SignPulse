import { onMounted, onUnmounted, type Ref } from 'vue'
import { hasOpenModal } from '../components/Modal.vue'

/**
 * 列表页全局 `/` 快捷聚焦搜索框：
 * - 存在打开的弹窗/抽屉时不劫持
 * - 焦点已在输入框 / 文本域 / 选择框 / contenteditable 内时不劫持
 */
export function useSearchShortcut(inputRef: Ref<HTMLInputElement | null>) {
  const onKeydown = (e: KeyboardEvent) => {
    if (e.key !== '/' || e.metaKey || e.ctrlKey || e.altKey || e.shiftKey || e.isComposing) return
    if (hasOpenModal()) return

    const target = e.target as HTMLElement | null
    if (target) {
      const tag = target.tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable) {
        return
      }
    }

    const input = inputRef.value
    if (!input || input.disabled) return
    e.preventDefault()
    input.focus()
    input.select?.()
  }

  onMounted(() => {
    window.addEventListener('keydown', onKeydown)
  })

  onUnmounted(() => {
    window.removeEventListener('keydown', onKeydown)
  })
}
