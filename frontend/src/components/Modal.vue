<script lang="ts">
// 模块级弹窗栈标识：跨 Modal 实例共享（script setup 内的变量每实例独立，
// 无法实现"后打开的弹窗接管 Esc"），用栈结构避免乱序关闭时顶层指针失步
let nextModalToken = 0
const modalStack: number[] = []

const pushModalToken = () => {
  const token = ++nextModalToken
  modalStack.push(token)
  return token
}

const removeModalToken = (token: number) => {
  if (!token) return
  const idx = modalStack.lastIndexOf(token)
  if (idx !== -1) modalStack.splice(idx, 1)
}

const isTopModalToken = (token: number) =>
  token !== 0 && modalStack.length > 0 && modalStack[modalStack.length - 1] === token
</script>

<script setup lang="ts">
import { X } from 'lucide-vue-next'
import { onMounted, onUnmounted, watch, nextTick, ref } from 'vue'
import { useI18n } from '../composables/useI18n'
import { useEscClose } from '../composables/useEscClose'
import { lockBodyScroll, unlockBodyScroll } from '../lib/body-scroll-lock'

const props = withDefaults(
  defineProps<{
    title: string
    isOpen: boolean
    maxWidthClass?: string
    /** 叠层层级，确认框等需高于普通业务弹窗 */
    zIndexClass?: string
  }>(),
  {
    maxWidthClass: 'max-w-md',
    zIndexClass: 'z-[100]',
  }
)

const emit = defineEmits<{
  (e: 'close'): void
  /** 离场动画播完后触发，供调用方串行打开下一个弹窗（避免两层重叠抢焦点） */
  (e: 'closed'): void
}>()

const { t } = useI18n()
const panelRef = ref<HTMLElement | null>(null)
let previousActive: HTMLElement | null = null
let scrollLocked = false

// 嵌套弹窗（如确认框叠在业务弹窗上）时，Esc 应只关闭最顶层的弹窗：
// 各 Modal 实例在 open 时压栈，关闭/卸载时从栈中移除；keydown 只响应位于栈顶的弹窗
let currentToken = 0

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

// Esc 关闭：非最顶层弹窗不响应，把关闭权留给上层（后打开的）弹窗
useEscClose(
  () => props.isOpen,
  () => emit('close'),
  { canClose: () => isTopModalToken(currentToken) },
)

const onKeydown = (e: KeyboardEvent) => {
  if (!props.isOpen) return
  // 简易焦点陷阱：Tab 在对话框内循环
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
 * 焦点逃逸拉回：模态对话框打开期间，若焦点意外落到对话框外
 * （如浏览器地址栏、扩展 UI、点击被遮罩遗漏的角落），立即拉回首个可聚焦元素。
 * 焦点落在任意 [role="dialog"]（含嵌套确认框）或 Teleport 到 body 的下拉菜单（[role="listbox"], .ui-dropdown）内时放行。
 * panel 本身可聚焦（tabindex=-1），纯展示型对话框也保证焦点不逃逸。
 */
const onFocusIn = (e: FocusEvent) => {
  if (!props.isOpen || !panelRef.value) return
  const target = e.target as HTMLElement | null
  if (!target || panelRef.value.contains(target)) return
  // 嵌套对话框与 Teleport 弹层（如 CustomSelect / MultiSelect 下拉菜单）：内层焦点属于合法目标，放行
  if (target.closest('[role="dialog"], [role="listbox"], .ui-dropdown')) return
  const focusable = getFocusable()
  const targetToFocus = getPrimaryField() ?? focusable[0] ?? panelRef.value
  targetToFocus?.focus({ preventScroll: true })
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
      // 压栈登记为最顶层：后打开的弹窗成为 Esc 的唯一响应者
      if (!currentToken) {
        currentToken = pushModalToken()
      }
      if (!scrollLocked) {
        lockBodyScroll()
        scrollLocked = true
      }
      previousActive = document.activeElement as HTMLElement | null
      await nextTick()
      ;(getPrimaryField() ?? getFocusable()[0] ?? panelRef.value)?.focus({ preventScroll: true })
    } else {
      releaseScrollLock()
      removeModalToken(currentToken)
      currentToken = 0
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
  // 未走关闭流程直接卸载（如父组件销毁）时从弹窗栈移除
  removeModalToken(currentToken)
  currentToken = 0
})
</script>

<template>
  <Teleport to="body">
    <Transition name="modal" @after-leave="emit('closed')">
      <div
        v-if="isOpen"
        class="fixed inset-0 flex items-center justify-center p-4 font-sans"
        :class="zIndexClass"
        role="presentation"
      >
        <!-- Backdrop -->
        <div
          class="absolute inset-0 bg-black/50 dark:bg-black/70 backdrop-blur-[4px]"
          aria-hidden="true"
          @click="emit('close')"
        />

        <!-- Modal Panel (Antigravity Elevated Surface) -->
        <div
          ref="panelRef"
          role="dialog"
          aria-modal="true"
          tabindex="-1"
          :aria-label="title"
          :class="[
            'relative w-full ui-card !bg-[var(--sp-surface-elevated)] shadow-[var(--sp-shadow-lg)] overflow-hidden flex flex-col max-h-[90vh]',
            maxWidthClass,
          ]"
        >
          <!-- Header -->
          <div class="flex items-center justify-between px-5 h-13 min-h-[3.25rem] border-b border-[var(--sp-border-subtle)] bg-[var(--sp-surface-elevated)] shrink-0">
            <div class="flex items-center gap-3 min-w-0">
              <h3 class="text-[15px] font-medium text-[var(--sp-text)] tracking-tight truncate">{{ title }}</h3>
              <slot name="header-extra" />
            </div>
            <button
              type="button"
              class="ui-icon-btn shrink-0 cursor-pointer"
              :aria-label="t('common.close')"
              @click="emit('close')"
            >
              <X class="w-4 h-4" />
            </button>
          </div>

          <!-- Content -->
          <div class="p-5 overflow-y-auto max-h-[70vh] custom-scrollbar text-[var(--sp-text)]">
            <slot />
          </div>

          <!-- Footer -->
          <div
            v-if="$slots.footer"
            class="px-5 py-3.5 border-t border-[var(--sp-border-subtle)] bg-[var(--sp-surface-subtle)] flex justify-end gap-2.5 shrink-0"
          >
            <slot name="footer" />
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.modal-enter-active {
  transition: opacity 0.16s ease-out;
}
.modal-leave-active {
  transition: opacity 0.12s ease-in;
}
.modal-enter-active > div:last-child {
  transition: transform 0.18s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.18s ease-out;
  will-change: transform, opacity;
}
.modal-leave-active > div:last-child {
  transition: transform 0.12s ease-in, opacity 0.12s ease-in;
  will-change: transform, opacity;
}
.modal-enter-from,
.modal-leave-to {
  opacity: 0;
}
.modal-enter-from > div:last-child,
.modal-leave-to > div:last-child {
  opacity: 0;
  transform: translateY(6px) scale(0.98);
}
@media (prefers-reduced-motion: reduce) {
  .modal-enter-active,
  .modal-leave-active,
  .modal-enter-active > div:last-child,
  .modal-leave-active > div:last-child {
    transition: opacity 0.01ms;
    will-change: auto;
  }
  .modal-enter-from > div:last-child,
  .modal-leave-to > div:last-child {
    transform: none;
  }
}
</style>
