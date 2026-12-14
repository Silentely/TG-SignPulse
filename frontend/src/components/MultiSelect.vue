<script setup lang="ts">
import { ref, onUnmounted, computed, watch, nextTick, useId } from 'vue'
import { ChevronDown, Check } from '@lucide/vue'
import { useI18n } from '../composables/useI18n'

const { t } = useI18n()

const props = defineProps<{
  id?: string
  modelValue: string[]
  options: { label: string, value: string }[]
  placeholder?: string
  disabled?: boolean
  className?: string
  allMode?: boolean
  /** 全选首项文案，默认使用 multiSelect.allAccounts，可扩展用于其它多选场景 */
  allLabel?: string
  /** 无障碍名称；缺省回退到占位文案，再回退到多选默认文案 */
  ariaLabel?: string
}>()
const emit = defineEmits<{
  (e: 'update:modelValue', val: string[]): void
  (e: 'update:allMode', val: boolean): void
}>()

const isOpen = ref(false)
const selectRef = ref<HTMLElement | null>(null)
const dropdownRef = ref<HTMLElement | null>(null)
const dropdownStyle = ref<Record<string, string>>({})
/** 键盘导航当前项（对应 options 下标；-1 表示未定位） */
const activeIndex = ref(-1)

const resolvedAllLabel = computed(() => props.allLabel || t('multiSelect.allAccounts'))

// listbox 关联 id：方向键漫游时经 aria-activedescendant 向读屏播报当前项；
// -1 漫游位对应首项（全选）
const uid = useId()
const listboxId = `${uid}-listbox`
const allOptionId = `${uid}-opt-all`
const optionId = (v: string) => `${uid}-opt-${v.replace(/[^\w-]/g, '_')}`
const activeDescendant = computed(() => {
  if (!isOpen.value) return undefined
  if (activeIndex.value === -1) return allOptionId
  const opt = props.options[activeIndex.value]
  return opt ? optionId(opt.value) : undefined
})

const toggle = () => {
  if (props.disabled) return
  isOpen.value = !isOpen.value
  if (isOpen.value) {
    // 重新打开时重置键盘位置到首项（全部），避免残留旧高亮
    activeIndex.value = -1
  }
}

const onKeydown = (e: KeyboardEvent) => {
  if (props.disabled) return
  if (!isOpen.value) {
    if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      toggle()
    }
    return
  }
  if (e.key === 'Escape') {
    // stopPropagation：阻止事件冒泡到 Modal 的全局 Escape 监听，
    // 避免收起下拉时把整个弹窗关掉、丢失未保存内容
    e.preventDefault()
    e.stopPropagation()
    isOpen.value = false
    selectRef.value?.querySelector<HTMLButtonElement>('button')?.focus({ preventScroll: true })
    return
  }
  const list = props.options
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    if (!list.length) {
      activeIndex.value = -1
      return
    }
    activeIndex.value = Math.min(activeIndex.value + 1, list.length - 1)
    scrollActiveIntoView()
    return
  }
  if (e.key === 'ArrowUp') {
    e.preventDefault()
    activeIndex.value = Math.max(activeIndex.value - 1, -1)
    scrollActiveIntoView()
    return
  }
  if (e.key === 'Enter' || e.key === ' ') {
    e.preventDefault()
    if (activeIndex.value === -1) {
      toggleAllMode()
      return
    }
    const opt = list[activeIndex.value]
    if (opt) select(opt.value)
  }
}

/** 键盘导航时保持焦点项在下拉可视区内（长列表滚动场景）。 */
const scrollActiveIntoView = () => {
  if (!dropdownRef.value) return
  if (activeIndex.value === -1) {
    const first = dropdownRef.value.querySelector<HTMLElement>('button')
    first?.scrollIntoView({ block: 'nearest' })
    return
  }
  const el = dropdownRef.value.querySelectorAll('button')[activeIndex.value + 1]
  el?.scrollIntoView({ block: 'nearest' })
}

const toggleAllMode = () => {
  if (props.allMode) {
    emit('update:allMode', false)
    emit('update:modelValue', [])
  } else {
    emit('update:allMode', true)
    emit('update:modelValue', props.options.map(o => o.value))
  }
  isOpen.value = false
  selectRef.value?.querySelector<HTMLButtonElement>('button')?.focus({ preventScroll: true })
}

