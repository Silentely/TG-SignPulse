<script lang="ts">
import { ref as vueRef } from 'vue'

// 模块级弹窗栈标识：跨 Modal 实例共享（script setup 内的变量每实例独立，
// 无法实现"后打开的弹窗接管 Esc/Tab/zIndex"），用响应式数组避免乱序关闭时失步
let nextModalToken = 0
const modalStack = vueRef<number[]>([])

const pushModalToken = () => {
  const token = ++nextModalToken
  modalStack.value = [...modalStack.value, token]
  return token
}

const removeModalToken = (token: number) => {
  if (!token) return
  modalStack.value = modalStack.value.filter((item) => item !== token)
}

const isTopModalToken = (token: number) => {
  const stack = modalStack.value
  return token !== 0 && stack.length > 0 && stack[stack.length - 1] === token
}

const getModalStackIndex = (token: number) => {
  if (!token) return 0
  const idx = modalStack.value.indexOf(token)
  return idx >= 0 ? idx : 0
}

/** 供全局快捷键（如 / 聚焦搜索、Layout Esc 关侧栏）判断当前是否存在打开的弹窗 */
export const hasOpenModal = () => modalStack.value.length > 0
</script>

<script setup lang="ts">
import { X } from '@lucide/vue'
import { computed, onMounted, onUnmounted, watch, nextTick, ref, useId } from 'vue'
import { useI18n } from '../composables/useI18n'
import { useEscClose } from '../composables/useEscClose'
import { lockBodyScroll, unlockBodyScroll } from '../lib/body-scroll-lock'

const props = withDefaults(
  defineProps<{
    title: string
    isOpen: boolean
    maxWidthClass?: string
    /** 语义尺寸档位（未显式传入 maxWidthClass 时生效） */
    size?: 'sm' | 'md' | 'lg' | 'xl' | '2xl' | 'full'
    /** 弹窗形态：居中对话框或右侧滑出抽屉 */
    variant?: 'dialog' | 'drawer'
    /** 叠层层级，未传入时依据 modalStack 自动递增（100, 110, 120...） */
    zIndexClass?: string
    /** 异步提交中：锁定遮罩与 Esc 关闭 */
    busy?: boolean
    /** 是否允许点击遮罩关闭 */
    closeOnBackdrop?: boolean
    /** ARIA 角色 */
    role?: 'dialog' | 'alertdialog'
    /** aria-describedby 关联元素 ID */
    ariaDescribedBy?: string
    /** 显式首焦点 CSS 选择器 */
    initialFocusSelector?: string
    /** 内容区额外 class（覆盖默认 p-5） */
    bodyClass?: string
  }>(),
  {
    maxWidthClass: undefined,
    size: undefined,
    variant: 'dialog',
    zIndexClass: undefined,
    busy: false,
    closeOnBackdrop: true,
    role: 'dialog',
    ariaDescribedBy: undefined,
    initialFocusSelector: undefined,
    bodyClass: undefined,
  }
)

const emit = defineEmits<{
  (e: 'close'): void
  /** 离场动画播完后触发，供调用方串行打开下一个弹窗（避免两层重叠抢焦点） */
  (e: 'closed'): void
  /** 在弹窗内按下 Ctrl/Cmd + Enter 时触发，用于表单快捷提交 */
  (e: 'shortcut-submit'): void
}>()

const { t } = useI18n()
const panelRef = ref<HTMLElement | null>(null)
const titleId = `sp-modal-title-${useId()}`
let previousActive: HTMLElement | null = null
let scrollLocked = false

const currentToken = ref(0)
const stackIndex = computed(() => getModalStackIndex(currentToken.value))

