<script setup lang="ts">
import { ref, computed, watch, onUnmounted, nextTick, useId } from 'vue'
import { ChevronDown, ChevronLeft, ChevronRight, X } from '@lucide/vue'
import { useI18n } from '../composables/useI18n'
import { useEscClose } from '../composables/useEscClose'

const { locale, t } = useI18n()

const props = defineProps<{
  modelValue: string
  placeholder?: string
}>()
const emit = defineEmits<{ (e: 'update:modelValue', val: string): void }>()

const isOpen = ref(false)
const pickerRef = ref<HTMLElement | null>(null)
const panelRef = ref<HTMLElement | null>(null)
const triggerRef = ref<HTMLElement | null>(null)
const panelStyle = ref<Record<string, string>>({})

const viewYear = ref(new Date().getFullYear())
const viewMonth = ref(new Date().getMonth())

const uid = useId()
const dayCellId = (date: string) => `${uid}-day-${date}`
/** 日历网格键盘光标：roving tabindex，仅光标所在日期可 Tab 到达，
 * 方向键在日期间移动（±1/±7），避免逐格 Tab 穿越整月 */
const gridCursor = ref('')

const pad2 = (n: number) => String(n).padStart(2, '0')
const dateStrOf = (y: number, m: number, d: number) => `${y}-${pad2(m + 1)}-${pad2(d)}`
const todayDateStr = () => {
  const t = new Date()
  return dateStrOf(t.getFullYear(), t.getMonth(), t.getDate())
}

const updatePanelPosition = () => {
  if (!triggerRef.value || !isOpen.value) return
  const rect = triggerRef.value.getBoundingClientRect()
  if (
    rect.height > 0 &&
    (rect.bottom < 0 || rect.top > window.innerHeight || rect.right < 0 || rect.left > window.innerWidth)
  ) {
    isOpen.value = false
    return
  }
  const panelW = 272
  const panelH = 310
  const margin = 8
  const left = Math.max(margin, Math.min(rect.right - panelW, window.innerWidth - panelW - margin))
  const spaceBelow = window.innerHeight - rect.bottom
  const spaceAbove = rect.top

  if (spaceBelow < panelH && spaceAbove > spaceBelow) {
    panelStyle.value = {
      position: 'fixed',
      left: `${left}px`,
      bottom: `${window.innerHeight - rect.top + 6}px`,
      zIndex: '180',
    }
  } else {
    panelStyle.value = {
      position: 'fixed',
      left: `${left}px`,
      top: `${rect.bottom + 6}px`,
      zIndex: '180',
    }
  }
}

const toggle = () => {
  isOpen.value = !isOpen.value
  if (isOpen.value) {
    if (props.modelValue) {
      const d = new Date(props.modelValue + 'T00:00:00')
      viewYear.value = d.getFullYear()
      viewMonth.value = d.getMonth()
    }
    // 网格光标定位：已选日期 > 今天（若在当前视图月）> 当月 1 日
    const today = todayDateStr()
    const inView = today.startsWith(`${viewYear.value}-${pad2(viewMonth.value + 1)}-`)
    gridCursor.value = props.modelValue || (inView ? today : dateStrOf(viewYear.value, viewMonth.value, 1))
    // 打开后计算浮层坐标，并把焦点进网格，键盘用户立即可用方向键选日期
    nextTick(() => {
      if (!isOpen.value) return
      updatePanelPosition()
      document.getElementById(dayCellId(gridCursor.value))?.focus()
    })
  }
}

const moveGridCursor = (deltaDays: number) => {
  const base = gridCursor.value
    ? new Date(gridCursor.value + 'T00:00:00')
    : new Date(viewYear.value, viewMonth.value, 1)
  base.setDate(base.getDate() + deltaDays)
  // 跨月移动时同步切换视图月份
  viewYear.value = base.getFullYear()
  viewMonth.value = base.getMonth()
  gridCursor.value = dateStrOf(base.getFullYear(), base.getMonth(), base.getDate())
  nextTick(() => {
    document.getElementById(dayCellId(gridCursor.value))?.focus()
  })
}

const onDayKeydown = (e: KeyboardEvent) => {
  if (e.key === 'Escape') {
    e.preventDefault()
    e.stopPropagation()
    isOpen.value = false
    triggerRef.value?.focus()
    return
  }
  const moves: Record<string, number> = {
    ArrowLeft: -1,
    ArrowRight: 1,
    ArrowUp: -7,
    ArrowDown: 7,
  }
  const delta = moves[e.key]
  if (delta === undefined) return
  e.preventDefault()
  moveGridCursor(delta)
}