const select = (val: string) => {
  if (props.allMode) {
    // 全选状态下点选某一项：平滑退出全选，转为选中其余全部项（撤销单个勾选项）
    emit('update:allMode', false)
    emit('update:modelValue', props.options.map(o => o.value).filter(v => v !== val))
    return
  }
  const next = [...props.modelValue]
  const idx = next.indexOf(val)
  if (idx > -1) next.splice(idx, 1)
  else next.push(val)
  emit('update:modelValue', next)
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

  if (spaceBelow < dropdownH && spaceAbove > spaceBelow) {
    dropdownStyle.value = {
      position: 'fixed',
      left: rect.left + 'px',
      bottom: window.innerHeight - rect.top + 4 + 'px',
      width: Math.max(rect.width, 120) + 'px',
      zIndex: '180',
    }
  } else {
    dropdownStyle.value = {
      position: 'fixed',
      left: rect.left + 'px',
      top: rect.bottom + 4 + 'px',
      width: Math.max(rect.width, 120) + 'px',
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

watch(isOpen, async (v) => {
  if (v) {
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
  if (props.allMode) return resolvedAllLabel.value
  if (props.modelValue.length === 0) return props.placeholder || t('multiSelect.placeholder')
  if (props.modelValue.length === 1) return props.options.find(o => o.value === props.modelValue[0])?.label || props.modelValue[0]
  return `${props.modelValue.length} ${t('multiSelect.selected')}`
})
</script>
<template>
  <div class="relative" ref="selectRef" :class="className || 'w-full'">
    <button
      :id="id"
      type="button"
      class="ui-select-trigger"
      :class="isOpen ? 'ui-select-trigger-open' : ''"
      :disabled="disabled"
      :aria-expanded="isOpen"
      :aria-label="ariaLabel || placeholder || t('multiSelect.placeholder')"
      aria-haspopup="listbox"
      :aria-controls="isOpen ? listboxId : undefined"
      :aria-activedescendant="activeDescendant"
      @click="toggle"
      @keydown="onKeydown"
    >
      <span
        class="truncate"
        :class="allMode
          ? 'text-[var(--sp-accent-text)] font-medium'
          : modelValue.length === 0 ? 'text-[var(--sp-text-muted)]' : ''"
      >{{ selectedLabel }}</span>
      <ChevronDown class="w-4 h-4 text-[var(--sp-text-muted)] transition-transform duration-200 shrink-0" :class="isOpen ? 'rotate-180' : ''" />
    </button>

    <Teleport to="body">
      <Transition name="dropdown">
        <div v-if="isOpen" :id="listboxId" ref="dropdownRef" :style="dropdownStyle" class="ui-dropdown" role="listbox">
          <button
            :id="allOptionId"
            type="button"
            role="option"
            :aria-selected="Boolean(allMode)"
            class="ui-dropdown-item border-b border-[var(--sp-border-subtle)] mb-1 pb-2"
            :class="[
              allMode ? 'ui-dropdown-item-active' : '',
              activeIndex === -1 ? 'ui-dropdown-item-focus' : '',
            ]"
            @mousedown.prevent
            @click.stop="toggleAllMode"
          >
            <span class="truncate font-medium">{{ resolvedAllLabel }}</span>
            <Check v-if="allMode" class="w-3.5 h-3.5 shrink-0 text-[var(--sp-accent)]" />
          </button>
          <button
            v-for="(opt, idx) in options"
            :id="optionId(opt.value)"
            :key="opt.value"
            type="button"
            role="option"
            class="ui-dropdown-item"
            :class="[
              allMode || modelValue.includes(opt.value) ? 'ui-dropdown-item-active' : '',
              activeIndex === idx ? 'ui-dropdown-item-focus' : '',
            ]"
            :aria-selected="Boolean(allMode) || modelValue.includes(opt.value)"
            @mousedown.prevent
            @click.stop="select(opt.value)"
          >
            <span class="truncate">{{ opt.label }}</span>
            <Check v-if="allMode || modelValue.includes(opt.value)" class="w-3.5 h-3.5 shrink-0 text-[var(--sp-accent)]" />
          </button>
          <div v-if="!options.length" class="px-3 py-2.5 text-xs text-[var(--sp-text-muted)] text-center">{{ t('multiSelect.noOptions') }}</div>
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
