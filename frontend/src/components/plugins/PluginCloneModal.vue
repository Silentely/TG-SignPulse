<script setup lang="ts">
import { RefreshCw } from 'lucide-vue-next'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

const { t } = useI18n()
const {
  isCloneModalOpen,
  cloneForm,
  submittingClone,
  submitClonePlugin,
} = usePluginsCenterContext()
</script>

<template>
  <Modal
    :is-open="isCloneModalOpen"
    :title="t('settings.pluginsCloneTitle')"
    @close="isCloneModalOpen = false"
  >
    <form class="space-y-4 text-xs" @submit.prevent="submitClonePlugin">
      <div class="space-y-1">
        <label class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsCloneNewName') }}
        </label>
        <input
          v-model="cloneForm.new_name"
          type="text"
          class="ui-input !h-8 !text-xs !px-2.5 w-full font-mono"
          placeholder="my_custom_plugin"
          required
        />
      </div>
      <div class="space-y-1">
        <label class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsCloneDesc') }}
        </label>
        <input
          v-model="cloneForm.description"
          type="text"
          class="ui-input !h-8 !text-xs !px-2.5 w-full"
        />
      </div>
      <div class="flex items-center justify-end gap-2 pt-2">
        <button
          type="button"
          class="ui-btn-secondary !py-1 !px-3 !text-xs"
          @click="isCloneModalOpen = false"
        >
          {{ t('common.cancel') }}
        </button>
        <button
          type="submit"
          class="ui-btn-primary !py-1 !px-3 !text-xs inline-flex items-center gap-1.5"
          :disabled="submittingClone"
        >
          <RefreshCw v-if="submittingClone" class="w-3 h-3 animate-spin" />
          <span>{{ t('common.confirm') }}</span>
        </button>
      </div>
    </form>
  </Modal>
</template>