const handleClickOutside = (e: MouseEvent) => {
  const target = e.target as Node
  if (pickerRef.value?.contains(target)) return
  if (panelRef.value?.contains(target)) return
  isOpen.value = false
}

// Esc 收起面板并归还焦点给触发按钮，与 Modal 的焦点归还约定一致
useEscClose(isOpen, () => {
  isOpen.value = false
  triggerRef.value?.focus()
})

watch(isOpen, async (open) => {
  if (open) {
    document.addEventListener('click', handleClickOutside)
    await nextTick()
    if (!isOpen.value) return
    updatePanelPosition()
    window.addEventListener('scroll', updatePanelPosition, true)
    window.addEventListener('resize', updatePanelPosition)
  } else {
    document.removeEventListener('click', handleClickOutside)
    window.removeEventListener('scroll', updatePanelPosition, true)
    window.removeEventListener('resize', updatePanelPosition)
  }
})

onUnmounted(() => {
  document.removeEventListener('click', handleClickOutside)
  window.removeEventListener('scroll', updatePanelPosition, true)
  window.removeEventListener('resize', updatePanelPosition)
})

// 周起点：2026-08-02（UTC）为周日，作为 getDay()=0 的稳定基准生成星期缩写
const SUNDAY_UTC = Date.UTC(2026, 7, 2)

const weekDays = computed(() => {
  // zh 用窄格式保持单字视觉（日一二…），en 用短格式（Sun Mon…），不再硬编码数组
  const fmt = new Intl.DateTimeFormat(locale.value === 'zh' ? 'zh-CN' : 'en-US', {
    weekday: locale.value === 'zh' ? 'narrow' : 'short',
    timeZone: 'UTC',
  })
  return Array.from({ length: 7 }, (_, i) => fmt.format(new Date(SUNDAY_UTC + i * 86_400_000)))
})

const monthLabel = computed(() => {
  const d = new Date(viewYear.value, viewMonth.value, 1)
  const isZh = locale.value === 'zh'
  const month = isZh
    ? viewMonth.value + 1
    : d.toLocaleDateString('en-US', { month: 'short' })
  return t('datePicker.monthLabel', { year: viewYear.value, month })
})

