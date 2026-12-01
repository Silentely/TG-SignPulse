<script setup lang="ts">
import { RefreshCw } from 'lucide-vue-next'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

const { t } = useI18n()
const {
  isCreateModalOpen,
  createLoading,
  createForm,
  handleTemplateChange,
  submitCreatePlugin,
} = usePluginsCenterContext()
</script>

<template>
  <Modal
    :title="t('settings.pluginsCreateTitle')"
    :is-open="isCreateModalOpen"
    max-width-class="max-w-lg"
    @close="isCreateModalOpen = false"
  >
    <form class="space-y-3.5 text-xs" @submit.prevent="submitCreatePlugin">
      <div class="space-y-1">
        <label class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsCreateName') }} <span class="text-[var(--sp-danger-text)]">*</span>
        </label>
        <input
          v-model="createForm.name"
          type="text"
          required
          class="ui-input !h-8 !text-xs !px-2.5 w-full font-mono"
          :placeholder="t('settings.pluginsCreateNamePlaceholder')"
        />
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <div class="space-y-1">
          <label class="font-medium text-[var(--sp-text-secondary)]">
            {{ t('settings.pluginsCreateTemplate') }}
          </label>
          <select
            v-model="createForm.template"
            class="ui-input !h-8 !text-xs !px-2.5 w-full"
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
          <label class="font-medium text-[var(--sp-text-secondary)]">
            {{ t('settings.pluginsCreateVersion') }}
          </label>
          <input
            v-model="createForm.version"
            type="text"
            class="ui-input !h-8 !text-xs !px-2.5 w-full font-mono"
            placeholder="1.0.0"
          />
        </div>
      </div>

      <div class="space-y-1">
        <label class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsCreateDesc') }}
        </label>
        <input
          v-model="createForm.description"
          type="text"
          class="ui-input !h-8 !text-xs !px-2.5 w-full"
          :placeholder="t('settings.pluginsCreateDescPlaceholder')"
        />
      </div>

      <div class="space-y-1">
        <label class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsCreateAuthor') }}
        </label>
        <input
          v-model="createForm.author"
          type="text"
          class="ui-input !h-8 !text-xs !px-2.5 w-full"
          :placeholder="t('settings.pluginsCreateAuthorPlaceholder')"
        />
      </div>

      <div class="flex justify-end gap-2 pt-2 border-t border-[var(--sp-border)]">
        <button
          type="button"
          class="ui-btn-secondary !px-3 !py-1.5 !text-xs"
          @click="isCreateModalOpen = false"
        >
          {{ t('common.cancel') }}
        </button>
        <button
          type="submit"
          class="ui-btn-primary !px-4 !py-1.5 !text-xs inline-flex items-center gap-1.5"
          :disabled="createLoading"
        >
          <RefreshCw v-if="createLoading" class="w-3.5 h-3.5 animate-spin" />
          <span>{{ t('settings.pluginsCreateSubmit') }}</span>
        </button>
      </div>
    </form>
  </Modal>
</template>
