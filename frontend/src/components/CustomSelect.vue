<script setup lang="ts">
import { ref, onUnmounted, computed, watch, nextTick, useId } from 'vue'
import { ChevronDown, Check } from '@lucide/vue'
import { useI18n } from '../composables/useI18n'

const props = defineProps<{
  id?: string
  modelValue: string | number
  options: { label: string, value: string | number, disabled?: boolean, group?: boolean, indent?: boolean }[]
  placeholder?: string
  disabled?: boolean
  className?: string
  minDropdownWidth?: number
  /** 无障碍标签 */
  ariaLabel?: string
}>()
const emit = defineEmits<{ (e: 'update:modelValue', val: string | number): void }>()

const { t } = useI18n()
const isOpen = ref(false)
const selectRef = ref<HTMLElement | null>(null)
const dropdownRef = ref<HTMLElement | null>(null)
const activeIndex = ref(-1)
const dropdownStyle = ref<Record<string, string>>({})

const selectableOptions = computed(() =>
  props.options.filter((o) => !o.disabled && !o.group)
)

// listbox 关联 id：触发按钮焦点不动、方向键漫游时，
// 靠 aria-activedescendant 让读屏播报当前高亮项
const uid = useId()
const listboxId = `${uid}-listbox`
const optionId = (v: string | number) => `${uid}-opt-${String(v).replace(/[^\w-]/g, '_')}`
const activeDescendant = computed(() => {
  const opt = selectableOptions.value[activeIndex.value]
  return opt ? optionId(opt.value) : undefined
})

const toggle = () => {
  if (props.disabled) return
  isOpen.value = !isOpen.value
  if (isOpen.value) {
    const idx = selectableOptions.value.findIndex((o) => o.value === props.modelValue)
    activeIndex.value = idx >= 0 ? idx : 0
  }
}

const select = (val: string | number) => {
  emit('update:modelValue', val)
  isOpen.value = false
  selectRef.value?.querySelector<HTMLButtonElement>('button')?.focus({ preventScroll: true })
}

/** 键盘导航时保持焦点项在下拉可视区内（长列表滚动场景）。 */
const scrollActiveIntoView = () => {
  if (!dropdownRef.value) return
  const el = dropdownRef.value.querySelector('.ui-dropdown-item-focus')
  el?.scrollIntoView({ block: 'nearest' })
}

const updateDropdownPosition = () => {
  if (!selectRef.value || !isOpen.value) return
  const rect = selectRef.value.getBoundingClientRect()
  if (
    rect.height > 0 &&
    (rect.bottom < 0 || rect.top > window.innerHeight || rect.right < 0 || rect.left > window.innerWidth)
  ) {
    isOpen.value = false
    return
  }
  const dropdownH = 240
  const spaceBelow = window.innerHeight - rect.bottom
  const spaceAbove = rect.top
  const width = Math.min(Math.max(rect.width, props.minDropdownWidth ?? 120), Math.max(120, window.innerWidth - 16))
  const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))

  if (spaceBelow < dropdownH && spaceAbove > spaceBelow) {
    dropdownStyle.value = {
      position: 'fixed',
      left: left + 'px',
      bottom: window.innerHeight - rect.top + 4 + 'px',
      width: width + 'px',
      zIndex: '180',
    }
  } else {
    dropdownStyle.value = {
      position: 'fixed',
      left: left + 'px',
      top: rect.bottom + 4 + 'px',
      width: width + 'px',
      zIndex: '180',
    }
  }
}

const handleClickOutside = (e: MouseEvent) => {
  const target = e.target as Node
  if (selectRef.value?.contains(target)) return
  if (dropdownRef.value?.contains(target)) return
  isOpen.value = false
}

const onKeydown = (e: KeyboardEvent) => {
  if (!isOpen.value) {
    if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      toggle()
    }
    return
  }
  const list = selectableOptions.value
  if (e.key === 'Escape') {
    // stopPropagation：阻止事件冒泡到 Modal 的全局 Escape 监听，
    // 避免收起下拉时把整个弹窗关掉、丢失未保存内容
    e.preventDefault()
    e.stopPropagation()
    isOpen.value = false
    selectRef.value?.querySelector<HTMLButtonElement>('button')?.focus({ preventScroll: true })
    return
  }
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    activeIndex.value = Math.min(activeIndex.value + 1, list.length - 1)
    scrollActiveIntoView()
    return
  }
  if (e.key === 'ArrowUp') {
    e.preventDefault()
    activeIndex.value = Math.max(activeIndex.value - 1, 0)
    scrollActiveIntoView()
    return
  }
  if (e.key === 'Enter' || e.key === ' ') {
    e.preventDefault()
    const opt = list[activeIndex.value]
    if (opt) select(opt.value)
  }
}