const days = computed(() => {
  const firstDay = new Date(viewYear.value, viewMonth.value, 1).getDay()
  const daysInMonth = new Date(viewYear.value, viewMonth.value + 1, 0).getDate()
  const result: { day: number; date: string; isToday: boolean; isSelected: boolean }[] = []

  for (let i = 0; i < firstDay; i++) {
    result.push({ day: 0, date: '', isToday: false, isSelected: false })
  }

  const today = new Date()
  const todayStr = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(today.getDate()).padStart(2, '0')}`

  for (let d = 1; d <= daysInMonth; d++) {
    const dateStr = `${viewYear.value}-${String(viewMonth.value + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`
    result.push({
      day: d,
      date: dateStr,
      isToday: dateStr === todayStr,
      isSelected: dateStr === props.modelValue
    })
  }
  return result
})

const prevMonth = () => {
  if (viewMonth.value === 0) {
    viewMonth.value = 11
    viewYear.value--
  } else {
    viewMonth.value--
  }
  // 视图月变化后网格光标跟随到新视图，避免 roving tabindex 无宿主
  gridCursor.value = dateStrOf(viewYear.value, viewMonth.value, 1)
}

const nextMonth = () => {
  if (viewMonth.value === 11) {
    viewMonth.value = 0
    viewYear.value++
  } else {
    viewMonth.value++
  }
  gridCursor.value = dateStrOf(viewYear.value, viewMonth.value, 1)
}

const selectDate = (dateStr: string) => {
  if (!dateStr) return
  emit('update:modelValue', dateStr)
  isOpen.value = false
  // 选定后焦点归还触发按钮，键盘操作链路闭合
  triggerRef.value?.focus()
}

const clear = (e: Event) => {
  e.stopPropagation()
  emit('update:modelValue', '')
}

const goToday = () => {
  const today = new Date()
  const dateStr = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(today.getDate()).padStart(2, '0')}`
  viewYear.value = today.getFullYear()
  viewMonth.value = today.getMonth()
  emit('update:modelValue', dateStr)
  isOpen.value = false
  triggerRef.value?.focus()
}

const displayValue = computed(() => {
  if (!props.modelValue) return ''
  const d = new Date(props.modelValue + 'T00:00:00')
  if (locale.value === 'zh') {
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
  }
  return d.toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric' })
})
</script>

<template>
  <div class="relative" ref="pickerRef">
    <div class="flex items-center gap-1">
      <button
        ref="triggerRef"
        type="button"
        class="ui-select-trigger flex-1 min-w-0"
        :class="isOpen ? 'ui-select-trigger-open' : ''"
        :aria-label="displayValue || placeholder || t('datePicker.selectDate')"
        :aria-expanded="isOpen"
        aria-haspopup="dialog"
        @click="toggle"
      >
        <span class="truncate" :class="!modelValue ? 'text-[var(--sp-text-muted)]' : ''">
          {{ displayValue || placeholder || t('datePicker.selectDate') }}
        </span>
        <ChevronDown class="w-4 h-4 text-[var(--sp-text-muted)] transition-transform duration-200 shrink-0" :class="isOpen ? 'rotate-180' : ''" />
      </button>
      <!-- 清除按钮独立于触发按钮，避免 button 嵌套的无效 HTML -->
      <button
        v-if="modelValue"
        type="button"
        class="ui-icon-btn !w-8 !h-8 shrink-0 cursor-pointer"
        :aria-label="t('datePicker.clearDate')"
        @click="clear"
      >
        <X class="w-3 h-3" />
      </button>
    </div>

    <Teleport to="body">
      <Transition name="dropdown">
        <div
          v-if="isOpen"
          ref="panelRef"
          :style="panelStyle"
          class="ui-card !bg-[var(--sp-surface-elevated)] !rounded-[var(--sp-radius-md)] shadow-[var(--sp-shadow-md)] p-3 w-[272px]"
          role="dialog"
          :aria-label="monthLabel"
          @keydown.esc.stop="isOpen = false; triggerRef?.focus()"
        >
          <div class="flex items-center justify-between mb-2.5">
            <button type="button" class="ui-icon-btn !w-7 !h-7 cursor-pointer" :aria-label="t('datePicker.prevMonth')" @click="prevMonth">
              <ChevronLeft class="w-4 h-4" />
            </button>
            <span class="text-xs font-medium text-[var(--sp-text)] tracking-wide">{{ monthLabel }}</span>
            <button type="button" class="ui-icon-btn !w-7 !h-7 cursor-pointer" :aria-label="t('datePicker.nextMonth')" @click="nextMonth">
              <ChevronRight class="w-4 h-4" />
            </button>
          </div>

          <div class="grid grid-cols-7 gap-0.5 mb-1">
            <div v-for="wd in weekDays" :key="wd" class="text-center text-[10px] text-[var(--sp-text-muted)] font-medium py-1">{{ wd }}</div>
          </div>

          <div class="grid grid-cols-7 gap-0.5">
            <button
              v-for="(item, idx) in days"
              :id="item.day ? dayCellId(item.date) : undefined"
              :key="idx"
              type="button"
              :disabled="!item.day"
              :tabindex="item.date === gridCursor ? 0 : -1"
              :aria-selected="item.day ? item.isSelected : undefined"
              :aria-current="item.isToday ? 'date' : undefined"
              :aria-label="item.day
                ? t('datePicker.dayLabel', {
                    year: viewYear,
                    month: viewMonth + 1,
                    day: item.day,
                  })
                : undefined"
              class="h-8 w-8 mx-auto flex items-center justify-center text-xs rounded-[var(--sp-radius-sm)] transition-colors cursor-pointer"
              :class="[
                !item.day ? 'invisible' : '',
                item.isSelected ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)] font-medium shadow-xs' : '',
                item.isToday && !item.isSelected ? 'border border-[var(--sp-accent)] text-[var(--sp-accent-text)] bg-[var(--sp-accent-soft)] font-medium' : '',
                !item.isSelected && !item.isToday && item.day ? 'text-[var(--sp-text-secondary)] hover:bg-[var(--sp-surface-muted)] hover:text-[var(--sp-text)]' : '',
              ]"
              @click="selectDate(item.date)"
              @keydown="onDayKeydown"
            >
              {{ item.day || '' }}
            </button>
          </div>

          <div class="mt-2.5 pt-2 border-t border-[var(--sp-border-subtle)] flex justify-end">
            <button
              type="button"
              class="text-[11px] text-[var(--sp-accent-text)] hover:underline cursor-pointer font-medium"
              @click="goToday"
            >
              {{ t('datePicker.today') }}
            </button>
          </div>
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
