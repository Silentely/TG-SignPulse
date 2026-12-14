<script setup lang="ts">
import Modal from '../Modal.vue'
import PluginWorkspaceTabs from './PluginWorkspaceTabs.vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

const { t } = useI18n()
const {
  isDocModalOpen,
  docPluginName,
  docPluginContent,
} = usePluginsCenterContext()
</script>

<template>
  <Modal
    :is-open="isDocModalOpen"
    :title="t('settings.pluginsDocTitle', { name: docPluginName })"
    variant="drawer"
    size="xl"
    @close="isDocModalOpen = false"
  >
    <template #subheader>
      <PluginWorkspaceTabs
        v-if="docPluginName"
        active="doc"
        :plugin-name="docPluginName"
      />
    </template>

    <div class="space-y-3 text-xs">
      <div class="p-3.5 rounded-[var(--sp-radius-lg)] bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] text-[var(--sp-text-secondary)] font-mono text-[11px] leading-relaxed whitespace-pre-wrap select-text">
        {{ docPluginContent || t('settings.pluginsDocEmpty') }}
      </div>
    </div>

    <template #footer>
      <button
        type="button"
        class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs cursor-pointer"
        @click="isDocModalOpen = false"
      >
        {{ t('common.close') }}
      </button>
    </template>
  </Modal>
</template>