const resolvedWidthClass = computed(() => {
  if (props.maxWidthClass) return props.maxWidthClass
  if (props.variant === 'drawer') {
    switch (props.size) {
      case 'sm':
        return 'max-w-md'
      case 'md':
        return 'max-w-lg'
      case 'lg':
        return 'max-w-2xl'
      case 'xl':
        return 'max-w-3xl'
      case '2xl':
        return 'max-w-4xl'
      case 'full':
        return '!max-w-none w-screen sm:!w-[min(94vw,1200px)]'
      default:
        return 'max-w-2xl'
    }
  }
  switch (props.size) {
    case 'sm':
      return 'max-w-sm'
    case 'md':
      return 'max-w-md'
    case 'lg':
      return 'max-w-lg'
    case 'xl':
      return 'max-w-2xl'
    case '2xl':
      return 'max-w-4xl'
    case 'full':
      return '!max-w-none !w-[min(98vw,1440px)] !h-[92dvh] !max-h-[92dvh]'
    default:
      return 'max-w-md'
  }
})

const containerLayoutClass = computed(() => {
  if (props.variant === 'drawer') {
    return 'fixed inset-0 flex justify-end items-stretch p-0 font-sans'
  }
  if (props.size === 'sm') {
    return 'fixed inset-0 flex items-center justify-center p-4 font-sans'
  }
  if (props.size === 'full') {
    return 'fixed inset-0 flex items-center justify-center p-2 sm:p-4 font-sans'
  }
  return 'fixed inset-0 flex items-end sm:items-center justify-center p-0 sm:p-4 font-sans'
})

const panelSurfaceClass = computed(() => {
  if (props.variant === 'drawer') {
    return 'relative w-full h-[100dvh] max-h-[100dvh] bg-[var(--sp-surface-elevated)] border-l border-[var(--sp-border)] shadow-[var(--sp-shadow-lg)] overflow-hidden flex flex-col rounded-none'
  }
  if (props.size === 'sm' || props.size === 'full') {
    return 'relative w-full ui-card !bg-[var(--sp-surface-elevated)] shadow-[var(--sp-shadow-lg)] overflow-hidden flex flex-col max-h-[92dvh]'
  }
  return 'relative w-full ui-card !bg-[var(--sp-surface-elevated)] shadow-[var(--sp-shadow-lg)] overflow-hidden flex flex-col max-h-[92dvh] sm:max-h-[90dvh] rounded-b-none sm:rounded-[var(--sp-radius-card)]'
})

const FOCUSABLE =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'

// 首焦点优先落表单输入框：DOM 序第一个是 header 的关闭按钮，
// 对表单型弹窗（任务/账号配置）而言落在关闭键上纯属多余一次 Tab
const FORM_FIELD =
  'input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([disabled]), textarea:not([disabled]), select:not([disabled])'

const isElementVisible = (el: HTMLElement) => {
  if (el.hidden || el.getAttribute('aria-hidden') === 'true') return false
  if (el.closest('[hidden], [aria-hidden="true"]')) return false
  if (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
    const style = window.getComputedStyle(el)
    if (style.display === 'none' || style.visibility === 'hidden') return false
  }
  return true
}

const getFocusable = () =>
  panelRef.value
    ? Array.from(panelRef.value.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
        (el) => !el.hasAttribute('disabled') && el.tabIndex !== -1 && isElementVisible(el)
      )
    : []

const getPrimaryField = () => {
  if (!panelRef.value) return null
  const candidates = Array.from(panelRef.value.querySelectorAll<HTMLElement>(FORM_FIELD))
  return candidates.find((el) => isElementVisible(el)) ?? null
}

const focusInitialTarget = () => {
  if (!panelRef.value) return
  if (props.initialFocusSelector) {
    const explicit = panelRef.value.querySelector<HTMLElement>(props.initialFocusSelector)
    if (explicit && !explicit.hasAttribute('disabled') && isElementVisible(explicit)) {
      explicit.focus({ preventScroll: true })
      return
    }
  }
  ;(getPrimaryField() ?? getFocusable()[0] ?? panelRef.value)?.focus({ preventScroll: true })
}

const requestClose = () => {
  if (props.busy) return
  emit('close')
}

