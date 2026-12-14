<script setup lang="ts">
import { Code2, Play, History, Database, BookOpen } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

export type PluginWorkspaceTab = 'editor' | 'test' | 'history' | 'storage' | 'doc'

const props = defineProps<{
  active: PluginWorkspaceTab
  pluginName: string
}>()

const { t } = useI18n()
const { switchPluginWorkspace } = usePluginsCenterContext()

const tabs = [
  { id: 'editor' as const, labelKey: 'settings.pluginsTabEditor', icon: Code2 },
  { id: 'test' as const, labelKey: 'settings.pluginsTabTest', icon: Play },
  { id: 'history' as const, labelKey: 'settings.pluginsTabHistory', icon: History },
  { id: 'storage' as const, labelKey: 'settings.pluginsTabStorage', icon: Database },
  { id: 'doc' as const, labelKey: 'settings.pluginsTabDoc', icon: BookOpen },
]

const handleSelect = (id: PluginWorkspaceTab) => {
  if (id === props.active || !props.pluginName) return
  void switchPluginWorkspace(id, props.pluginName)
}
</script>

<template>
  <nav
    v-if="pluginName"
    class="px-5 py-2 flex items-center gap-1.5 overflow-x-auto custom-scrollbar"
    role="tablist"
    :aria-label="pluginName"
  >
    <button
      v-for="tab in tabs"
      :key="tab.id"
      type="button"
      role="tab"
      :aria-selected="active === tab.id"
      class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-[var(--sp-radius-sm)] text-[11px] font-medium whitespace-nowrap transition-colors cursor-pointer"
      :class="
        active === tab.id
          ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)]'
          : 'text-[var(--sp-text-secondary)] hover:bg-[var(--sp-surface-muted)] hover:text-[var(--sp-text)]'
      "
      @click="handleSelect(tab.id)"
    >
      <component :is="tab.icon" class="w-3 h-3 shrink-0" />
      <span>{{ t(tab.labelKey) }}</span>
    </button>
  </nav>
</template>
