<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  LayoutDashboard,
  Users,
  Zap,
  Puzzle,
  Terminal,
  Settings,
  Plus,
  Moon,
  Sun,
  Globe,
  UserCircle,
  Search,
  CornerDownLeft,
  SlidersHorizontal,
} from '@lucide/vue'
import type { Component } from 'vue'
import Modal from './Modal.vue'
import { useI18n } from '../composables/useI18n'
import { useTheme } from '../composables/useTheme'
import { useAccountsStore } from '../stores/accounts'
import { listSignTasks, type SignTask } from '../lib/api'
import { getAuthToken } from '../lib/api/core'
import { queryClient } from '../lib/query-client'
import { queryKeys } from '../lib/query-keys'

interface PaletteItem {
  id: string
  group: string
  label: string
  subtitle?: string
  keywords?: string
  icon: Component
  run: () => void
}

const emit = defineEmits<{
  (e: 'open-profile'): void
}>()

const router = useRouter()
const { t, toggleLanguage } = useI18n()
const { isDark, toggleTheme } = useTheme()
const accountsStore = useAccountsStore()

const isOpen = ref(false)
const query = ref('')
const activeIndex = ref(0)
const listRef = ref<HTMLElement | null>(null)
const tasks = ref<SignTask[]>([])

const isApplePlatform = typeof navigator !== 'undefined' && /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent)
const shortcutHint = isApplePlatform ? '⌘K' : 'Ctrl+K'

const ensureTasksLoaded = async () => {
  const token = getAuthToken()
  if (!token) {
    tasks.value = []
    return
  }
  try {
    const res = await queryClient.fetchQuery({
      queryKey: [...queryKeys.tasks.list(), ''],
      queryFn: () => listSignTasks(token),
    })
    if (Array.isArray(res)) {
      tasks.value = res
    }
  } catch {
    // 非关键快捷索引，失败静默降级
  }
}

const open = () => {
  query.value = ''
  activeIndex.value = 0
  isOpen.value = true
  void ensureTasksLoaded()
}

const close = () => {
  isOpen.value = false
}

const toggle = () => {
  if (isOpen.value) {
    close()
  } else {
    // 存在阻塞性确认框时不强行叠开命令面板
    if (document.querySelector('[role="alertdialog"]')) return
    open()
  }
}

