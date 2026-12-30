<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, watch, nextTick } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { getAuthToken } from '../lib/api/core'
import {
  LayoutDashboard,
  Users,
  Zap,
  Puzzle,
  Terminal,
  Settings,
  UserCircle,
  Globe,
  Moon,
  Sun,
  Menu,
  X,
  Search,
  ArrowUpCircle,
  PanelLeftClose,
  PanelLeftOpen,
} from '@lucide/vue'
import Github from '../components/icons/GithubIcon.vue'
import SignPulseMark from '../components/icons/SignPulseMark.vue'
import LiquidGlassSurface from '../components/motion/LiquidGlassSurface.vue'
import MotionSplitText from '../components/motion/MotionSplitText.vue'
import { hasOpenModal } from '../components/Modal.vue'
import CommandPalette from '../components/CommandPalette.vue'
import { useTheme } from '../composables/useTheme'
import { useI18n } from '../composables/useI18n'
import { useSlidingIndicator } from '../composables/useSlidingIndicator'
import {
  useSettingsVersionCheck,
  normalizeVersionTag,
} from '../composables/useSettingsVersionCheck'
import { useAccountsStore } from '../stores/accounts'
import { useActiveRunsStore } from '../stores/activeRuns'
import { lockBodyScroll, unlockBodyScroll } from '../lib/body-scroll-lock'
import { storageGet, storageSet } from '../lib/safe-storage'
import UserProfileModal from '../components/settings/UserProfileModal.vue'
import { devLog } from '../lib/devLog'
import { createViewPrefetcher } from '../lib/view-prefetch'
import { prefetchPasskeyStatus } from '../lib/passkey-status'

const route = useRoute()
const router = useRouter()
const { isDark, toggleTheme } = useTheme()
const { locale, toggleLanguage, t } = useI18n()
const accountsStore = useAccountsStore()
const activeRunsStore = useActiveRunsStore()
const isMobileMenuOpen = ref(false)
const isSidebarCollapsed = ref(storageGet('sidebar-collapsed') === '1')
const showProfileModal = ref(false)
const commandPaletteRef = ref<InstanceType<typeof CommandPalette> | null>(null)
const navListRef = ref<HTMLElement | null>(null)

const toggleSidebarCollapse = () => {
  isSidebarCollapsed.value = !isSidebarCollapsed.value
  storageSet('sidebar-collapsed', isSidebarCollapsed.value ? '1' : '0')
}
const {
  appVersion,
  latestVersion,
  latestUrl,
  hasVisibleUpdate,
  checkLatestVersionSilently,
  dismissVersion,
} = useSettingsVersionCheck()
const sidebarVersion = computed(() =>
  appVersion.value?.version ? `v${normalizeVersionTag(appVersion.value.version)}` : '',
)
const openUpdateRelease = () => {
  if (latestUrl.value) {
    window.open(latestUrl.value, '_blank', 'noopener,noreferrer')
    return
  }
  goSettingsAbout()
}
const isApplePlatform = typeof navigator !== 'undefined' && /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent)
const commandShortcutLabel = isApplePlatform ? '⌘K' : 'Ctrl+K'

const unhealthyAccountsCount = computed(() =>
  accountsStore.accounts.filter((a) => a.status === 'invalid' || Boolean(a.needs_relogin)).length,
)
const activeRunsCount = computed(() => activeRunsStore.runs.length)
const menuButtonRef = ref<HTMLButtonElement | null>(null)
const drawerCloseButtonRef = ref<HTMLButtonElement | null>(null)

// lg 断点（1023px）以下视为移动端：侧栏是抽屉，关闭时应同步对读屏隐藏
const mobileQuery = window.matchMedia('(max-width: 1023px)')
const isMobileView = ref(mobileQuery.matches)
const onViewportChange = () => {
  isMobileView.value = mobileQuery.matches
}
const sidebarHidden = computed(() => isMobileView.value && !isMobileMenuOpen.value)

const goSettingsAbout = () => {
  isMobileMenuOpen.value = false
  router.push({ name: 'settings', query: { section: 'about' } })
}

const onKeydown = (e: KeyboardEvent) => {
  if (e.key === 'Escape' && !e.defaultPrevented && isMobileMenuOpen.value && !hasOpenModal()) {
    isMobileMenuOpen.value = false
  }
}