const handleBackdropClick = () => {
  if (!props.closeOnBackdrop || props.busy) return
  emit('close')
}

// Esc 关闭：非最顶层弹窗或提交锁定期间不响应
useEscClose(
  () => props.isOpen,
  () => requestClose(),
  { canClose: () => isTopModalToken(currentToken.value) && !props.busy },
)

const onKeydown = (e: KeyboardEvent) => {
  // 嵌套弹窗场景：仅栈顶弹窗接管 Tab 焦点循环与快捷提交；尊重捕获阶段（如拖拽取消/投放）已消费的按键
  if (!props.isOpen || !isTopModalToken(currentToken.value) || e.defaultPrevented) return

  if (!e.isComposing && (e.metaKey || e.ctrlKey) && e.key === 'Enter' && !props.busy) {
    emit('shortcut-submit')
    return
  }

  // 简易焦点陷阱：Tab 在当前栈顶对话框内循环
  if (e.key === 'Tab' && panelRef.value) {
    const focusable = getFocusable()
    if (!focusable.length) return
    const first = focusable[0]
    const last = focusable[focusable.length - 1]
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault()
      last.focus()
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault()
      first.focus()
    }
  }
}

/**
 * 焦点逃逸拉回：仅栈顶模态框启用，避免多层弹窗叠放时互相抢焦点。
 * 允许焦点落在 [role="dialog"], [role="alertdialog"], [role="listbox"], .ui-dropdown 内。
 */
const onFocusIn = (e: FocusEvent) => {
  if (!props.isOpen || !panelRef.value || !isTopModalToken(currentToken.value)) return
  const target = e.target as HTMLElement | null
  if (!target || panelRef.value.contains(target)) return
  if (target.closest('[role="dialog"], [role="alertdialog"], [role="listbox"], .ui-dropdown')) return
  focusInitialTarget()
}

const releaseScrollLock = () => {
  if (scrollLocked) {
    unlockBodyScroll()
    scrollLocked = false
  }
}

watch(
  () => props.isOpen,
  async (open) => {
    if (open) {
      if (!currentToken.value) {
        currentToken.value = pushModalToken()
      }
      if (!scrollLocked) {
        lockBodyScroll()
        scrollLocked = true
      }
      previousActive = document.activeElement as HTMLElement | null
      await nextTick()
      if (props.isOpen) {
        focusInitialTarget()
      }
    } else {
      releaseScrollLock()
      removeModalToken(currentToken.value)
      currentToken.value = 0
      if (previousActive?.focus) {
        try {
          previousActive.focus()
        } catch {
          /* 节点可能已卸载 */
        }
        previousActive = null
      }
    }
  },
  { immediate: true }
)

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  document.addEventListener('focusin', onFocusIn)
})

onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  document.removeEventListener('focusin', onFocusIn)
  releaseScrollLock()
  removeModalToken(currentToken.value)
  currentToken.value = 0
})
</script>

