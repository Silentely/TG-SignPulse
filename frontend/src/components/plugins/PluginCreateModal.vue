<script setup lang="ts">
import { computed } from 'vue'
import { RefreshCw } from '@lucide/vue'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { useFormDirtyGuard } from '../../composables/useFormDirtyGuard'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

const { t } = useI18n()
const {
  isCreateModalOpen,
  createLoading,
  createForm,
  handleTemplateChange,
  submitCreatePlugin,
} = usePluginsCenterContext()

const isDirty = computed(
  () =>
    isCreateModalOpen.value &&
    Boolean(
      createForm.value.name.trim() ||
      (createForm.value.description || '').trim() ||
      (createForm.value.author || '').trim(),
    ),
)

const { requestClose } = useFormDirtyGuard({
  isDirty,
  active: isCreateModalOpen,
  guardBeforeUnload: false,
  guardRouteLeave: false,
  getPrompt: () => ({
    title: t('common.discardChanges'),
    message: t('settings.pluginsCreateDiscardConfirm'),
    confirmText: t('common.discardChanges'),
    cancelText: t('common.cancel'),
    danger: true,
  }),
})

const handleClose = () => {
  void requestClose(() => {
    isCreateModalOpen.value = false
  }, createLoading.value)
}
</script>

<template>
  <Modal
    :title="t('settings.pluginsCreateTitle')"
    :is-open="isCreateModalOpen"
    size="lg"
    :busy="createLoading"
    :close-on-backdrop="!createLoading && !isDirty"
    @close="handleClose"
    @shortcut-submit="submitCreatePlugin"
  >
    <form id="plugin-create-form" class="space-y-3.5 text-xs" @submit.prevent="submitCreatePlugin">
      <div class="space-y-1">
        <label for="plugin-create-name" class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsCreateName') }} <span class="text-[var(--sp-danger-text)]">*</span>
        </label>
        <input
          id="plugin-create-name"
          v-model="createForm.name"
          type="text"
          required
          class="ui-input !h-8 !text-xs !px-2.5 w-full font-mono"
          :placeholder="t('settings.pluginsCreateNamePlaceholder')"
        />
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <div class="space-y-1">
          <label for="plugin-create-template" class="font-medium text-[var(--sp-text-secondary)]">
            {{ t('settings.pluginsCreateTemplate') }}
          </label>
          <select
            id="plugin-create-template"
            v-model="createForm.template"
            class="ui-select !h-8 !text-xs !pl-2.5 !pr-8 !py-0 w-full"
            @change="handleTemplateChange"
          >
            <option value="basic_reactive">{{ t('settings.pluginsTemplateReactive') }}</option>
            <option value="basic_active">{{ t('settings.pluginsTemplateActive') }}</option>
            <option value="storage_counter">{{ t('settings.pluginsTemplateStorage') }}</option>
            <option value="regex_extractor">{{ t('settings.pluginsTplRegexExtractor') }}</option>
            <option value="webhook_alert">{{ t('settings.pluginsTplWebhookAlert') }}</option>
            <option value="http_api_fetcher">{{ t('settings.pluginsTemplateHttpApi') }}</option>
            <option value="command_router">{{ t('settings.pluginsTemplateCommandRouter') }}</option>
            <option value="keyword_reply">{{ t('settings.pluginsTemplateKeywordReply') }}</option>
          </select>
        </div>

        <div class="space-y-1">
          <label for="plugin-create-version" class="font-medium text-[var(--sp-text-secondary)]">
            {{ t('settings.pluginsCreateVersion') }}
          </label>
          <input
            id="plugin-create-version"
            v-model="createForm.version"
            type="text"
            class="ui-input !h-8 !text-xs !px-2.5 w-full font-mono"
            placeholder="1.0.0"
          />
        </div>
      </div>

      <div class="space-y-1">
        <label for="plugin-create-desc" class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsCreateDesc') }}
        </label>
        <input
          id="plugin-create-desc"
          v-model="createForm.description"
          type="text"
          class="ui-input !h-8 !text-xs !px-2.5 w-full"
          :placeholder="t('settings.pluginsCreateDescPlaceholder')"
        />
      </div>

      <div class="space-y-1">
        <label for="plugin-create-author" class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsCreateAuthor') }}
        </label>
        <input
          id="plugin-create-author"
          v-model="createForm.author"
          type="text"
          class="ui-input !h-8 !text-xs !px-2.5 w-full"
          :placeholder="t('settings.pluginsCreateAuthorPlaceholder')"
        />
      </div>
    </form>

    <template #footer>
      <button
        type="button"
        class="ui-btn-secondary !px-3 !py-1.5 !text-xs cursor-pointer"
        :disabled="createLoading"
        @click="handleClose"
      >
        {{ t('common.cancel') }}
      </button>
      <button
        type="submit"
        form="plugin-create-form"
        class="ui-btn-primary !px-4 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
        :disabled="createLoading"
      >
        <RefreshCw v-if="createLoading" class="w-3.5 h-3.5 animate-spin" />
        <span>{{ t('settings.pluginsCreateSubmit') }}</span>
      </button>
    </template>
  </Modal>
</template>