const allItems = computed<PaletteItem[]>(() => {
  const navGroup = t('commandPalette.groupNav')
  const actionGroup = t('commandPalette.groupActions')
  const settingsGroup = t('commandPalette.groupSettings')
  const accountsGroup = t('commandPalette.groupAccounts')
  const tasksGroup = t('commandPalette.groupTasks')

  const items: PaletteItem[] = [
    {
      id: 'nav-dashboard',
      group: navGroup,
      label: t('nav.dashboard'),
      keywords: 'dashboard home overview 仪表盘 首页 概览',
      icon: LayoutDashboard,
      run: () => void router.push({ name: 'dashboard' }),
    },
    {
      id: 'nav-accounts',
      group: navGroup,
      label: t('nav.accounts'),
      keywords: 'accounts telegram session 账号',
      icon: Users,
      run: () => void router.push({ name: 'accounts' }),
    },
    {
      id: 'nav-tasks',
      group: navGroup,
      label: t('nav.tasks'),
      keywords: 'tasks sign schedule checkin 任务 签到 监听',
      icon: Zap,
      run: () => void router.push({ name: 'tasks' }),
    },
    {
      id: 'nav-plugins',
      group: navGroup,
      label: t('nav.plugins'),
      keywords: 'plugins extensions market 插件 扩展 市场',
      icon: Puzzle,
      run: () => void router.push({ name: 'plugins' }),
    },
    {
      id: 'nav-logs',
      group: navGroup,
      label: t('nav.logs'),
      keywords: 'logs history audit 日志 审计',
      icon: Terminal,
      run: () => void router.push({ name: 'logs' }),
    },
    {
      id: 'nav-settings',
      group: navGroup,
      label: t('nav.settings'),
      keywords: 'settings config preferences 设置 配置',
      icon: Settings,
      run: () => void router.push({ name: 'settings' }),
    },
    {
      id: 'action-add-account',
      group: actionGroup,
      label: t('commandPalette.actionAddAccount'),
      keywords: 'add account login qr code 添加账号 登录',
      icon: Plus,
      run: () => void router.push({ name: 'accounts', query: { action: 'add' } }),
    },
    {
      id: 'action-new-task',
      group: actionGroup,
      label: t('commandPalette.actionNewTask'),
      keywords: 'new task create sign 新建任务 创建',
      icon: Plus,
      run: () => void router.push({ name: 'tasks', query: { action: 'new' } }),
    },
    {
      id: 'action-profile',
      group: actionGroup,
      label: t('commandPalette.actionOpenProfile'),
      keywords: 'profile password totp 2fa 个人中心 密码 两步验证',
      icon: UserCircle,
      run: () => emit('open-profile'),
    },
    {
      id: 'action-theme',
      group: actionGroup,
      label: t('commandPalette.actionToggleTheme'),
      keywords: 'theme dark light 主题 深色 浅色',
      icon: isDark.value ? Sun : Moon,
      run: () => toggleTheme(),
    },
    {
      id: 'action-lang',
      group: actionGroup,
      label: t('commandPalette.actionToggleLang'),
      keywords: 'language locale zh en 语言 中文 英文',
      icon: Globe,
      run: () => toggleLanguage(),
    },
    {
      id: 'setting-general',
      group: settingsGroup,
      label: t('commandPalette.settingGeneral'),
      keywords: 'proxy timezone keepalive 代理 时区 保活',
      icon: SlidersHorizontal,
      run: () => void router.push({ name: 'settings', query: { section: 'general' } }),
    },
    {
      id: 'setting-ai',
      group: settingsGroup,
      label: t('commandPalette.settingAi'),
      keywords: 'ai openai cloudflare vision runtime timeout 模型 视觉',
      icon: SlidersHorizontal,
      run: () => void router.push({ name: 'settings', query: { section: 'ai' } }),
    },
    {
      id: 'setting-jev',
      group: settingsGroup,
      label: t('commandPalette.settingJev'),
      keywords: 'jev semantic breaker policy 语义 熔断',
      icon: SlidersHorizontal,
      run: () => void router.push({ name: 'settings', query: { section: 'jev' } }),
    },
    {
      id: 'setting-notify',
      group: settingsGroup,
      label: t('commandPalette.settingNotify'),
      keywords: 'bot notify telegram quiet chatops 通知 免打扰',
      icon: SlidersHorizontal,
      run: () => void router.push({ name: 'settings', query: { section: 'notify' } }),
    },
    {
      id: 'setting-data',
      group: settingsGroup,
      label: t('commandPalette.settingData'),
      keywords: 'backup webdav export import dict 备份 字典',
      icon: SlidersHorizontal,
      run: () => void router.push({ name: 'settings', query: { section: 'data' } }),
    },
    {
      id: 'setting-runtime',
      group: settingsGroup,
      label: t('commandPalette.settingRuntime'),
      keywords: 'diagnostics about version memory 诊断 关于 版本',
      icon: SlidersHorizontal,
      run: () => void router.push({ name: 'settings', query: { section: 'about' } }),
    },
  ]

  const accountItems: PaletteItem[] = accountsStore.accounts.map((acc) => ({
    id: `account-${acc.name}`,
    group: accountsGroup,
    label: acc.name,
    subtitle: acc.remark || undefined,
    keywords: `${acc.name} ${acc.remark || ''} account 账号`,
    icon: Users,
    run: () => void router.push({ name: 'accounts', query: { account: acc.name } }),
  }))

  const taskItems: PaletteItem[] = tasks.value.map((task) => {
    const tagText = Array.isArray(task.tags) ? task.tags.join(' ') : ''
    return {
      id: `task-${task.name}`,
      group: tasksGroup,
      label: task.name,
      subtitle: task.account_name || (task.account_names?.length ? task.account_names.join(' · ') : undefined),
      keywords: `${task.name} ${tagText} task sign 任务 签到`,
      icon: Zap,
      run: () => void router.push({ name: 'tasks', query: { task: task.name } }),
    }
  })

  return [...items, ...accountItems, ...taskItems]
})

const MAX_DYNAMIC_GROUP_ITEMS = 12

const filteredItems = computed(() => {
  const q = query.value.trim().toLowerCase()
  const accountsGroup = t('commandPalette.groupAccounts')
  const tasksGroup = t('commandPalette.groupTasks')
  const dynamicCounts = new Map<string, number>()

  return allItems.value.filter((item) => {
    if (q) {
      const haystack = `${item.label} ${item.subtitle || ''} ${item.group} ${item.keywords || ''}`.toLowerCase()
      if (!haystack.includes(q)) return false
    }
    if (item.group === accountsGroup || item.group === tasksGroup) {
      const count = dynamicCounts.get(item.group) ?? 0
      if (count >= MAX_DYNAMIC_GROUP_ITEMS) return false
      dynamicCounts.set(item.group, count + 1)
    }
    return true
  })
})

const groupedItems = computed(() => {
  const groups: Array<{ group: string; items: Array<PaletteItem & { flatIndex: number }> }> = []
  const byGroup = new Map<string, Array<PaletteItem & { flatIndex: number }>>()
  filteredItems.value.forEach((item, idx) => {
    let bucket = byGroup.get(item.group)
    if (!bucket) {
      bucket = []
      byGroup.set(item.group, bucket)
      groups.push({ group: item.group, items: bucket })
    }
    bucket.push({ ...item, flatIndex: idx })
  })
  return groups
})