<template>
  <Teleport to="body">
    <Transition :name="variant === 'drawer' ? 'modal-drawer' : 'modal'" @after-leave="emit('closed')">
      <div
        v-if="isOpen"
        :class="[containerLayoutClass, zIndexClass]"
        :style="zIndexClass ? undefined : { zIndex: 100 + stackIndex * 10 }"
        role="presentation"
      >
        <!-- Backdrop：仅底层渲染深色毛玻璃遮罩，嵌套上层仅叠加轻量暗层避免多重模糊 -->
        <div
          class="absolute inset-0 transition-opacity duration-150"
          :class="stackIndex === 0 ? 'bg-black/50 dark:bg-black/70 backdrop-blur-[4px]' : 'bg-black/15 dark:bg-black/25'"
          aria-hidden="true"
          @click="handleBackdropClick"
        />

        <!-- Modal Panel (Elevated Surface) -->
        <div
          ref="panelRef"
          :role="role"
          aria-modal="true"
          tabindex="-1"
          :aria-labelledby="titleId"
          :aria-label="title"
          :aria-describedby="ariaDescribedBy || undefined"
          :class="[panelSurfaceClass, resolvedWidthClass]"
        >
          <!-- Header -->
          <div class="flex items-center justify-between gap-3 px-5 min-h-[3.25rem] py-2.5 border-b border-[var(--sp-border-subtle)] bg-[var(--sp-surface-elevated)] shrink-0">
            <div class="flex items-center gap-3 min-w-0">
              <h3 :id="titleId" class="text-[15px] font-medium text-[var(--sp-text)] tracking-tight truncate">{{ title }}</h3>
              <slot name="header-extra" />
            </div>
            <button
              type="button"
              class="ui-icon-btn shrink-0 cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
              :disabled="busy"
              :aria-label="t('common.close')"
              @click="requestClose"
            >
              <X class="w-4 h-4" />
            </button>
          </div>

          <!-- Optional Sticky Subheader (tabs, step anchors, toolbar) -->
          <div
            v-if="$slots.subheader"
            class="shrink-0 border-b border-[var(--sp-border-subtle)] bg-[var(--sp-surface-subtle)]"
          >
            <slot name="subheader" />
          </div>

          <!-- Content：改为 flex-1 min-h-0 自适应高度，消除大弹窗顶部/底部留白或双重滚动 -->
          <div
            class="flex-1 min-h-0 overflow-y-auto custom-scrollbar text-[var(--sp-text)]"
            :class="bodyClass ?? 'p-5'"
          >
            <slot />
          </div>

          <!-- Footer -->
          <div
            v-if="$slots.footer"
            class="px-5 py-3.5 border-t border-[var(--sp-border-subtle)] bg-[var(--sp-surface-subtle)] flex items-center justify-end gap-2.5 shrink-0"
          >
            <slot name="footer" />
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.modal-enter-active,
.modal-drawer-enter-active {
  transition: opacity var(--sp-dur-fast) var(--sp-ease-out);
}
.modal-leave-active,
.modal-drawer-leave-active {
  transition: opacity 120ms var(--sp-ease-in);
}
.modal-enter-active > div:last-child {
  transition: transform var(--sp-dur-base) var(--sp-ease-out), opacity 180ms var(--sp-ease-out);
  will-change: transform, opacity;
}
.modal-leave-active > div:last-child {
  transition: transform 120ms var(--sp-ease-in), opacity 120ms var(--sp-ease-in);
  will-change: transform, opacity;
}
.modal-drawer-enter-active > div:last-child {
  transition: transform var(--sp-dur-layout) var(--sp-ease-layout), opacity 180ms var(--sp-ease-out);
  will-change: transform, opacity;
}
.modal-drawer-leave-active > div:last-child {
  transition: transform 150ms var(--sp-ease-in), opacity 120ms var(--sp-ease-in);
  will-change: transform, opacity;
}
.modal-enter-from,
.modal-leave-to,
.modal-drawer-enter-from,
.modal-drawer-leave-to {
  opacity: 0;
}
.modal-enter-from > div:last-child,
.modal-leave-to > div:last-child {
  opacity: 0;
  transform: translateY(6px) scale(0.98);
}
.modal-drawer-enter-from > div:last-child,
.modal-drawer-leave-to > div:last-child {
  opacity: 0;
  transform: translateX(28px);
}
@media (prefers-reduced-motion: reduce) {
  .modal-enter-active,
  .modal-leave-active,
  .modal-drawer-enter-active,
  .modal-drawer-leave-active,
  .modal-enter-active > div:last-child,
  .modal-leave-active > div:last-child,
  .modal-drawer-enter-active > div:last-child,
  .modal-drawer-leave-active > div:last-child {
    transition: opacity 0.01ms;
    will-change: auto;
  }
  .modal-enter-from > div:last-child,
  .modal-leave-to > div:last-child,
  .modal-drawer-enter-from > div:last-child,
  .modal-drawer-leave-to > div:last-child {
    transform: none;
  }
}
</style>