let menuScrollLocked = false
watch(isMobileMenuOpen, async (open, prev) => {
  if (open) {
    if (!menuScrollLocked) {
      lockBodyScroll()
      menuScrollLocked = true
    }
    // 打开抽屉后把焦点移入（关闭按钮），避免焦点停留在被 inert 隐藏的页面主体
    await nextTick()
    drawerCloseButtonRef.value?.focus()
  } else if (menuScrollLocked) {
    unlockBodyScroll()
    menuScrollLocked = false
  }
  // 抽屉关闭时把焦点归还给汉堡按钮，保证键盘用户的 Tab 起点可预期
  if (!open && prev) {
    await nextTick()
    menuButtonRef.value?.focus()
  }
})

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  mobileQuery.addEventListener('change', onViewportChange)
  void checkLatestVersionSilently()
  void prefetchPasskeyStatus()
  if (getAuthToken()) {
    void accountsStore.ensureAccounts().catch(() => { /* 非关键角标预热，失败静默忽略 */ })
  }
  scheduleViewWarmup()
})
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  mobileQuery.removeEventListener('change', onViewportChange)
  if (menuScrollLocked) {
    unlockBodyScroll()
    menuScrollLocked = false
  }
})

const viewLoaders: Record<string, () => Promise<unknown>> = {
  dashboard: () => import('../views/Dashboard.vue'),
  accounts: () => import('../views/Accounts.vue'),
  tasks: () => import('../views/Tasks.vue'),
  plugins: () => import('../views/Plugins.vue'),
  logs: () => import('../views/Logs.vue'),
  settings: () => import('../views/Settings.vue'),
}

const { prefetch: prefetchLoadedView, warmup: warmupAllViews } = createViewPrefetcher(viewLoaders, {
  warn: (name, error) => devLog.warn('页面预加载失败', { name, error }),
})

const prefetchView = (name: string) => {
  if (route.name === name) return
  prefetchLoadedView(name)
}

// 首屏渲染完成后在空闲期预热全部视图 chunk：
// 触屏与键盘用户不会触发 hover/focus 预载，这里兜底保证首次跳转无需等待 chunk 下载；
// 若用户开启省流量模式或处于 2G 弱网则跳过全量预热，避免后台多余流量开销
let viewWarmupDone = false
const shouldSkipViewWarmup = (): boolean => {
  const nav = typeof navigator !== 'undefined'
    ? (navigator as Navigator & { connection?: { saveData?: boolean; effectiveType?: string } })
    : null
  const conn = nav?.connection
  if (!conn) return false
  return Boolean(conn.saveData || conn.effectiveType === '2g' || conn.effectiveType === 'slow-2g')
}
const scheduleViewWarmup = () => {
  if (viewWarmupDone || shouldSkipViewWarmup()) return
  viewWarmupDone = true
  if (typeof window.requestIdleCallback === 'function') {
    window.requestIdleCallback(() => warmupAllViews(), { timeout: 3000 })
  } else {
    window.setTimeout(warmupAllViews, 1500)
  }
}

const navigation = [
  { id: 'dashboard', name: 'dashboard', group: 'ops', code: '01', icon: LayoutDashboard, labelKey: 'nav.dashboard' },
  { id: 'accounts', name: 'accounts', group: 'ops', code: '02', icon: Users, labelKey: 'nav.accounts' },
  { id: 'tasks', name: 'tasks', group: 'ops', code: '03', icon: Zap, labelKey: 'nav.tasks' },
  { id: 'plugins', name: 'plugins', group: 'runtime', code: '04', icon: Puzzle, labelKey: 'nav.plugins' },
  { id: 'logs', name: 'logs', group: 'runtime', code: '05', icon: Terminal, labelKey: 'nav.logs' },
  { id: 'settings', name: 'settings', group: 'system', code: '06', icon: Settings, labelKey: 'nav.settings' },
]

const navGroups = [
  { key: 'ops', labelKey: 'nav.groups.dispatch', items: navigation.filter(n => n.group === 'ops') },
  { key: 'runtime', labelKey: 'nav.groups.telemetry', items: navigation.filter(n => n.group === 'runtime') },
  { key: 'system', labelKey: 'nav.groups.system', items: navigation.filter(n => n.group === 'system') },
]

