<script setup lang="ts">
import { computed, defineAsyncComponent, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import GeneralSettings from '../components/settings/GeneralSettings.vue'
import TelegramApiSettings from '../components/settings/TelegramApiSettings.vue'
import TaskRuntimeSettings from '../components/settings/TaskRuntimeSettings.vue'
import PageRetry from '../components/PageRetry.vue'
import LiquidGlassSurface from '../components/motion/LiquidGlassSurface.vue'
import { useSettingsPage } from '../composables/useSettingsPage'
import { useSlidingIndicator } from '../composables/useSlidingIndicator'

const AiSettings = defineAsyncComponent(() => import('../components/settings/AiSettings.vue').then((m) => m.default))
const JevSettings = defineAsyncComponent(() => import('../components/settings/JevSettings.vue').then((m) => m.default))
const BotNotifySettings = defineAsyncComponent(() => import('../components/settings/BotNotifySettings.vue').then((m) => m.default))
const DataManagementSettings = defineAsyncComponent(() => import('../components/settings/DataManagementSettings.vue').then((m) => m.default))
const DataDictSettings = defineAsyncComponent(() => import('../components/settings/DataDictSettings.vue').then((m) => m.default))
const RuntimeDiagnosticsSettings = defineAsyncComponent(() => import('../components/settings/RuntimeDiagnosticsSettings.vue'))
const AboutSettings = defineAsyncComponent(() => import('../components/settings/AboutSettings.vue').then((m) => m.default))

const {
  t,
  settings,
  timezoneOptions,
  tgConfig,
  tgHasApiHash,
  tgApiHashMasked,
  aiConfig,
  aiPrimarySource,
  aiKeyDecryptFailed,
  replyAiKeyDecryptFailed,
  replyAiSupported,
  loading,
  tgLoading,
  aiLoading,
  replyAiTestLoading,
  aiRuntimeLoading,
  dataLoading,
  backupLoading,
  backupStatus,
  runtimeStatus,
  memoryStats,
  advancedLoading,
  botTestLoading,
  pageLoading,
  loadFailed,
  revealSecrets,
  isDirty,
  dirtyLabels,
  dirtySectionItems,
  discardAllChanges,
  setJevDirty,
  registerJevSave,
  appVersion,
  versionLoading,
  checkLoading,
  versionBanner,
  botLoading,
  keepaliveLoading,
  saveAllLoading,
  webdavTestLoading,
  webdavListLoading,
  remoteWebdavFiles,
  webdavPasswordSet,
  botTokenSet,
  appriseUrlsSet,
  proxySet,
  remoteDownloadName,
  saveSettings,
  runKeepaliveNow,
  saveBotSettings,
  saveAdvancedSettings,
  saveAllSettings,
  testBot,
  saveTgConfig,
  resetTgConfig,
  saveAiConfig,
  saveAiRuntime,
  testAi,
  testReplyAi,
  handleExport,
  handleImportFile,
  handleBackupExport,
  handleDirectDownloadBackup,
  handleArchiveImport,
  handleWebdavTest,
  handleListRemoteBackups,
  handleDownloadRemoteBackup,
  handleCheckUpdate,
  toggleReveal,
  reload: reloadData,
} = useSettingsPage()

// 兼容单测未挂载 vue-router 场景
let route: ReturnType<typeof useRoute> | null = null
let router: ReturnType<typeof useRouter> | null = null
try {
  route = useRoute()
  router = useRouter()
} catch {
  route = null
  router = null
}

type SettingsGroup = 'all' | 'general' | 'ai' | 'notify' | 'data' | 'system'
const activeGroup = ref<SettingsGroup>('all')
const groupTabsNavRef = ref<HTMLElement | null>(null)
const highlightedSection = ref('')
let highlightTimer: ReturnType<typeof setTimeout> | null = null

const groupTabs = computed<Array<{ id: SettingsGroup; label: string }>>(() => [
  { id: 'all', label: t('settings.groupAll') },
  { id: 'general', label: t('settings.groupGeneral') },
  { id: 'ai', label: t('settings.groupAi') },
  { id: 'notify', label: t('settings.groupNotify') },
  { id: 'data', label: t('settings.groupData') },
  { id: 'system', label: t('settings.groupSystem') },
])

const { setIndicatorRef: setGroupIndicatorRef, indicatorStyle: groupIndicatorStyle } = useSlidingIndicator(
  groupTabsNavRef,
  () => [activeGroup.value, groupTabs.value.map((item) => item.label).join('|')],
)

const showGroup = (group: Exclude<SettingsGroup, 'all'>) =>
  activeGroup.value === 'all' || activeGroup.value === group

const showTopGrid = computed(
  () =>
    activeGroup.value === 'all' ||
    activeGroup.value === 'general' ||
    activeGroup.value === 'ai' ||
    activeGroup.value === 'notify' ||
    activeGroup.value === 'data',
)

const scrollToSection = async (sectionKey: string) => {
  const normalized = sectionKey.trim().toLowerCase()
  if (!normalized) return
  if (activeGroup.value !== 'all') {
    activeGroup.value = 'all'
  }
  await nextTick()
  const el = document.getElementById(`settings-section-${normalized}`)
  if (el) {
    el.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
    highlightedSection.value = normalized
    if (highlightTimer) clearTimeout(highlightTimer)
    highlightTimer = setTimeout(() => {
      highlightedSection.value = ''
      highlightTimer = null
    }, 2200)
  }
}

const applySectionQuery = () => {
  const raw = route?.query?.section
  const section = typeof raw === 'string' ? raw.trim() : ''
  if (!section || pageLoading.value) return
  void scrollToSection(section)
  if (router && route) {
    const nextQuery = { ...route.query }
    delete nextQuery.section
    void router.replace({ query: nextQuery })
  }
}

onMounted(() => {
  applySectionQuery()
})

watch(
  () => [route?.query?.section, pageLoading.value] as const,
  () => applySectionQuery(),
)

onUnmounted(() => {
  if (highlightTimer) {
    clearTimeout(highlightTimer)
    highlightTimer = null
  }
})

const jevSettingsRef = ref<{ save?: () => Promise<boolean> } | null>(null)

watch(
  jevSettingsRef,
  (inst) => {
    const saveFn = inst?.save
    registerJevSave?.(typeof saveFn === 'function' ? () => saveFn() : null)
  },
  { immediate: true },
)

const dirtyChips = computed<Array<{ section: string; label: string }>>(() => {
  if (dirtySectionItems?.value?.length) return dirtySectionItems.value
  return (dirtyLabels.value || []).map((label) => ({ section: '', label }))
})
</script>

<template>
  <div class="max-w-7xl mx-auto pb-10">
    <!-- 顶部粘性分组导航栏与未保存横幅（统一容器对齐 52px 顶栏，避免透字缝隙与高度耦合重叠） -->
    <div
      v-if="!pageLoading && !loadFailed"
      class="sticky top-[52px] z-20 -mx-1 px-1 mb-4 space-y-2"
    >
      <div class="py-2 bg-[var(--sp-bg)]/95 backdrop-blur-md border-b border-[var(--sp-border-subtle)]">
        <nav
          ref="groupTabsNavRef"
          class="relative flex items-center gap-1.5 overflow-x-auto custom-scrollbar"
          :aria-label="t('nav.settings')"
        >
          <span
            :ref="setGroupIndicatorRef"
            aria-hidden="true"
            class="sp-tab-indicator pointer-events-none absolute top-0 bottom-0 left-0 rounded-[var(--sp-radius)]"
            :style="groupIndicatorStyle"
          />
          <button
            v-for="tab in groupTabs"
            :key="tab.id"
            type="button"
            class="relative z-[1] px-3 py-1.5 rounded-[var(--sp-radius)] text-xs font-medium whitespace-nowrap transition-colors cursor-pointer border"
            :data-slide-active="activeGroup === tab.id ? 'true' : undefined"
            :aria-pressed="activeGroup === tab.id"
            :class="
              activeGroup === tab.id
                ? 'sp-slide-tab-active border-transparent'
                : 'bg-[var(--sp-surface)] text-[var(--sp-text-secondary)] border-[var(--sp-border)] hover:border-[var(--sp-border-strong)] hover:text-[var(--sp-text)]'
            "
            @click="activeGroup = tab.id"
          >
            {{ tab.label }}
          </button>
        </nav>
      </div>

      <Transition name="sp-banner">
        <LiquidGlassSurface
          v-if="isDirty"
          intensity="medium"
          :bevel-scale="12"
          radius-class="rounded-[var(--sp-radius)]"
          class="sp-dirty-glass-banner flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-xs !border-[var(--sp-warning)]/45 text-[var(--sp-text)]"
          role="status"
        >
          <div class="min-w-0 flex-1">
            <div class="font-medium text-[var(--sp-warning-text)]">{{ t('settings.unsavedBanner') }}</div>
            <div v-if="dirtyChips.length" class="mt-1 flex items-center gap-1.5 flex-wrap">
              <span class="text-[10px] text-[var(--sp-text-secondary)]">{{ t('settings.dirtySections') }}:</span>
              <button
                v-for="chip in dirtyChips"
                :key="`${chip.section}-${chip.label}`"
                type="button"
                class="px-1.5 py-0.5 rounded-[var(--sp-radius-sm)] text-[10px] font-medium bg-[var(--sp-surface)]/80 border border-[var(--sp-warning)]/35 text-[var(--sp-text)] hover:border-[var(--sp-accent)] cursor-pointer"
                :title="chip.section ? t('settings.dirtyJumpHint') : undefined"
                @click="chip.section && scrollToSection(chip.section)"
              >
                {{ chip.label }}
              </button>
            </div>
          </div>
          <div class="flex items-center gap-2 shrink-0">
            <button
              v-if="discardAllChanges"
              type="button"
              class="ui-btn-secondary !px-3 !py-1.5 !text-xs cursor-pointer"
              :disabled="saveAllLoading || loading || botLoading || advancedLoading || tgLoading || aiLoading || aiRuntimeLoading"
              @click="discardAllChanges()"
            >
              {{ t('settings.discardAllChanges') }}
            </button>
            <button
              type="button"
              class="ui-btn-primary !px-3 !py-1.5 !text-xs cursor-pointer"
              :disabled="saveAllLoading || loading || botLoading || advancedLoading || tgLoading || aiLoading || aiRuntimeLoading"
              @click="saveAllSettings"
            >
              {{ saveAllLoading ? t('common.saving') : t('settings.saveAll') }}
            </button>
          </div>
        </LiquidGlassSurface>
      </Transition>
    </div>

    <div v-if="pageLoading" class="grid grid-cols-1 lg:grid-cols-2 gap-6" aria-busy="true">
      <div v-for="i in 4" :key="i" class="ui-card p-6 space-y-4">
        <div class="ui-skeleton h-5 w-32" />
        <div class="ui-skeleton h-3 w-48" />
        <div class="ui-skeleton h-10 w-full" />
        <div class="ui-skeleton h-10 w-full" />
        <div class="ui-skeleton h-10 w-2/3" />
      </div>
    </div>
    <!-- 加载失败：错误态 + 重试，而非渲染默认空表单 -->
    <div v-else-if="loadFailed" class="max-w-xl mx-auto my-12">
      <PageRetry @retry="reloadData" />
    </div>
    <div v-else class="space-y-6">
      <!-- 配置卡片双列平衡布局 -->
      <div
        v-if="showTopGrid"
        class="grid grid-cols-1 gap-6 items-start"
        :class="activeGroup === 'all' ? 'lg:grid-cols-2' : ''"
      >
        <!-- 左列配置卡片：通用设置 + Telegram API + 数据管理 -->
        <div
          v-if="showGroup('general') || showGroup('data')"
          class="flex flex-col gap-6"
        >
          <div
            v-if="showGroup('general')"
            id="settings-section-general"
            class="scroll-mt-32 rounded-[var(--sp-radius-card)] transition-shadow"
            :class="highlightedSection === 'general' ? 'ring-2 ring-[var(--sp-accent)]' : ''"
          >
            <GeneralSettings
              v-model="settings"
              :timezone-options="timezoneOptions"
              :loading="loading"
              :keepalive-loading="keepaliveLoading"
              :proxy-set="proxySet"
              @save="saveSettings"
              @run-keepalive="runKeepaliveNow"
            />
          </div>
          <div
            v-if="showGroup('general')"
            id="settings-section-tg"
            class="scroll-mt-32 rounded-[var(--sp-radius-card)] transition-shadow"
            :class="highlightedSection === 'tg' ? 'ring-2 ring-[var(--sp-accent)]' : ''"
          >
            <TelegramApiSettings
              v-model="tgConfig"
              :reveal="{ tgApiHash: revealSecrets.tgApiHash }"
              :has-api-hash="tgHasApiHash"
              :api-hash-masked="tgApiHashMasked"
              :loading="tgLoading"
              @save="saveTgConfig"
              @reset="resetTgConfig"
              @toggle-reveal="toggleReveal"
            />
          </div>
          <div
            v-if="showGroup('data')"
            id="settings-section-data"
            class="scroll-mt-32 rounded-[var(--sp-radius-card)] transition-shadow"
            :class="highlightedSection === 'data' ? 'ring-2 ring-[var(--sp-accent)]' : ''"
          >
            <DataManagementSettings
              v-model="settings"
              :webdav-password-set="webdavPasswordSet"
              :backup-status="backupStatus"
              :remote-files="remoteWebdavFiles"
              :remote-download-name="remoteDownloadName"
              :data-loading="dataLoading"
              :backup-loading="backupLoading"
              :webdav-test-loading="webdavTestLoading"
              :webdav-list-loading="webdavListLoading"
              :advanced-loading="advancedLoading"
              @export-json="handleExport"
              @import-json="handleImportFile"
              @backup-export="(opts) => handleBackupExport('webdav', opts)"
              @backup-download="(opts) => handleDirectDownloadBackup(opts)"
              @archive-import="(payload) => handleArchiveImport(payload.file, payload.password)"
              @webdav-test="handleWebdavTest"
              @webdav-list="handleListRemoteBackups"
              @webdav-download="handleDownloadRemoteBackup"
              @save-advanced="saveAdvancedSettings"
            />
          </div>
        </div>

        <!-- 右列配置卡片：AI 配置 + JEV 语义接口 + Bot 通知 + 任务执行策略 -->
        <div
          v-if="showGroup('ai') || showGroup('notify')"
          class="flex flex-col gap-6"
        >
          <div
            v-if="showGroup('ai')"
            id="settings-section-ai"
            class="scroll-mt-32 rounded-[var(--sp-radius-card)] transition-shadow"
            :class="highlightedSection === 'ai' ? 'ring-2 ring-[var(--sp-accent)]' : ''"
          >
            <AiSettings
              v-model:ai-model-value="aiConfig"
              :reveal="{ aiKey: revealSecrets.aiKey, replyAiKey: revealSecrets.replyAiKey }"
              :ai-loading="aiLoading"
              :reply-ai-test-loading="replyAiTestLoading"
              :primary-source="aiPrimarySource"
              :reply-ai-supported="replyAiSupported"
              :key-decrypt-failed="aiKeyDecryptFailed"
              :reply-key-decrypt-failed="replyAiKeyDecryptFailed"
              @save-ai="saveAiConfig"
              @test-ai="testAi"
              @test-reply-ai="testReplyAi"
              @toggle-reveal="toggleReveal"
            />
          </div>
          <div
            v-if="showGroup('ai')"
            id="settings-section-jev"
            class="scroll-mt-32 rounded-[var(--sp-radius-card)] transition-shadow"
            :class="highlightedSection === 'jev' ? 'ring-2 ring-[var(--sp-accent)]' : ''"
          >
            <JevSettings
              ref="jevSettingsRef"
              @update:dirty="setJevDirty?.($event)"
            />
          </div>
          <div
            v-if="showGroup('notify')"
            id="settings-section-notify"
            class="scroll-mt-32 rounded-[var(--sp-radius-card)] transition-shadow"
            :class="highlightedSection === 'notify' ? 'ring-2 ring-[var(--sp-accent)]' : ''"
          >
            <BotNotifySettings
              v-model="settings"
              :bot-token-set="botTokenSet"
              :apprise-urls-set="appriseUrlsSet"
              :reveal="{ botToken: revealSecrets.botToken }"
              :bot-loading="botLoading"
              :bot-test-loading="botTestLoading"
              @save="saveBotSettings"
              @test="testBot"
              @toggle-reveal="toggleReveal"
            />
          </div>
          <div
            v-if="showGroup('ai')"
            id="settings-section-runtime"
            class="scroll-mt-32 rounded-[var(--sp-radius-card)] transition-shadow"
            :class="highlightedSection === 'runtime' ? 'ring-2 ring-[var(--sp-accent)]' : ''"
          >
            <TaskRuntimeSettings
              v-model="settings"
              :loading="aiRuntimeLoading"
              @save="saveAiRuntime"
            />
          </div>
        </div>
      </div>

      <!-- 素材数据字典（底部通栏） -->
      <div
        v-if="showGroup('data')"
        id="settings-section-dict"
        class="scroll-mt-32 rounded-[var(--sp-radius-card)] transition-shadow"
        :class="highlightedSection === 'dict' ? 'ring-2 ring-[var(--sp-accent)]' : ''"
      >
        <DataDictSettings />
      </div>

      <div
        v-if="showGroup('system')"
        id="settings-section-diagnostics"
        class="scroll-mt-32 rounded-[var(--sp-radius-card)] transition-shadow"
        :class="highlightedSection === 'diagnostics' ? 'ring-2 ring-[var(--sp-accent)]' : ''"
      >
        <RuntimeDiagnosticsSettings :runtime-status="runtimeStatus" />
      </div>

      <!-- 关于与系统信息卡片（底部通栏） -->
      <div
        v-if="showGroup('system')"
        id="settings-section-about"
        class="scroll-mt-32 rounded-[var(--sp-radius-card)] transition-shadow"
        :class="highlightedSection === 'about' ? 'ring-2 ring-[var(--sp-accent)]' : ''"
      >
        <AboutSettings
          :app-version="appVersion"
          :version-loading="versionLoading"
          :check-loading="checkLoading"
          :version-banner="versionBanner"
          :runtime-status="runtimeStatus"
          :memory-stats="memoryStats"
          @check-update="handleCheckUpdate(true)"
        />
      </div>
    </div>
  </div>
</template>

<style scoped>
.sp-dirty-glass-banner {
  background: color-mix(in srgb, var(--sp-surface-elevated) 84%, var(--sp-warning) 16%);
}
.sp-banner-enter-active {
  transition: opacity 200ms var(--sp-ease-out), transform 220ms var(--sp-ease-out);
}
.sp-banner-leave-active {
  transition: opacity 130ms var(--sp-ease-in), transform 130ms var(--sp-ease-in);
}
.sp-banner-enter-from,
.sp-banner-leave-to {
  opacity: 0;
  transform: translate3d(0, -6px, 0);
}
@media (prefers-reduced-motion: reduce) {
  .sp-banner-enter-active,
  .sp-banner-leave-active {
    transition: none;
  }
  .sp-banner-enter-from,
  .sp-banner-leave-to {
    transform: none;
  }
}
</style>
