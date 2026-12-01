<script setup lang="ts">
import Modal from '../Modal.vue'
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
    @close="isDocModalOpen = false"
  >
    <div class="space-y-3 text-xs max-h-[60vh] overflow-y-auto pr-1">
      <div class="p-3.5 rounded-[var(--sp-radius-lg)] bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] text-[var(--sp-text-secondary)] font-mono text-[11px] leading-relaxed whitespace-pre-wrap select-text">
        {{ docPluginContent || t('settings.pluginsDocEmpty') }}
      </div>
    </div>
  </Modal>
</template>