const currentNav = computed(() => navigation.find(n => n.name === route.name))
const isRailCompact = computed(() => isSidebarCollapsed.value && !isMobileView.value)
const { setIndicatorRef: setNavIndicatorRef, indicatorStyle: navIndicatorStyle } = useSlidingIndicator(
  navListRef,
  () => [route.name, isRailCompact.value, locale.value],
  'vertical',
)
const currentTitle = computed(() => {
  if (!currentNav.value) return 'TG-SignPulse'
  return t(currentNav.value.labelKey)
})

// 浏览器标签页标题跟随当前页面，便于多标签切换时识别
watch(
  currentTitle,
  (title) => {
    document.title = title && title !== 'TG-SignPulse' ? `${title} - TG-SignPulse` : 'TG-SignPulse'
  },
  { immediate: true },
)

const openGithub = () => {
  window.open('https://github.com/Silentely/TG-SignPulse', '_blank', 'noopener,noreferrer')
}

const handleNavClick = () => {
  isMobileMenuOpen.value = false
}
</script>

<template>
  <div class="flex min-h-screen w-full overflow-x-clip bg-[var(--sp-bg)] text-[var(--sp-text)] font-sans antialiased">
    <!-- 移动端遮罩：点击关闭侧栏 -->
    <div
      v-if="isMobileMenuOpen"
      class="fixed inset-0 bg-black/45 dark:bg-black/65 backdrop-blur-xs z-40 lg:hidden"
      aria-hidden="true"
      @click="isMobileMenuOpen = false"
    />

    <aside
      class="ui-sidebar fixed inset-y-0 left-0 z-50 flex flex-col transition-[transform,width] duration-[280ms] ease-[var(--sp-ease-layout)] motion-reduce:transition-none"
      :class="[
        isMobileMenuOpen ? 'translate-x-0' : '-translate-x-full lg:translate-x-0',
        isRailCompact ? 'w-60 lg:w-[68px]' : 'w-60',
      ]"
      :aria-hidden="sidebarHidden ? 'true' : undefined"
      :inert="sidebarHidden || undefined"
    >
      <div
        class="flex items-center h-[52px] border-b border-[var(--sp-border)] shrink-0"
        :class="isRailCompact ? 'px-3 lg:justify-center lg:px-0' : 'px-3.5 gap-2.5'"
      >
        <SignPulseMark size="sm" />
        <div v-show="!isRailCompact" class="min-w-0 flex-1 overflow-hidden">
          <div class="font-mono font-semibold tracking-wide text-[var(--sp-text)] text-[12.5px] leading-none">TG-SignPulse</div>
          <div v-if="sidebarVersion" class="text-[10px] text-[var(--sp-text-muted)] mt-1 tracking-wide truncate">
            <button
              type="button"
              class="inline-flex items-center px-1.5 py-0.5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-surface-muted)] text-[var(--sp-text-muted)] font-mono hover:text-[var(--sp-accent-text)] transition-colors cursor-pointer"
              :title="t('settings.aboutTitle')"
              @click="goSettingsAbout"
            >{{ sidebarVersion }}</button>
          </div>
        </div>
        <!-- 仅移动端抽屉显示关闭；提高可点区域与层级 -->
        <button
          ref="drawerCloseButtonRef"
          type="button"
          class="ui-icon-btn lg:!hidden shrink-0 relative z-[60] cursor-pointer"
          :aria-label="t('common.close')"
          @click.stop="isMobileMenuOpen = false"
        >
          <X class="w-4 h-4" stroke-width="2" />
        </button>
      </div>

      <nav
        ref="navListRef"
        class="relative flex-1 py-3 flex flex-col gap-4 overflow-y-auto custom-scrollbar"
        :class="isRailCompact ? 'px-2' : 'px-2.5'"
        :aria-label="t('nav.mainNav')"
      >
        <span
          v-show="!isRailCompact"
          :ref="setNavIndicatorRef"
          aria-hidden="true"
          class="ui-nav-slide-indicator pointer-events-none hidden lg:block absolute left-2.5 right-2.5 top-0 rounded-[var(--sp-radius)]"
          :style="navIndicatorStyle"
        />
        <div v-for="group in navGroups" :key="group.key" class="relative z-[1] flex flex-col gap-0.5">
          <div v-show="!isRailCompact" class="sp-rail-group-label mb-1">{{ t(group.labelKey) }}</div>
          <router-link
            v-for="nav in group.items"
            :key="nav.id"
            :to="{ name: nav.name }"
            class="relative flex items-center h-9 transition-colors whitespace-nowrap rounded-[var(--sp-radius)] border border-transparent focus:outline-none focus-visible:ring-2 focus-visible:ring-[var(--sp-border-focus)]"
            :class="[
              isRailCompact ? 'lg:justify-center lg:px-0 px-2.5' : 'px-2.5',
              route.name === nav.name
                ? (isRailCompact || isMobileView ? 'ui-nav-active font-medium' : 'ui-nav-active-text font-medium')
                : 'text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)] hover:bg-[var(--sp-surface-muted)]',
            ]"
            :title="isRailCompact ? t(nav.labelKey) : undefined"
            :aria-label="isRailCompact ? t(nav.labelKey) : undefined"
            :data-slide-active="route.name === nav.name ? 'true' : undefined"
            :aria-current="route.name === nav.name ? 'page' : undefined"
            @click="handleNavClick"
            @mouseenter="prefetchView(nav.name)"
            @focus="prefetchView(nav.name)"
            @pointerdown="prefetchView(nav.name)"
          >
            <component
              :is="nav.icon"
              class="w-4 h-4 shrink-0 transition-opacity"
              :class="route.name === nav.name ? 'opacity-100 text-[var(--sp-accent-text)]' : 'opacity-75'"
              stroke-width="1.75"
            />
            <span v-show="!isRailCompact" class="ml-2.5 text-[13px] tracking-[0.005em] flex-1 truncate">{{ t(nav.labelKey) }}</span>
            <span
              v-if="nav.name === 'accounts' && unhealthyAccountsCount > 0"
              :class="isRailCompact
                ? 'absolute top-1 right-1 w-2 h-2 rounded-full bg-[var(--sp-danger)] ring-2 ring-[var(--sp-shell)]'
                : 'ml-auto px-1.5 py-0.5 rounded-full text-[10px] font-mono font-semibold bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)] border border-[var(--sp-danger)]/30 leading-none'"
            >
              <template v-if="!isRailCompact">{{ unhealthyAccountsCount }}</template>
            </span>
            <span
              v-else-if="nav.name === 'tasks' && activeRunsCount > 0"
              :class="isRailCompact
                ? 'absolute top-1.5 right-1.5'
                : 'ml-auto inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[10px] font-mono font-semibold bg-[var(--sp-accent-soft)] text-[var(--sp-accent-text)] border border-[var(--sp-accent)]/30 leading-none'"
            >
              <span class="ui-pulse-dot !w-1.5 !h-1.5" aria-hidden="true" />
              <template v-if="!isRailCompact">{{ activeRunsCount }}</template>
            </span>
          </router-link>
        </div>
      </nav>

      <div class="border-t border-[var(--sp-border)] p-2.5 shrink-0 flex flex-col gap-1">
        <button
          type="button"
          data-testid="user-profile-btn"
          class="flex items-center w-full h-9 transition-colors whitespace-nowrap rounded-[var(--sp-radius)] text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)] hover:bg-[var(--sp-surface-muted)] cursor-pointer"
          :class="isRailCompact ? 'lg:justify-center lg:px-0 px-2.5' : 'px-2.5'"
          :title="isRailCompact ? t('nav.profile') : undefined"
          @click="showProfileModal = true; isMobileMenuOpen = false"
        >
          <UserCircle class="w-4 h-4 shrink-0 opacity-75" stroke-width="1.75" />
          <span v-show="!isRailCompact" class="ml-2.5 text-[13px] tracking-[0.005em] font-medium">{{ t('nav.profile') }}</span>
        </button>
        <button
          type="button"
          data-testid="sidebar-collapse-btn"
          class="hidden lg:flex items-center w-full h-8 transition-colors whitespace-nowrap rounded-[var(--sp-radius)] text-[var(--sp-text-muted)] hover:text-[var(--sp-text)] hover:bg-[var(--sp-surface-muted)] cursor-pointer"
          :class="isRailCompact ? 'justify-center px-0' : 'px-2.5'"
          :title="isRailCompact ? t('nav.expandSidebar') : t('nav.collapseSidebar')"
          :aria-label="isRailCompact ? t('nav.expandSidebar') : t('nav.collapseSidebar')"
          :aria-expanded="!isRailCompact"
          @click="toggleSidebarCollapse"
        >
          <PanelLeftOpen v-if="isRailCompact" class="w-4 h-4 shrink-0" stroke-width="1.75" />
          <PanelLeftClose v-else class="w-4 h-4 shrink-0" stroke-width="1.75" />
          <span v-show="!isRailCompact" class="ml-2.5 text-xs">{{ t('nav.collapseSidebar') }}</span>
        </button>
      </div>
    </aside>

    <main
      class="flex-1 w-full pl-0 flex flex-col min-h-screen transition-[padding] duration-[280ms] ease-[var(--sp-ease-layout)] motion-reduce:transition-none max-w-[100vw]"
      :class="isRailCompact ? 'lg:pl-[68px]' : 'lg:pl-60'"
      :inert="isMobileMenuOpen || undefined"
    >
      <header class="ui-header-glass sticky top-0 z-30 h-[52px] flex items-center justify-between px-4 sm:px-6 lg:px-8 shrink-0">
        <div class="flex items-center gap-3 min-w-0">
          <button
            ref="menuButtonRef"
            type="button"
            class="ui-icon-btn lg:!hidden cursor-pointer"
            :aria-label="t('nav.openMenu')"
            :aria-expanded="isMobileMenuOpen"
            @click="isMobileMenuOpen = true"
          >
            <Menu class="w-5 h-5" />
          </button>
          <MotionSplitText
            :key="currentTitle"
            :text="currentTitle"
            as="h1"
            :stagger-ms="12"
            :max-total-delay-ms="160"
            :blur="false"
            class="text-sm sm:text-[15px] font-semibold text-[var(--sp-text)] tracking-tight truncate"
          />
        </div>
        <div class="flex items-center gap-2">
          <LiquidGlassSurface
            v-if="hasVisibleUpdate"
            data-testid="topbar-update-pill"
            intensity="subtle"
            :bevel-scale="10"
            radius-class="rounded-full"
            class="hidden md:inline-flex items-center gap-1.5 h-8 pl-2.5 pr-1.5 !border-[var(--sp-accent)]/35 text-[var(--sp-accent-text)] text-xs"
          >
            <button
              type="button"
              class="inline-flex items-center gap-1 font-medium hover:underline cursor-pointer"
              :title="t('settings.updateAvailableHint')"
              @click="openUpdateRelease"
            >
              <ArrowUpCircle class="w-3.5 h-3.5 shrink-0" />
              <span class="font-mono">v{{ normalizeVersionTag(latestVersion) }}</span>
            </button>
            <button
              type="button"
              class="px-1 py-0.5 rounded text-[10px] opacity-80 hover:opacity-100 hover:bg-[var(--sp-accent)]/15 cursor-pointer"
              :title="t('settings.dismissUpdateForever')"
              @click="dismissVersion(latestVersion, 'forever')"
            >
              {{ t('settings.dismissUpdateForeverShort') }}
            </button>
            <button
              type="button"
              class="p-0.5 rounded-full opacity-75 hover:opacity-100 hover:bg-[var(--sp-accent)]/15 cursor-pointer"
              :title="t('settings.dismissUpdateSession')"
              :aria-label="t('settings.dismissUpdateSession')"
              @click="dismissVersion(latestVersion, 'session')"
            >
              <X class="w-3 h-3" />
            </button>
          </LiquidGlassSurface>
          <button
            type="button"
            class="hidden sm:inline-flex items-center gap-1.5 h-8 px-2.5 rounded-[var(--sp-radius-md)] border border-[var(--sp-border-subtle)] bg-[var(--sp-surface)]/80 hover:border-[var(--sp-border-strong)] text-xs text-[var(--sp-text-muted)] hover:text-[var(--sp-text)] transition-colors cursor-pointer"
            :title="t('commandPalette.title')"
            :aria-label="t('commandPalette.title')"
            @click="commandPaletteRef?.open()"
          >
            <Search class="w-3.5 h-3.5 shrink-0" />
            <kbd class="px-1.5 py-0.5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] text-[10px] font-mono leading-none">{{ commandShortcutLabel }}</kbd>
          </button>
          <LiquidGlassSurface
            intensity="subtle"
            :bevel-scale="10"
            radius-class="rounded-[var(--sp-radius-md)]"
            class="flex items-center gap-0.5 p-0.5"
          >
            <button
              type="button"
              class="ui-icon-btn sm:!hidden cursor-pointer"
              :title="t('commandPalette.title')"
              :aria-label="t('commandPalette.title')"
              @click="commandPaletteRef?.open()"
            >
              <Search class="w-4 h-4" />
            </button>
            <button
              type="button"
              class="ui-icon-btn cursor-pointer"
              :title="t('common.github')"
              :aria-label="t('common.github')"
              @click="openGithub"
            >
              <Github class="w-4 h-4" />
            </button>
            <button
              type="button"
              class="ui-icon-btn cursor-pointer"
              :title="locale === 'zh' ? t('language.switchToEn') : t('language.switchToZh')"
              :aria-label="t('common.changeLanguage')"
              @click="toggleLanguage"
            >
              <Globe class="w-4 h-4" />
            </button>
            <button
              type="button"
              class="ui-icon-btn cursor-pointer"
              :title="isDark ? t('common.lightMode') : t('common.darkMode')"
              :aria-label="isDark ? t('common.lightMode') : t('common.darkMode')"
              @click="toggleTheme($event)"
            >
              <Moon v-if="!isDark" class="w-4 h-4" />
              <Sun v-else class="w-4 h-4" />
            </button>
          </LiquidGlassSurface>
        </div>
      </header>

      <!-- 避免 overflow-x-hidden 破坏子元素 sticky；用 clip 裁剪即可 -->
      <div class="flex-1 px-4 sm:px-6 lg:px-8 py-6 pb-14 overflow-x-clip">
        <router-view v-slot="{ Component }">
          <transition name="fade" mode="out-in">
            <component :is="Component" />
          </transition>
        </router-view>
      </div>

      <UserProfileModal :isOpen="showProfileModal" @close="showProfileModal = false" />
      <CommandPalette ref="commandPaletteRef" @open-profile="showProfileModal = true" />
    </main>
  </div>