watch(query, () => {
  activeIndex.value = 0
})

watch(filteredItems, (list) => {
  if (activeIndex.value >= list.length) {
    activeIndex.value = Math.max(0, list.length - 1)
  }
})

const executeItem = (item?: PaletteItem) => {
  if (!item) return
  close()
  item.run()
}

const onInputKeydown = (e: KeyboardEvent) => {
  const list = filteredItems.value
  if (!list.length) return
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    activeIndex.value = (activeIndex.value + 1) % list.length
    scrollActiveIntoView()
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    activeIndex.value = (activeIndex.value - 1 + list.length) % list.length
    scrollActiveIntoView()
  } else if (e.key === 'Enter') {
    e.preventDefault()
    executeItem(list[activeIndex.value])
  }
}

const scrollActiveIntoView = () => {
  const el = listRef.value?.querySelector<HTMLElement>('[data-palette-active="true"]')
  el?.scrollIntoView?.({ block: 'nearest' })
}

const onGlobalKeydown = (e: KeyboardEvent) => {
  if ((e.metaKey || e.ctrlKey) && !e.altKey && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    toggle()
  }
}

onMounted(() => {
  window.addEventListener('keydown', onGlobalKeydown)
})

onUnmounted(() => {
  window.removeEventListener('keydown', onGlobalKeydown)
})

defineExpose({ open, close, toggle })
</script>

<template>
  <Modal
    :isOpen="isOpen"
    :title="t('commandPalette.title')"
    size="lg"
    body-class="p-0 flex flex-col overflow-hidden"
    @close="close"
  >
    <div class="flex items-center gap-2.5 px-4 py-3 border-b border-[var(--sp-border-subtle)] bg-[var(--sp-surface-elevated)] shrink-0">
      <Search class="w-4 h-4 text-[var(--sp-text-muted)] shrink-0" />
      <input
        v-model="query"
        type="search"
        class="w-full bg-transparent text-sm text-[var(--sp-text)] placeholder:text-[var(--sp-text-muted)] focus:outline-none"
        :placeholder="t('commandPalette.placeholder')"
        :aria-label="t('commandPalette.placeholder')"
        @keydown="onInputKeydown"
      >
    </div>

    <div
      ref="listRef"
      class="flex-1 min-h-0 max-h-[56vh] overflow-y-auto custom-scrollbar p-2 space-y-3"
      role="listbox"
      :aria-label="t('commandPalette.title')"
    >
      <div v-if="!filteredItems.length" class="py-10 text-center text-xs text-[var(--sp-text-muted)]">
        {{ t('commandPalette.empty') }}
      </div>

      <div v-for="section in groupedItems" :key="section.group" class="space-y-0.5">
        <div class="px-2.5 py-1 text-[10px] font-mono font-semibold uppercase tracking-wider text-[var(--sp-text-muted)]">
          {{ section.group }}
        </div>
        <button
          v-for="item in section.items"
          :key="item.id"
          type="button"
          role="option"
          :aria-selected="activeIndex === item.flatIndex"
          :data-palette-active="activeIndex === item.flatIndex ? 'true' : undefined"
          class="w-full flex items-center justify-between gap-2.5 px-2.5 py-2 rounded-[var(--sp-radius)] text-left text-xs transition-colors cursor-pointer"
          :class="
            activeIndex === item.flatIndex
              ? 'bg-[var(--sp-accent-soft)] text-[var(--sp-accent-text)] font-medium'
              : 'text-[var(--sp-text-secondary)] hover:bg-[var(--sp-surface-muted)] hover:text-[var(--sp-text)]'
          "
          @mouseenter="activeIndex = item.flatIndex"
          @click="executeItem(item)"
        >
          <span class="flex items-center gap-2.5 min-w-0">
            <component :is="item.icon" class="w-3.5 h-3.5 shrink-0 opacity-85" />
            <span class="truncate">{{ item.label }}</span>
            <span v-if="item.subtitle" class="text-[11px] text-[var(--sp-text-muted)] truncate">
              {{ item.subtitle }}
            </span>
          </span>
          <CornerDownLeft v-if="activeIndex === item.flatIndex" class="w-3 h-3 shrink-0 opacity-75" />
        </button>
      </div>
    </div>

    <template #footer>
      <div class="w-full flex items-center justify-between gap-3 text-[11px] text-[var(--sp-text-muted)] font-mono">
        <div class="flex items-center gap-3 flex-wrap">
          <span>↑↓ {{ t('commandPalette.hintNavigate') }}</span>
          <span>↵ {{ t('commandPalette.hintSelect') }}</span>
          <span>Esc {{ t('commandPalette.hintClose') }}</span>
        </div>
        <span class="hidden sm:inline opacity-75">{{ shortcutHint }}</span>
      </div>
    </template>
  </Modal>
</template>