watch(isOpen, async (open) => {
  if (open) {
    document.addEventListener('click', handleClickOutside)
    await nextTick()
    if (!isOpen.value) return
    updateDropdownPosition()
    window.addEventListener('scroll', updateDropdownPosition, true)
    window.addEventListener('resize', updateDropdownPosition)
  } else {
    document.removeEventListener('click', handleClickOutside)
    activeIndex.value = -1
    window.removeEventListener('scroll', updateDropdownPosition, true)
    window.removeEventListener('resize', updateDropdownPosition)
  }
})

onUnmounted(() => {
  document.removeEventListener('click', handleClickOutside)
  window.removeEventListener('scroll', updateDropdownPosition, true)
  window.removeEventListener('resize', updateDropdownPosition)
})

const selectedLabel = computed(() => {
  const opt = props.options.find(o => o.value === props.modelValue)
  return opt ? opt.label : (props.placeholder || t('common.selectPlaceholder'))
})

const hasValue = computed(() => {
  return props.options.some(o => o.value === props.modelValue)
})
</script>

<template>
  <div class="relative" ref="selectRef" :class="className || 'w-full'">
    <button
      :id="id"
      type="button"
      :disabled="disabled"
      class="ui-select-trigger"
      :class="[
        disabled ? 'ui-select-trigger-disabled' : '',
        isOpen ? 'ui-select-trigger-open' : '',
      ]"
      :aria-label="ariaLabel || placeholder || t('common.selectPlaceholder')"
      :aria-expanded="isOpen"
      aria-haspopup="listbox"
      :aria-controls="isOpen ? listboxId : undefined"
      :aria-activedescendant="isOpen ? activeDescendant : undefined"
      @click="toggle"
      @keydown="onKeydown"
    >
      <span class="truncate" :class="!hasValue ? 'text-[var(--sp-text-muted)]' : ''">{{ selectedLabel }}</span>
      <ChevronDown class="w-4 h-4 text-[var(--sp-text-muted)] transition-transform duration-200 shrink-0" :class="isOpen ? 'rotate-180' : ''" />
    </button>

    <Teleport to="body">
      <Transition name="dropdown">
        <div
          v-if="isOpen"
          :id="listboxId"
          ref="dropdownRef"
          role="listbox"
          :style="dropdownStyle"
          class="ui-dropdown"
        >
          <button
            v-for="opt in options"
            :id="optionId(opt.value)"
            :key="String(opt.value)"
            type="button"
            role="option"
            :aria-selected="modelValue === opt.value"
            :disabled="opt.disabled || opt.group"
            :title="opt.label"
            class="ui-dropdown-item"
            :class="[
              opt.group ? 'ui-dropdown-group' : opt.disabled ? 'opacity-45 cursor-not-allowed' : '',
              modelValue === opt.value && !opt.disabled && !opt.group ? 'ui-dropdown-item-active' : '',
              !opt.disabled && !opt.group && selectableOptions[activeIndex]?.value === opt.value ? 'ui-dropdown-item-focus' : '',
              opt.indent ? '!pl-6' : '',
            ]"
            @mousedown.prevent
            @click="!opt.disabled && !opt.group && select(opt.value)"
          >
            <span class="truncate">{{ opt.label }}</span>
            <Check v-if="modelValue === opt.value && !opt.disabled && !opt.group" class="w-3.5 h-3.5 shrink-0 text-[var(--sp-accent)]" />
          </button>
          <div v-if="!options.length" class="px-3 py-2.5 text-xs text-[var(--sp-text-muted)] text-center">{{ t('common.noOptions') }}</div>
        </div>
      </Transition>
    </Teleport>
  </div>
</template>

<style scoped>
.dropdown-enter-active,
.dropdown-leave-active {
  transition: opacity 0.14s cubic-bezier(0.2, 0, 0, 1), transform 0.14s cubic-bezier(0.2, 0, 0, 1);
}
.dropdown-enter-from,
.dropdown-leave-to {
  opacity: 0;
  transform: translateY(-4px) scale(0.99);
}
</style>