</template>

<style>
::view-transition-old(root),
::view-transition-new(root) {
  animation: none;
  mix-blend-mode: normal;
}
.ui-nav-slide-indicator {
  background: var(--sp-surface);
  border: 1px solid color-mix(in srgb, var(--sp-accent) 26%, var(--sp-border));
  box-shadow: var(--sp-shadow-sm);
}
.dark .ui-nav-slide-indicator {
  background: var(--sp-accent-soft);
  border-color: color-mix(in srgb, var(--sp-accent-text) 28%, transparent);
}
.ui-nav-slide-indicator::before {
  content: "";
  position: absolute;
  left: -1px;
  top: 0.4rem;
  bottom: 0.4rem;
  width: 3px;
  border-radius: 0 999px 999px 0;
  background: var(--sp-accent);
}
.dark .ui-nav-slide-indicator::before {
  background: var(--sp-accent-text);
}
.ui-nav-active-text {
  color: var(--sp-accent-text);
}
.dark .ui-nav-active-text {
  color: #EDF4F5;
}
</style>
<style scoped>
.fade-enter-active {
  transition: opacity var(--sp-dur-fast) var(--sp-ease-out), transform 180ms var(--sp-ease-out);
  will-change: opacity, transform;
}
.fade-leave-active {
  transition: opacity 90ms var(--sp-ease-in), transform 90ms var(--sp-ease-in);
}
.fade-enter-from {
  opacity: 0;
  transform: translateY(4px);
}
.fade-leave-to {
  opacity: 0;
  transform: translateY(-2px);
}
@media (prefers-reduced-motion: reduce) {
  .fade-enter-active,
  .fade-leave-active {
    transition: none;
    will-change: auto;
  }
  .fade-enter-from,
  .fade-leave-to {
    transform: none;
  }
}
</style>
